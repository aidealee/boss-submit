"""Signed empty-detail evidence through the normal coordinator; no real page/contact."""
import time
import unittest
from threading import local
from unittest.mock import patch

import parallel_coordinator as coordinator
from ledger import Ledger
from storage import Checkpoint, write_json
import test_safe_slot_rotation as rotation_fixture


class DetailSourceRecovery(unittest.TestCase):
    setUp = rotation_fixture.SlotRotation.setUp
    step = rotation_fixture.SlotRotation.step
    state = rotation_fixture.SlotRotation.state
    worker = rotation_fixture.SlotRotation.worker
    review = rotation_fixture.SlotRotation.review
    register = rotation_fixture.SlotRotation.register
    start = rotation_fixture.SlotRotation.start
    cycle = rotation_fixture.SlotRotation.cycle
    drain = rotation_fixture.SlotRotation.drain
    native_lifecycle = rotation_fixture.SlotRotation.native_lifecycle

    def begin(self, feeds, *, healthy=(), replacements=(), untreated=()):
        self.native_lifecycle()
        tickets = self.start(feeds, replacements=replacements, stalled=tuple(range(len(feeds) + len(replacements))), goal=20)
        current = self.bridge.dom.side_effect

        def dom(tid, op, args):
            observed = current(tid, op, args)
            if op != "detail":
                return observed
            key = args.get("jobId")
            if key in healthy:
                return observed
            if key in untreated:
                return {"ready":False, "jd_section_found":False, "unfilled_detail":True,
                        "identity_unverified":True, "dialog":0}
            return {"ready":False, "jd_section_found":False, "unfilled_detail":True,
                    "identity_unverified":False, "dialog":0}
        self.bridge.dom.side_effect = dom
        # The production bounded polling runs unchanged. The fixture clock
        # advances per poll rather than per OS scheduler delay, deterministically
        # allowing multiple polls even under concurrent regression load.
        class PollClock:
            def __init__(self):
                self.thread = local()

            def monotonic(self):
                self.thread.ticks = getattr(self.thread, "ticks", 0) + 1
                return self.thread.ticks / 100

            def __getattr__(self, name):
                return getattr(time, name)
        clock = patch("browser.time", PollClock())
        clock.start()
        self.addCleanup(clock.stop)
        self.bridge.plan["timing"].update(panel_wait_seconds=0.025, panel_poll_seconds=0.005)
        return tickets

    def assert_not_sent(self):
        self.assertFalse(self.bridge.contacts)
        self.assertEqual(0, Ledger(self.root, readonly=True).cumulative_success())

    def advance(self, tickets, n):
        for _ in range(n):
            self.cycle(tickets)
            tickets = (self.state.get("subagent_wave") or {}).get("tickets", [])
            if not tickets:
                break
        return tickets

    def test_live_streak_deposits_cursor_and_opens_only_replacements_after_verified_finish(self):
        feeds = [["a1","a2","a3","unreadA"],["b1","b2","b3","unreadB"]]
        tickets = self.begin(feeds, replacements=[["c1","c2","c3","unreadC"],["d1","d2","d3","unreadD"]])
        old = {t["tab_id"] for t in tickets}
        self.drain(tickets)
        s = self.state
        self.assertEqual("parallel_wait", s["phase"])
        self.assertEqual("recheck-source-slots", coordinator.next_step(s))
        parents = [s["parallel"]["lanes"][k] for k in ("","@recommend/2")]
        self.assertTrue(all(row["code"] == coordinator.DETAIL_STALL for row in parents))
        self.assertEqual({"unreadA","unreadB"},{j["jobId"] for row in parents for j in row["detail_parked_pending"]})
        self.assertEqual(6, len(s["jd_reviews"]))
        self.assertTrue(all(item["status"] == "incomplete" for item in s["jd_reviews"].values()))
        self.assertEqual([], self.bridge.closed)
        self.only_inventory = True
        result = self.step("recheck-source-slots")
        self.only_inventory = False
        self.assertEqual(old, set(result["verified_closed_tab_ids"]))
        self.assertEqual(1, self.finishes)
        self.assertIn(self.bridge.user_tab, self.bridge.tabs)
        new = self.step("subagent-dispatch")
        self.assertEqual({1,2},{t["slot"] for t in new["tickets"]})
        self.assertFalse(old & {t["tab_id"] for t in new["tickets"]})
        self.wave = new["wave_id"]
        self.drain(new["tickets"])
        s = self.state
        for name in ("@recommend/3","@recommend/4"):
            self.assertEqual(coordinator.DETAIL_STALL_LIMIT,s["parallel"]["lanes"][name]["code"])
        self.assertFalse(coordinator._replacement_parents(s))
        self.assertIsNone(coordinator.next_step(s))
        self.assertEqual(1, self.finishes)
        self.assert_not_sent()

    def test_healthy_source_keeps_original_tab_and_next_worker(self):
        feeds = [["a1","a2","a3","deferred"], [f"h{i}" for i in range(9)]]
        tickets = self.begin(feeds, healthy=feeds[1], replacements=[["successor"]])
        old = {t["slot"]:t["tab_id"] for t in tickets}
        for _ in range(9):
            for ticket in tickets:
                self.review(ticket)
            answer = self.step("subagent-pump","--wave-id",self.wave)
            s = self.state
            if s["parallel"]["lanes"][""].get("code") == coordinator.DETAIL_STALL:
                break
            if (answer.get("next") or "").startswith("audit-request"):
                break
            tickets = s["subagent_wave"]["tickets"]
        # An independently reviewable candidate should remain normal. Neither
        # it nor its active worker is a side effect of retiring the other lane.
        self.assertEqual(coordinator.DETAIL_STALL, s["parallel"]["lanes"][""]["code"])
        live = s["parallel"]["lanes"]["@recommend/2"]
        self.assertEqual(("active",old[2]),(live["status"],live["target"]["tab_id"]))
        self.assertEqual(0,self.finishes)
        self.assertIn(old[2],self.bridge.tabs)
        self.assert_not_sent()

    def test_identity_uncertainty_and_old_events_do_not_open_recovery(self):
        feeds = [["a","b","c","d"]]
        tickets = self.begin(feeds, untreated={"b","c"}, replacements=[["new"]])
        self.advance(tickets, 5)
        s = self.state
        lane = s["parallel"]["lanes"][""]
        self.assertEqual("active",lane["status"])
        self.assertNotIn("detail_parked_pending",lane)
        self.assertNotIn("recommendation_successors",s["cross_page"])
        self.assertEqual(0,self.finishes)
        self.assert_not_sent()

    def test_late_challenge_or_active_operation_prevents_real_closer(self):
        tickets = self.begin([["a","b","c","unused"]], replacements=[["new"]])
        self.drain(tickets)
        cp = Checkpoint(self.root)
        state = cp.state
        self.assertTrue(coordinator._rotation_parents(state))
        for name, value in (("inflight", {"jobId":"old"}), ("pending_revision", {"old":True}),
                            ("subagent_wave", {"tickets":[{"tab_id":tickets[0]["tab_id"],"keyword":""}]})):
            prior = state.get(name)
            state[name] = value
            self.assertFalse(coordinator._rotation_parents(state),name)
            state[name] = prior
        cp.save(refresh_views=False)
        write_json(self.root / "batch_delivery_stop.json", {"reason":"Synthetic challenge","code":"risk_control"})
        result = self.step("recheck-source-slots")
        self.assertNotIn(tickets[0]["tab_id"],result.get("verified_closed_tab_ids",[]))
        self.assertEqual(0,self.finishes)
        self.assertNotIn("finish_browser_work",self.calls)
        self.assertIn(tickets[0]["tab_id"],self.bridge.tabs)
        self.assert_not_sent()
