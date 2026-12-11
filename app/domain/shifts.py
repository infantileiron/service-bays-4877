from dataclasses import dataclass


def integer(value, lower, upper, label):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"invalid {label}")
    return value


def overlap(start, end, other_start, other_end):
    return start < other_end and other_start < end


@dataclass(frozen=True)
class Request:
    skill: str
    route: str
    width: int
    duration: int
    earliest: int
    latest: int

    @classmethod
    def parse(cls, query, policy):
        skill, route = query.get("text"), query.get("route")
        if skill not in policy["skills"] or route not in policy["routes"]:
            raise ValueError("choose a known road route and maintenance category")
        begin = integer(query.get("from"), 0, policy["max_shift"], "earliest shift time")
        end = integer(query.get("before"), begin + 1, policy["max_shift"], "latest shift time")
        return cls(skill, route, integer(query.get("width_cm"), 100, 450, "equipment width"),
                   integer(query.get("minutes"), 10, 240, "job duration"), begin, end)


def shared_block(job, bay, route):
    return job.get("bay") == bay["id"] or job.get("route") == route or job.get("tool") == bay.get("tool")


SCOPES = ("equipment", "bay")


def outage_scope(row):
    # Records written before scoped outages existed always locked the shared hoist.
    return row.get("scope", "equipment")


def outage_tool(outage, bays):
    """Resolve the locked hoist even for outage records written before tool was stored."""
    tool = outage.get("tool")
    if tool is not None:
        return tool
    home = next((bay for bay in bays if bay.get("id") == outage.get("bay")), None)
    return home.get("tool") if home else None


def blocks_bay(outage, bay):
    """An equipment outage covers every bay sharing the hoist; a bay outage only its own deck."""
    if outage.get("bay") == bay["id"]:
        return True
    return outage_scope(outage) == "equipment" and outage.get("tool") == bay.get("tool")


def blocks_job(outage, job):
    if outage_scope(outage) == "bay":
        return job.get("bay") == outage.get("bay")
    return job.get("tool") == outage.get("tool")


def interval(row, policy, start_name="start", end_name="end"):
    start = integer(row.get(start_name), 0, policy["max_shift"], start_name)
    return start, integer(row.get(end_name), start + 1, policy["max_shift"], end_name)


def first_gap(opening, limit, duration, spans):
    start = opening
    for left, right in sorted(spans):
        if right <= start:
            continue
        if start + duration <= left:
            break
        start = right
    return start if start + duration <= limit else None


def neighbors(start, end, jobs):
    # Diversify between adjacent repair windows after enforcing downtime conflicts.
    gap = [min(abs(start - right), abs(end - left)) for left, right in jobs]
    return min(gap, default=120)


def blocked_spans(bay, bookings, outages, policy):
    """Physical spans that keep this deck's hoist occupied: same-bay or same-rack jobs."""
    spans = [interval(job, policy) for job in bookings
             if job.get("bay") == bay["id"] or job.get("tool") == bay.get("tool")]
    spans.extend(interval(row, policy) for row in outages if blocks_bay(row, bay))
    return spans


def earliest_available(records, bay_id, opening, duration, policy, states=("booked",)):
    """Earliest minute after ``opening`` at which a bay can take another vehicle."""
    bay = next((row for row in records if row.get("kind") == "bay" and row["id"] == bay_id), None)
    if bay is None:
        raise ValueError("unknown bay")
    bays = [row for row in records if row.get("kind") == "bay"]
    _, closing = interval(bay, policy, "opens", "closes")
    bookings = [row for row in records
                if row.get("kind") == "job" and row.get("state") in states]
    outages = [{**row, "tool": outage_tool(row, bays)} for row in records
               if row.get("kind") == "outage" and row.get("state") == "confirmed"]
    start = first_gap(max(opening, interval(bay, policy, "opens", "closes")[0]),
                      closing, duration, blocked_spans(bay, bookings, outages, policy))
    return start


def choose_inspection_start(options, duration, booked_spans, outages, latest_end):
    """Pick the earliest permitted inspection start that keeps existing tickets intact.

    ``options`` is the ordered list of start minutes the inspector approved. A start is
    feasible only when the whole [start, start+duration) window avoids booked jobs and
    confirmed outages and does not run past the shift handover limit.
    """
    blocked = sorted((*span, "booked") for span in booked_spans)
    blocked += sorted((left, right, "outage") for left, right in outages)
    for start in sorted(options):
        end = start + duration
        if end > latest_end:
            continue
        if all(not overlap(start, end, left, right) for left, right, _kind in blocked):
            return start
    return None
