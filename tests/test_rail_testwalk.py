from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import assignment, workflow
from tests._rail_support import JOURNEY, LAYER, MARKET, SCOPE, VARIANT, RailSupport

FLIPPED = [{"plan": "standard", "weight": 9999}, {"plan": VARIANT, "weight": 1}]
BALANCED = [{"plan": VARIANT, "weight": 5000}, {"plan": "standard", "weight": 5000}]


class RailTestWalk(RailSupport):
    def buckets(self, rider, experiment="one-click"):
        seed, rider_hash = assignment.fingerprint(self.db, JOURNEY, rider)
        layer_bucket = assignment.number(seed, "layer-slot-v1", JOURNEY, rider_hash, MARKET, LAYER)
        arm = assignment.number(seed, "arm-v1", JOURNEY, rider_hash, MARKET, experiment)
        return layer_bucket, arm

    def pick_rider(self, arm_lo=0, arm_hi=10000, layer_lo=0, layer_hi=10000, used=()):
        for number in range(10000):
            rider = f"walker-{number}"
            if rider in used:
                continue
            layer_bucket, arm = self.buckets(rider)
            if arm_lo <= arm < arm_hi and layer_lo <= layer_bucket < layer_hi:
                return rider
        raise AssertionError("no rider matches the requested buckets")

    def route_riders(self, *riders):
        for index, rider in enumerate(riders):
            self.track(f"walk-receipt-{index}", rider=rider)

    def campaign(self, candidates):
        return self.call("walk_campaign", journey=JOURNEY, experiment="one-click", candidates=candidates)

    def issue(self):
        return self.call("walk_issue", journey=JOURNEY, experiment="one-click")

    def test_required_pairs_come_from_original_buckets(self):
        self.live()
        self.revision(revision=2, alternatives=FLIPPED)
        self.route_riders("walker-0", "walker-1", "walker-2")
        result = self.campaign([1, 2])
        self.assertEqual(result["candidates"], [1, 2])
        self.assertEqual(result["required_pairs"], [[1, 2]])
        self.assertEqual(result["receipt_count"], 3)
        self.assertFalse(result["complete"])
        same = self.call("walk_status", journey=JOURNEY, experiment="one-click")
        self.assertEqual(same["required_pairs"], [[1, 2]])

    def test_issue_minimum_then_wait_for_returns(self):
        self.live()
        self.revision(revision=2, alternatives=FLIPPED)
        self.route_riders("walker-0", "walker-1", "walker-2")
        self.campaign([1, 2])
        first = self.issue()
        self.assertEqual(first["created_count"], 1)
        self.assertEqual(first["created"][0]["pairs"], [[1, 2]])
        self.assertEqual(first["in_flight_pairs"], [[1, 2]])
        again = self.issue()
        self.assertEqual(again["created_count"], 0)
        self.assertTrue(again["waiting"])

    def test_minimum_cover_spans_every_pair(self):
        self.live()
        self.revision(revision=2, alternatives=FLIPPED)
        self.revision(revision=3, alternatives=BALANCED)
        low = self.pick_rider(arm_hi=5000)
        high = self.pick_rider(arm_lo=5000, arm_hi=9999, used={low})
        self.route_riders(low, high)
        result = self.campaign([1, 2, 3])
        self.assertEqual(result["required_pairs"], [[1, 2], [1, 3], [2, 3]])
        issued = self.issue()
        self.assertEqual(issued["created_count"], 2)
        self.assertEqual(issued["open_pairs"], [])
        self.assertTrue(self.issue()["waiting"])

    def test_same_path_walk_triggers_supplement_from_remaining_receipts(self):
        self.live()
        self.revision(revision=2, alternatives=FLIPPED)
        self.route_riders("walker-0", "walker-1")
        self.campaign([1, 2])
        ticket = self.issue()["created"][0]
        returned = self.call("walk_record", ticket=ticket["ticket"],
                             paths={"1": "standard", "2": "standard"})
        self.assertEqual(returned["verified_pairs"], [])
        self.assertEqual(returned["same_path_pairs"], [[1, 2]])
        self.assertFalse(returned["complete"])
        supplement = self.issue()
        self.assertEqual(supplement["created_count"], 1)
        self.assertNotEqual(supplement["created"][0]["event"], ticket["event"])
        verified = self.call("walk_record", ticket=supplement["created"][0]["ticket"],
                             paths={"1": "standard", "2": VARIANT})
        self.assertEqual(verified["verified_pairs"], [[1, 2]])
        self.assertTrue(verified["complete"])

    def test_replaced_candidate_keeps_issued_versions_and_late_record_counts(self):
        self.live()
        self.revision(revision=2, alternatives=FLIPPED)
        self.revision(revision=3, alternatives=BALANCED)
        self.revision(revision=4, alternatives=FLIPPED)
        low = self.pick_rider(arm_hi=5000)
        high = self.pick_rider(arm_lo=5000, arm_hi=9999, used={low})
        self.route_riders(low, high)
        self.campaign([1, 2, 3])
        created = self.issue()["created"]
        self.assertEqual(len(created), 2)
        issued = self.call("walk_status", journey=JOURNEY, experiment="one-click")
        self.assertEqual(issued["in_flight_pairs"], [[1, 2], [1, 3], [2, 3]])
        replaced = self.campaign([1, 3, 4])
        self.assertEqual(replaced["required_pairs"], [[1, 3], [1, 4], [3, 4]])
        self.assertEqual(replaced["in_flight_pairs"], [[1, 3]])
        kept = next(ticket for ticket in created if [1, 3] in ticket["pairs"])
        detail = self.call("walk_ticket", ticket=kept["ticket"])
        self.assertEqual(detail["versions"], [1, 2, 3])
        late = self.call("walk_record", ticket=kept["ticket"],
                         paths={"1": VARIANT, "2": "standard", "3": "standard"})
        self.assertEqual(late["verified_pairs"], [[1, 3]])
        self.assertEqual(late["open_pairs"], [[1, 4], [3, 4]])

    def test_uncoverable_pair_reported_when_receipts_run_out(self):
        self.live()
        self.revision(revision=2, slot_end=5000)
        inside = self.pick_rider(layer_hi=5000)
        outside = self.pick_rider(layer_lo=5000, used={inside})
        self.route_riders(inside, outside)
        result = self.campaign([1, 2])
        self.assertEqual(result["required_pairs"], [[1, 2]])
        ticket = self.issue()["created"][0]
        self.call("walk_record", ticket=ticket["ticket"], paths={"1": VARIANT, "2": VARIANT})
        exhausted = self.issue()
        self.assertEqual(exhausted["created_count"], 0)
        self.assertEqual(exhausted["uncoverable_pairs"], [[1, 2]])
        self.assertFalse(exhausted["waiting"])

    def test_walk_ticket_reads_back_walked_paths(self):
        self.live()
        self.revision(revision=2, alternatives=FLIPPED)
        self.route_riders("walker-0")
        self.campaign([1, 2])
        ticket = self.issue()["created"][0]
        pending = self.call("walk_ticket", ticket=ticket["ticket"])
        self.assertEqual((pending["state"], pending["paths"]), ("issued", None))
        self.call("walk_record", ticket=ticket["ticket"], paths={"1": VARIANT, "2": "standard"})
        read = self.call("walk_ticket", ticket=ticket["ticket"])
        self.assertEqual(read["state"], "returned")
        self.assertEqual(read["paths"], {"1": VARIANT, "2": "standard"})
        self.assertEqual(read["verified_pairs"], [[1, 2]])

    def test_returned_ticket_rejects_rewrite_but_allows_retry(self):
        self.live()
        self.revision(revision=2, alternatives=FLIPPED)
        self.route_riders("walker-0")
        self.campaign([1, 2])
        ticket = self.issue()["created"][0]
        paths = {"1": VARIANT, "2": "standard"}
        original = self.call("walk_record", ticket=ticket["ticket"], paths=paths)
        retry = self.call("walk_record", ticket=ticket["ticket"], paths=paths)
        self.assertEqual(retry["verified_pairs"], original["verified_pairs"])
        with self.assertRaises(ValueError):
            self.call("walk_record", ticket=ticket["ticket"], paths={"1": "standard", "2": "standard"})

    def test_campaign_and_record_validation(self):
        self.live()
        with self.assertRaises(ValueError):
            self.issue()
        with self.assertRaises(ValueError):
            self.campaign([1])
        with self.assertRaises(ValueError):
            self.campaign([1, 1])
        with self.assertRaises(ValueError):
            self.campaign([1, 9])
        self.revision(revision=2, layer="app-checkout", alternatives=FLIPPED)
        with self.assertRaises(ValueError):
            self.campaign([1, 2])
        with self.assertRaises(ValueError):
            self.call("walk_ticket", ticket="walk-000099")
        self.revision(revision=3, alternatives=FLIPPED)
        self.route_riders("walker-0")
        self.campaign([1, 3])
        ticket = self.issue()["created"][0]
        with self.assertRaises(ValueError):
            self.call("walk_record", ticket=ticket["ticket"], paths={"1": VARIANT})
        with self.assertRaises(ValueError):
            self.call("walk_record", ticket=ticket["ticket"],
                      paths={"1": VARIANT, "2": "standard", "3": "standard"})


class RailTestWalkConcurrency(RailSupport):
    def setUp(self):
        super().setUp()
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "walk.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               getattr(workflow, "REPLAY_ACTIONS", ()))
        for action, data in (
            ("create_journey", {"journey": JOURNEY, "default_plan": "standard", "markets": [MARKET]}),
            ("configure_seed", {"journey": JOURNEY, "allocation_seed": "commute-demo-seed-77"}),
            ("write_experiment", {"journey": JOURNEY, "experiment": "one-click", "revision": 1,
                                  "layer": LAYER, "slot_start": 0, "slot_end": 10000,
                                  "markets": [MARKET], "note": "pilot",
                                  "alternatives": [{"plan": VARIANT, "weight": 9999},
                                                   {"plan": "standard", "weight": 1}]}),
            ("write_experiment", {"journey": JOURNEY, "experiment": "one-click", "revision": 2,
                                  "layer": LAYER, "slot_start": 0, "slot_end": 10000,
                                  "markets": [MARKET], "note": "flipped",
                                  "alternatives": FLIPPED}),
            ("activate_experiment", {"journey": JOURNEY, "experiment": "one-click", "revision": 1}),
        ):
            self.app.dispatch(action, data)
        for index in range(4):
            self.app.dispatch("route_event", {"event": f"concurrent-receipt-{index}",
                                              "rider_key": f"walker-{index}", **SCOPE})
        self.app.dispatch("walk_campaign", {"journey": JOURNEY, "experiment": "one-click",
                                            "candidates": [1, 2]})

    def test_concurrent_issue_creates_only_the_minimum_tickets(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch("walk_issue",
                                            {"journey": JOURNEY, "experiment": "one-click"}),
                range(8)))
        created = [ticket for result, _ in results for ticket in result["created"]]
        self.assertEqual(len(created), 1)
        self.assertEqual(len({ticket["ticket"] for ticket in created}), 1)
        final = self.app.dispatch("walk_status", {"journey": JOURNEY, "experiment": "one-click"})[0]
        self.assertEqual(final["open_pairs"], [])
        self.assertEqual(final["tickets_issued"], 1)
