import re

from .engine import evaluate
from .shifts import SCOPES, blocks_job, choose_inspection_start, integer, interval, overlap


def apply(command, payload, records, policy, context):
    key, bay_key = payload.get("id"), payload.get("bay")
    if not isinstance(key, str) or any(row["id"] == key for row in records):
        raise ValueError("new work reference required")
    if command == "book_maintenance":
        if not re.fullmatch(r"JOB-[0-9]{3,10}", key) or not isinstance(payload.get("query"), dict):
            raise ValueError("booking requires job number and maintenance request")
        chosen = next((row for row in evaluate(payload["query"], records, policy, context)["items"] if row["id"] == bay_key), None)
        if chosen is None or any(payload.get(name) != chosen[name] for name in ("start", "end", "bay_revision")):
            raise ValueError("slot changed; retrieve the current shift")
        job = {"id": key, "kind": "job", "bay": bay_key, "state": "booked", "revision": 1,
               "assigned_generation": context["generation"] + 1,
               **{field: chosen[field] for field in ("start", "end", "tool", "route")}}
        return {"changes": [job], "response": {"job": key, "assigned_bay": bay_key, "start": job["start"]}}
    if command == "schedule_inspection":
        return schedule_inspection(payload, records, policy, context)
    if command != "confirm_outage" or context["role"] != "publisher" or not re.fullmatch(r"OUT-[0-9]{3,10}", key):
        raise ValueError("maintenance publisher and outage reference required")
    bay = next((row for row in records if row["id"] == bay_key and row.get("kind") == "bay"), None)
    reason = payload.get("reason")
    if bay is None or not isinstance(reason, str) or not 8 <= len(reason.strip()) <= 240:
        raise ValueError("bay and inspection report required")
    scope = payload.get("scope", "equipment")
    if scope not in SCOPES:
        raise ValueError("scope must be 'equipment' or 'bay'")
    start, end = interval(payload, policy)
    outage = {"id": key, "kind": "outage", "bay": bay_key, "tool": bay["tool"], "scope": scope,
              "start": start, "end": end, "state": "confirmed",
              "reason": reason.strip(), "confirmed_generation": context["generation"] + 1}
    moved = []
    for row in records:
        if row.get("kind") != "job" or row.get("state") != "booked":
            continue
        # A hoist outage follows the shared equipment, so tickets moved to the other bay
        # sharing the same hoist are still on the locked rack and stay on the tag receipt.
        if not blocks_job(outage, row) or not overlap(start, end, *interval(row, policy)):
            continue
        moved.append({**row, "state": "reschedule", "outage": key, "revision": row["revision"] + 1})
    return {"changes": [outage, *moved],
            "response": {"outage": key, "scope": scope, "tool": bay["tool"],
                         "reschedule": sorted(row["id"] for row in moved)}}


def schedule_inspection(payload, records, policy, context):
    """Choose the inspection start so both shifts plan around the effective downtime."""
    key = payload.get("id")
    if not isinstance(key, str) or not re.fullmatch(r"OUT-[0-9]{3,10}", key):
        raise ValueError("inspection outage reference required")
    if any(row["id"] == key for row in records):
        raise ValueError("new work reference required")
    bay = next((row for row in records if row.get("kind") == "bay"
                and row["id"] == payload.get("bay")), None)
    if bay is None:
        raise ValueError("known bay required")
    duration = integer(payload.get("duration"), 1, policy["max_shift"], "inspection duration")
    options = payload.get("starts")
    if not isinstance(options, list) or not options:
        raise ValueError("inspector-approved start times required")
    options = sorted(integer(value, 0, policy["max_shift"], "approved start") for value in options)
    latest_end = integer(payload.get("latest_end"), 0, policy["max_shift"], "latest end")
    reason = payload.get("reason")
    if not isinstance(reason, str) or not 8 <= len(reason.strip()) <= 240:
        raise ValueError("inspection report required")
    bookings = [row for row in records
                if row.get("kind") == "job" and row.get("state") == "booked"
                and (row.get("tool") == bay.get("tool") or row.get("bay") == bay["id"])]
    outages = [row for row in records
               if row.get("kind") == "outage" and row.get("state") == "confirmed"
               and (row.get("tool") == bay.get("tool") or row.get("bay") == bay["id"])]
    start = choose_inspection_start(
        options, duration, [interval(row, policy) for row in bookings],
        [interval(row, policy) for row in outages], latest_end)
    if start is None:
        raise ValueError("no approved start keeps existing tickets within the handover limit")
    end = start + duration
    outage = {"id": key, "kind": "outage", "bay": bay["id"], "tool": bay["tool"], "scope": "equipment",
              "start": start, "end": end, "state": "confirmed", "reason": reason.strip(),
              "confirmed_generation": context["generation"] + 1}
    moved = []
    for row in bookings:
        if blocks_job(outage, row) and overlap(start, end, *interval(row, policy)):
            moved.append({**row, "state": "reschedule", "outage": key, "revision": row["revision"] + 1})
    moved_ids = {row["id"] for row in moved}
    kept = sorted(row["id"] for row in bookings if row["id"] not in moved_ids)
    return {"changes": [outage, *moved],
            "response": {"outage": key, "bay": bay["id"], "tool": bay["tool"], "start": start,
                         "end": end, "duration": duration, "kept_tickets": kept,
                         "reschedule": sorted(row["id"] for row in moved)}}
