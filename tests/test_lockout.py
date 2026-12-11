from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import time

from app.domain.contracts import POLICY
from app.domain.engine import evaluate
from app.domain.shifts import earliest_available
from app.domain.workflow import apply
from tests.support import CatalogCase, PUBLISHER, VIEWER

# Two decks sharing one hoist, mirroring bays A and B in the handover scenario.
BAY_A = {"id": "BAY-A", "kind": "bay", "title": "Deck A", "tool": "hoist-x",
         "skills": ["screen"], "opens": 420, "closes": 1320, "width_cm": 340,
         "state": "open", "revision": 1}
BAY_B = {"id": "BAY-B", "kind": "bay", "title": "Deck B", "tool": "hoist-x",
         "skills": ["screen"], "opens": 420, "closes": 1320, "width_cm": 340,
         "state": "open", "revision": 1}
BAY_C = {"id": "BAY-C", "kind": "bay", "title": "Deck C", "tool": "hoist-y",
         "skills": ["screen"], "opens": 420, "closes": 1320, "width_cm": 340,
         "state": "open", "revision": 1}

# Four 10-minute tickets queued on the shared hoist from 08:10 (minute 490).
TICKETS = [
    {"id": f"JOB-90{i}", "kind": "job", "state": "booked", "bay": "BAY-A",
     "tool": "hoist-x", "route": "rural", "start": 490 + i * 10,
     "end": 500 + i * 10, "revision": 1}
    for i in range(4)
]
TAG = {"id": "OUT-500", "bay": "BAY-A", "start": 480, "end": 560,
       "reason": "Annual hoist inspection on shared rack", "scope": "equipment"}
QUERY = {"text": "screen", "route": "docks", "width_cm": 300, "minutes": 10,
         "from": 490, "before": 600}
ACTOR = {"actor": "bay-lead", "role": "publisher", "generation": 1}


def merged(records, changes):
    head = {row["id"]: row for row in records}
    head.update({row["id"]: row for row in changes})
    return list(head.values())


class HoistTagTests(CatalogCase):
    def test_tag_receipt_keeps_every_ticket_on_the_locked_hoist(self):
        records = [BAY_A, BAY_B, BAY_C, *TICKETS]
        # First three tickets are physically moved to the other deck of the same hoist.
        moved_to_b = [{**ticket, "bay": "BAY-B"} for ticket in TICKETS[:3]]
        records = merged(records, moved_to_b)
        result = apply("confirm_outage", TAG, records, POLICY, ACTOR)
        self.assertEqual(result["response"]["scope"], "equipment")
        # The rack never changed, so the foreman still receives all four ticket numbers.
        self.assertEqual(result["response"]["reschedule"],
                         ["JOB-900", "JOB-901", "JOB-902", "JOB-903"])
        head = merged(records, result["changes"])
        for ticket in TICKETS:
            row = next(row for row in head if row["id"] == ticket["id"])
            self.assertEqual(row["state"], "reschedule")
            self.assertEqual(row["outage"], "OUT-500")
            # Moving decks does not change the rack time: tickets keep their original windows.
            self.assertEqual(row["start"], ticket["start"])
            self.assertEqual(row["end"], ticket["end"])

    def test_dispatcher_sees_b_deck_blocked_until_the_tag_window_ends(self):
        records = [BAY_A, BAY_B, BAY_C, *TICKETS]
        head = merged(records, apply("confirm_outage", TAG, records, POLICY, ACTOR)["changes"])
        while_tagged = evaluate({**QUERY, "from": 490, "before": 560}, head, POLICY, ACTOR)["items"]
        # Neither deck sharing the locked hoist is offered while the tag is active.
        self.assertNotIn("BAY-A", {row["id"] for row in while_tagged})
        self.assertNotIn("BAY-B", {row["id"] for row in while_tagged})
        # Earliest minute deck B can take the next vehicle is 09:20 (minute 560).
        self.assertEqual(earliest_available(head, "BAY-B", 490, 10, POLICY), 560)
        rows = evaluate({**QUERY, "from": 560}, head, POLICY, ACTOR)["items"]
        b_row = next(row for row in rows if row["id"] == "BAY-B")
        self.assertEqual(b_row["start"], 560)

    def test_ticket_on_another_hoist_enters_against_its_original_ticket(self):
        relocated = {**TICKETS[0], "bay": "BAY-C", "tool": "hoist-y"}
        records = merged([BAY_A, BAY_B, BAY_C, *TICKETS], [relocated])
        result = apply("confirm_outage", TAG, records, POLICY, ACTOR)
        self.assertNotIn("JOB-900", result["response"]["reschedule"])
        self.assertEqual(result["response"]["reschedule"],
                         ["JOB-901", "JOB-902", "JOB-903"])
        head = merged(records, result["changes"])
        untouched = next(row for row in head if row["id"] == "JOB-900")
        self.assertEqual(untouched["state"], "booked")
        self.assertEqual(untouched["start"], TICKETS[0]["start"])

    def test_ground_work_on_deck_a_does_not_stop_deck_b(self):
        records = [BAY_A, BAY_B, BAY_C, *TICKETS]
        ground = {**TAG, "id": "OUT-501", "scope": "bay",
                  "reason": "Deck A floor resurfacing work order"}
        result = apply("confirm_outage", ground, records, POLICY, ACTOR)
        self.assertEqual(result["response"]["reschedule"],
                         ["JOB-900", "JOB-901", "JOB-902", "JOB-903"])
        head = merged(records, result["changes"])
        rows = evaluate({**QUERY, "from": 490}, head, POLICY, ACTOR)["items"]
        self.assertEqual(rows[0]["id"], "BAY-B")
        self.assertEqual(rows[0]["start"], 490)

    def test_legacy_outage_without_scope_still_locks_the_whole_hoist(self):
        legacy = {"id": "OUT-502", "kind": "outage", "bay": "BAY-A",
                  "start": 480, "end": 560, "state": "confirmed",
                  "reason": "Historical tag written before scoped outages"}
        records = [BAY_A, BAY_B, BAY_C, *TICKETS, legacy]
        rows = evaluate({**QUERY, "from": 490, "before": 560}, records, POLICY, ACTOR)["items"]
        self.assertNotIn("BAY-A", {row["id"] for row in rows})
        self.assertNotIn("BAY-B", {row["id"] for row in rows})
        self.assertEqual(earliest_available(records, "BAY-B", 490, 10, POLICY), 560)


class InspectionTimingTests(CatalogCase):
    # Salt truck ticket: on the rack 07:55-08:05 (minutes 475-485).
    SALT_TRUCK = {"id": "JOB-700", "kind": "job", "state": "booked", "bay": "BAY-B",
                  "tool": "hoist-x", "route": "rural", "start": 475, "end": 485,
                  "revision": 1}

    def command(self, starts, latest_end=545):
        return {"id": "OUT-600", "bay": "BAY-B", "duration": 60, "starts": starts,
                "latest_end": latest_end, "reason": "Annual hoist inspection one hour"}

    def test_foreman_opens_at_0805_to_keep_the_salt_truck_ticket(self):
        records = [BAY_A, BAY_B, BAY_C, self.SALT_TRUCK]
        result = apply("schedule_inspection", self.command([480, 485]),
                       records, POLICY, ACTOR)
        # 08:00 overlaps the salt truck window; 08:05 is the first feasible approval.
        self.assertEqual(result["response"]["start"], 485)
        self.assertEqual(result["response"]["end"], 545)
        self.assertEqual(result["response"]["kept_tickets"], ["JOB-700"])
        self.assertEqual(result["response"]["reschedule"], [])
        outage = next(row for row in result["changes"] if row["id"] == "OUT-600")
        self.assertEqual((outage["start"], outage["end"]), (485, 545))

    def test_0800_is_infeasible_while_the_salt_truck_keeps_its_ticket(self):
        records = [BAY_A, BAY_B, BAY_C, self.SALT_TRUCK]
        with self.assertRaisesRegex(ValueError, "handover limit"):
            # The only approved slot is 08:00, which overlaps the protected salt truck.
            apply("schedule_inspection", self.command([480]),
                  records, POLICY, ACTOR)

    def test_0800_is_accepted_when_no_ticket_needs_protection(self):
        records = [BAY_A, BAY_B, BAY_C]
        result = apply("schedule_inspection", self.command([480]),
                       records, POLICY, ACTOR)
        self.assertEqual(result["response"]["start"], 480)
        self.assertEqual(result["response"]["end"], 540)
        self.assertEqual(result["response"]["kept_tickets"], [])
        self.assertEqual(result["response"]["reschedule"], [])

    def test_handover_limit_rejects_start_that_runs_too_late(self):
        records = [BAY_A, BAY_B, BAY_C]
        with self.assertRaisesRegex(ValueError, "handover limit"):
            # 08:05 + 60 minutes = 09:05, but the next shift cannot wait past 09:00.
            apply("schedule_inspection", self.command([485], latest_end=540),
                  records, POLICY, ACTOR)


class ConcurrentDispatchTests(CatalogCase):
    def _seed_completed_orders(self, count=160):
        generation = self.seed()
        events = [{
            "id": f"JOB-C{i:03d}",
            "sequence": 1,
            "record": {"id": f"JOB-C{i:03d}", "kind": "job", "state": "completed",
                       "bay": "BAY-B", "tool": "hoist-x", "route": "rural",
                       "start": 600 + i, "end": 610 + i, "revision": 1},
        } for i in range(count)]
        self.edit("ingest", {"events": events}, "completed-history")
        return self.edit("publish", {"revision": 1, "expected_generation": generation},
                         "publish-history", PUBLISHER)["generation"]

    def test_three_dispatchers_see_one_consistent_snapshot_under_40ms(self):
        generation = self._seed_completed_orders()
        query = {"text": "screen", "route": "docks", "width_cm": 300,
                 "minutes": 10, "from": 480, "before": 900}
        gate = Barrier(3)
        latencies = []
        answers = []

        def lookup(_):
            gate.wait(timeout=5)
            began = time.perf_counter()
            result = self.catalog.search(VIEWER, query)
            latencies.append((time.perf_counter() - began) * 1000)
            return result

        with ThreadPoolExecutor(max_workers=3) as pool:
            answers = list(pool.map(lookup, range(3)))
        ordered = sorted(latencies)
        self.assertLessEqual(ordered[2], 40.0, f"p95 latency {ordered[2]:.2f}ms exceeded 40ms")
        baseline = answers[0]
        for answer in answers[1:]:
            self.assertEqual(answer["snapshot"], baseline["snapshot"])
            self.assertEqual(answer["generation"], generation)
            self.assertEqual(answer["items"], baseline["items"])

    def test_retry_with_original_key_replays_the_same_reschedule_once(self):
        generation = self.seed()
        records = [BAY_A, BAY_B, BAY_C, *TICKETS]
        events = [{"id": row["id"], "sequence": 1, "record": row} for row in records]
        self.edit("ingest", {"events": events}, "hoist-decks")
        generation = self.edit("publish",
                               {"revision": 1, "expected_generation": generation},
                               "publish-decks", PUBLISHER)["generation"]
        payload = {"command": "confirm_outage",
                   "payload": {**TAG, "start": 490, "end": 540},
                   "expected_generation": generation}
        first = self.edit("operate", payload, "tag-out-500", PUBLISHER)
        before = len(self.catalog.events(PUBLISHER))
        # The lead reconnects and retries the identical request with the same key.
        replay = self.edit("operate", payload, "tag-out-500", PUBLISHER)
        after = len(self.catalog.events(PUBLISHER))
        self.assertEqual(replay, first)
        self.assertEqual(after, before)
        self.assertEqual(replay["response"]["reschedule"],
                         ["JOB-900", "JOB-901", "JOB-902", "JOB-903"])
