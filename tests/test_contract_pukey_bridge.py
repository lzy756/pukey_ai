"""Offline regressions for the public Python/native bridge contract."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from pukey_ai.actions import DllExecutor
from pukey_ai import tool
from pukey_ai.bridge import BridgeError, ConnectionClosed, PipeTimeout
from pukey_ai.policy_rules import RulesPolicy, card_usable, modal_dismissal
from pukey_ai.state import DllSnapshotBuilder, Ledger
from pukey_ai.tests.test_bridge import hello_result, make_client, response
from pukey_ai.tests.test_dll_session import Clock, FakeBridge


def glass(slot, degree=None):
    return {"slot": slot, "deg": degree, "deg_source": "check" if degree is not None else None,
            "destroyed": False, "blessings": 0}


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.peer = FakeBridge(menu=None)
        self.builder = DllSnapshotBuilder(self.peer)
        self.ledger = Ledger()
        self.executor = DllExecutor(self.peer, allow_spend=True)
        self.policy = RulesPolicy()

    def frame(self):
        return self.builder.snapshot_frame(self.ledger)

    def test_targeted_card_and_glass_are_separate_submissions(self):
        bindings = Path(__file__).resolve().parents[1] / "native" / "bindings.json"
        with bindings.open(encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["play_card"]["params"], {"SkillItemData": "$card"})
        self.peer.update(
            phase="select_trick", glasses=[glass(0, 1), glass(1, 2), glass(2, 25)],
            me={"alcohol": 15, "max": 30, "coins": 3},
            fam={"alcohol": 10, "max": 55},
            hand=[{"idx": 0, "face_up": True, "id": 4, "lv": 1, "usable": True, "cost": 0}],
        )

        def apply(name, args, params):
            detail = {"expected_cost": 0, "calls_started": 1}
            if name == "play_card":
                self.assertEqual(args, {"idx": 0})
                self.peer.update(phase="select_glass", hand=[], allowed=[1, 2],
                                 card_selected=4, effects=["skill_target"])
            else:
                self.assertEqual((name, args), ("select_glass", {"slot": 2}))
                detail["submitted_slot"] = args["slot"]
                self.peer.update(phase="select_trick", card_selected=None, effects=[])
            return {"reason": None, "spent": 0, "detail": detail}

        self.peer.on_execute = apply
        before = self.frame()
        action = self.policy.decide(before.state)
        # ISSUE-11: the play-card phase emits only the card index. The target glass is decided in the
        # following select_glass (skill_target) phase, never attached to play_card.
        self.assertEqual(action, {"act": "card", "idx": 0})
        # A manual play_card carrying a target that conflicts with the policy preference (slot 2) is
        # a protocol violation: rejected as unsupported with zero submissions, never validated then
        # silently dropped and re-decided by the policy.
        rejected = self.executor.execute({"act": "play_card", "idx": 0, "target": 1}, before)
        self.assertEqual((rejected.status, rejected.reason), ("rejected", "unsupported_action"))
        self.assertEqual(self.peer.calls, [])
        # Explicit two-phase commit: play_card({"idx": 0}) -> select_glass({"slot": 2}).
        first = self.executor.execute(action, before)
        self.assertEqual(first.confirm, "applied")
        self.assertNotIn("submitted_slot", first.detail)
        self.assertEqual(self.peer.calls[0][:2], ("play_card", {"idx": 0}))
        targeting = self.frame()
        self.assertEqual(self.policy.decide(targeting.state),
                         {"act": "select_glass", "slot": 2})
        second = self.executor.execute({"act": "select_glass", "slot": 2}, targeting)
        self.assertEqual((second.confirm, second.detail["submitted_slot"]), ("applied", 2))
        self.assertEqual(self.peer.calls[1][:2], ("select_glass", {"slot": 2}))
        # The named cup is no longer selectable in the second phase (slot 2 gone, allowed=[1]): the
        # stale slot is refused with zero submissions and the policy falls back to selectable slot 1.
        self.peer.update(phase="select_glass", hand=[], allowed=[1],
                         card_selected=4, effects=["skill_target"])
        stale = self.frame()
        committed = len(self.peer.calls)
        refused = self.executor.execute({"act": "select_glass", "slot": 2}, stale)
        self.assertEqual((refused.status, refused.reason),
                         ("rejected", "target_not_selectable"))
        self.assertEqual(len(self.peer.calls), committed)
        self.assertEqual(self.policy.decide(stale.state), {"act": "select_glass", "slot": 1})

    def test_drink_event_action_id_confirms_pending_selection(self):
        self.peer.update(phase="select_glass", allowed=[1], glasses=[glass(0), glass(1)])

        def apply(name, args, params):
            self.peer.update(phase="cheer", drink_events=[
                {"event_id": 1, "actor": "player", "who": "player",
                 "slot": None, "glass_key": None, "degree": 7, "deg_nominal": 7,
                 "alcohol_delta": 7, "action_id": params["action_id"],
                 "match_id": "m1", "deal_id": "d1"},
                {"event_id": 2, "actor": "player", "who": "player",
                 "slot": 1, "glass_key": "123-456", "degree": 12, "deg_nominal": 12,
                 "alcohol_delta": 12, "action_id": params["action_id"],
                 "match_id": "m1", "deal_id": "d1"},
            ])
            self.peer.context["last_event_id"] = 2
            return {"confirm": "unknown", "reason": "pending", "spent": 0,
                    "detail": {"expected_cost": 0, "calls_started": 1, "submitted_slot": 1}}

        self.peer.on_execute = apply
        attempt = self.executor.execute({"act": "select_glass", "slot": 1}, self.frame())
        after = self.frame()
        events = after.state["drink_events"]
        self.assertEqual([event["event_id"] for event in events], [1, 2])
        self.assertIsNone(events[0]["glass_key"])
        self.assertEqual(events[1]["action_id"], attempt.action_id)
        self.assertEqual(self.executor.confirm(attempt, after), "applied")
        self.assertEqual(self.ledger.known(), {1: (12, "drink")})

    def test_unreported_usable_uses_same_threshold_in_policy_and_executor(self):
        card = {"idx": 0, "face_up": True, "id": 1, "lv": None, "threshold": 8,
                "usable": None, "blocked": "unknown", "cost": 0}
        for alcohol, allowed in ((8, True), (7, False)):
            with self.subTest(alcohol=alcohol):
                self.peer.update(phase="select_trick", hand=[card],
                                 me={"alcohol": alcohol, "max": 30, "coins": 2})
                frame = self.frame()
                self.assertEqual(card_usable(frame.state["hand"][0], frame.state), allowed)
                action = {"act": "card", "idx": 0}
                self.assertEqual(self.policy.decide(frame.state),
                                 action if allowed else {"act": "skip_trick"})
                self.assertEqual(self.executor.check(action, frame),
                                 None if allowed else "card_unusable")

    def test_unreadable_discard_selection_and_eligible_fallback(self):
        self.peer.update(phase="discard", hand=[{"idx": 0}, {"idx": 1}])
        discard = {"active": True, "required": 2, "selected": None, "eligible": None,
                   "selection_known": False, "can_confirm": True}
        self.peer.update(discard=discard)
        frame = self.frame()
        self.assertIsNone(frame.state["discard"]["selected"])
        self.assertIsNone(frame.state["discard"]["eligible"])
        self.assertIs(frame.state["discard"]["can_confirm"], False)
        self.assertIsNone(self.policy.decide(frame.state))
        for action in ({"act": "discard", "idx": 1}, {"act": "confirm_discard"}):
            self.assertEqual(self.executor.execute(action, frame).reason, "focus_unknown")
        self.assertEqual(self.peer.calls, [])
        # ISSUE-06: an unknown candidate list stays unknown even when the selection is readable; it
        # is never rebuilt from the hand. A vetoed confirmation keeps the policy waiting.
        readable = {**discard, "selection_known": True, "can_confirm": False}
        self.peer.update(discard={**readable, "selected": [0]})
        frame = self.frame()
        self.assertIsNone(frame.state["discard"]["eligible"])
        self.assertIsNone(self.policy.decide(frame.state))
        self.assertEqual(self.executor.check({"act": "discard", "idx": 1}, frame), "focus_unknown")
        # An explicit candidate list is honoured as-is: a listed card passes ...
        self.peer.update(discard={**readable, "selected": [0], "eligible": [1]})
        frame = self.frame()
        self.assertEqual(frame.state["discard"]["eligible"], [1])
        self.assertIsNone(self.executor.check({"act": "discard", "idx": 1}, frame))
        # ... while an empty list proves no candidate is selectable.
        self.peer.update(discard={**readable, "selected": [0], "eligible": []})
        self.assertEqual(self.executor.check({"act": "discard", "idx": 1}, self.frame()),
                         "target_not_selectable")
        # ISSUE-06: CanConfirm()==false is final even when the selected count equals the required
        # count; the policy must not emit confirm_discard and the executor must reject it.
        self.peer.update(discard={**discard, "selected": [0, 1], "selection_known": True,
                                  "eligible": [], "can_confirm": False})
        frame = self.frame()
        self.assertIs(frame.state["discard"]["can_confirm"], False)
        self.assertNotEqual(self.policy.decide(frame.state), {"act": "confirm_discard"})
        self.assertEqual(self.executor.check({"act": "confirm_discard"}, frame),
                         "target_not_selectable")

    def test_native_menu_feeds_ledger_for_last_glass(self):
        self.peer.update(phase="select_glass", menu=[30, 12, 5],
                         glasses=[glass(0, 5), glass(1), glass(2)])
        self.assertIsNone(self.frame().state["glasses"][2]["deg"])
        self.peer.update(drink_events=[{"event_id": 1, "actor": "bartender", "slot": 1,
                                       "degree": 12, "match_id": "m1", "deal_id": "d1"}])
        remaining = self.frame().state["glasses"][2]
        self.assertEqual((remaining["deg"], remaining["deg_source"]), (30, "deduced"))

    def test_confirmed_menu_survives_play_board_to_shuffle(self):
        # ISSUE-14: play_board confirms menu [5, 1, 1] for d-1 and observes a slot mapping. The
        # following shuffle opens the new batch d-2 with the carried menu [1, 1, 5]: the old slot
        # mapping must be gone while the public menu stays available through select_glass.
        self.peer.context.update(match_id="m1", deal_id="d-1")
        self.peer.update(phase="play_board", menu=[5, 1, 1],
                         glasses=[glass(0, 5), glass(1), glass(2)])
        board = self.frame()
        self.assertEqual(board.state["menu"], [1, 1, 5])
        self.assertEqual(self.ledger.menu, [1, 1, 5])
        self.assertEqual(self.ledger.known(),
                         {0: (5, "check"), 1: (1, "deduced"), 2: (1, "deduced")})

        self.peer.context["deal_id"] = "d-2"
        self.peer.update(phase="shuffle", menu=[1, 1, 5], glasses=[])
        shuffled = self.frame()
        self.assertEqual(shuffled.state["menu"], [1, 1, 5])
        self.assertEqual(self.ledger.menu, [1, 1, 5])
        self.assertEqual(self.ledger.known(), {})

        self.peer.update(phase="select_glass", menu=[1, 1, 5], glasses=[glass(0), glass(1), glass(2)])
        picked = self.frame()
        self.assertEqual(picked.state["menu"], [1, 1, 5])
        self.assertEqual(self.ledger.menu, [1, 1, 5])
        self.assertEqual(self.ledger.known(), {})

    def test_same_degree_different_cups_are_both_recorded(self):
        # ISSUE-14: the same bartender drinks two distinct cups of degree 1 inside the native 750 ms
        # callback window. Both cup events must reach the ledger and the remaining slot 2 is then
        # deduced as the only leftover degree 5.
        self.peer.context.update(match_id="m1", deal_id="d1")
        self.peer.update(
            phase="select_glass", menu=[1, 1, 5],
            glasses=[glass(0), glass(1), glass(2)],
            drink_events=[
                {"event_id": 1, "actor": "bartender", "slot": 0, "glass_key": "101-1",
                 "degree": 1, "match_id": "m1", "deal_id": "d1"},
                {"event_id": 2, "actor": "bartender", "slot": 1, "glass_key": "102-1",
                 "degree": 1, "match_id": "m1", "deal_id": "d1"},
            ])
        frame = self.frame()
        self.assertEqual([event["event_id"] for event in frame.state["drink_events"]], [1, 2])
        self.assertEqual(self.ledger.known(),
                         {0: (1, "drink"), 1: (1, "drink"), 2: (5, "deduced")})
        remaining = frame.state["glasses"][2]
        self.assertEqual((remaining["deg"], remaining["deg_source"]), (5, "deduced"))

    def test_paid_action_distinguishes_missing_and_insufficient_ceiling(self):
        self.peer.update(phase="play_board", change={"cost": 10, "available": True})
        action = {"act": "reroll_board", "allow_spend": True}
        frame = self.frame()
        self.assertEqual(self.executor.execute(action, frame).reason, "spend_not_allowed")
        self.assertEqual(self.executor.execute({**action, "max_cost": 9}, frame).reason,
                         "cost_changed")
        self.assertEqual(self.peer.calls, [])

    def test_partial_modal_scan_with_no_active_modal_blocks_board(self):
        # ISSUE-07: an empty modal only proves "no blocking dialog" when the scan was complete; a
        # partial scan must fail closed before anything is submitted.
        self.peer.context["modal_scan_complete"] = False
        self.peer.update(modal=None)
        attempt = self.executor.execute({"act": "confirm_board"}, self.frame())
        self.assertEqual((attempt.status, attempt.reason), ("rejected", "focus_unknown"))
        self.assertEqual(self.peer.calls, [])

    def test_reward_modal_blocks_board_and_is_never_auto_closed(self):
        # ISSUE-07: the previously unmatched WB_RewardAcceptDialogue_C is now a non-dismissable
        # blocking modal; the policy proposes no dismissal and the executor never presses it.
        reward = {"kind": "reward", "modal_id": "reward-1", "blocking": True, "dismissable": False}
        self.peer.update(modal=reward)
        frame = self.frame()
        self.assertIsNone(self.policy.decide(frame.state))
        attempt = self.executor.execute({"act": "confirm_board"}, frame)
        self.assertEqual((attempt.status, attempt.reason), ("rejected", "modal_blocking"))
        self.assertEqual(self.executor.check({"act": "dismiss_modal"}, frame),
                         "target_not_selectable")
        self.assertEqual(self.peer.calls, [])
        # ISSUE-07: with a partial modal scan even the close request fails closed, zero submissions.
        self.peer.context["modal_scan_complete"] = False
        attempt = self.executor.execute({"act": "dismiss_modal"}, self.frame())
        self.assertEqual((attempt.status, attempt.reason), ("rejected", "focus_unknown"))
        self.assertEqual(self.peer.calls, [])

    def test_locked_top_level_tutorial_is_dismissed(self):
        # ISSUE-08: an ordinary input lock must not stop a verified, ready, top-level tutorial
        # dismissal from being submitted.
        modal = {"kind": "tutorial", "modal_id": "tut-1", "blocking": True,
                 "dismissable": True, "options": []}
        self.peer.update(phase="select_trick", input_locked=True, modal=modal)
        self.peer.context["modal_scan_complete"] = True

        def apply(name, args, params):
            self.assertEqual((name, args), ("dismiss_modal", {"modal_id": "tut-1"}))
            self.peer.update(modal=None, input_locked=False)
            return None

        self.peer.on_execute = apply
        clock = Clock()
        session = tool.GameSession(client=self.peer, clock=clock, sleep_fn=clock.sleep)
        self.addCleanup(session.close)
        session.auto_step(wait_ms=0)
        self.assertEqual([name for name, _, _ in self.peer.calls], ["dismiss_modal"])

    def test_undismissable_blocking_modal_is_rejected(self):
        cases = (
            {"kind": "tutorial", "modal_id": "tut-2", "blocking": True,
             "dismissable": False, "options": []},
            {"kind": "reward", "modal_id": "reward-2", "blocking": True,
             "dismissable": False},
        )
        for modal in cases:
            with self.subTest(kind=modal["kind"]):
                self.peer.calls.clear()
                self.peer.update(phase="select_trick", input_locked=True, modal=modal)
                self.peer.context["modal_scan_complete"] = True
                frame = self.frame()
                state = frame.state
                self.assertIs(state["modal"]["dismissable"], False)
                self.assertIsNone(modal_dismissal(state["modal"]))
                self.assertEqual(self.executor.check({"act": "dismiss_modal"}, frame),
                                 "target_not_selectable")
                self.assertIsNone(self.policy.decide(state))
                self.assertEqual(self.peer.calls, [])

    def test_reward_modal_is_never_treated_as_dismissable(self):
        # ISSUE-08: reward is gated by kind, so even a (hypothetically) dismissable-flagged reward
        # dialogue is never proposed or submitted.
        reward = {"kind": "reward", "modal_id": "reward-3", "blocking": True,
                  "dismissable": True,
                  "options": [{"id": "close", "enabled": True, "cost": 0}]}
        self.peer.update(phase="play_board", input_locked=True, modal=reward)
        self.peer.context["modal_scan_complete"] = True
        frame = self.frame()
        self.assertIsNone(modal_dismissal(frame.state["modal"]))
        self.assertIsNone(self.policy.decide(frame.state))
        self.assertIsNotNone(self.executor.check({"act": "dismiss_modal"}, frame))
        self.assertEqual(self.peer.calls, [])

    def test_full_pending_journal_does_not_resubmit(self):
        def reject(*_):
            raise BridgeError("ERR_ACTION_CACHE_FULL")

        self.peer.on_execute = reject
        out = self.submit_board()
        self.assertEqual(out["reason"], "action_cache_full")
        self.assertEqual([name for name, _, _ in self.peer.calls], ["confirm_board"])

    # ---------------------------------------------------------------- ISSUE-09
    def test_native_terminal_unknown_is_not_overridden_by_a_phase_change(self):
        # ISSUE-09 / scenario 1: action_status settles a terminal outcome_unknown. The picture even
        # moves to the exact phase a weak predicate would accept, yet the executor must keep
        # "unknown"/outcome_unknown, the session must report ok=False and the CLI must not exit 0.
        def pending(name, args, params):
            self.peer.update(phase="select_trick", hand=[])
            return {"confirm": "unknown", "reason": "pending",
                    "detail": {"expected_cost": 0, "calls_started": 1, "submitted": True,
                               "business_applied": False, "ui_exited": False,
                               "next_ready": False, "terminal": False}}

        self.peer.on_execute = pending
        polls = []

        def status(action_id, **_):
            polls.append(action_id)
            return {"action_id": action_id, "status": "done", "confirm": "unknown",
                    "reason": "outcome_unknown", "spent": 0,
                    "detail": {"submitted": True, "business_applied": False,
                               "ui_exited": False, "next_ready": False, "terminal": True}}

        self.peer.action_status = status
        clock = Clock()
        session = tool.GameSession(client=self.peer, clock=clock, sleep_fn=clock.sleep)
        self.addCleanup(session.close)
        out = session.act({"act": "confirm_board"}, wait_ms=0)
        self.assertEqual((out["status"], out["confirm"], out["reason"], out["ok"]),
                         ("done", "unknown", "outcome_unknown", False))
        self.assertEqual(len(self.peer.calls), 1)
        self.assertEqual(len(polls), 1)
        # The local phase evidence ("play_board" -> "select_trick") was available and ignored.
        self.assertEqual(out["after"]["phase"], "select_trick")
        # The CLI must not report success for this confirm=unknown result.
        with patch.object(tool.GameSession, "attach", return_value=None), \
                patch.object(tool.GameSession, "act", return_value=out), \
                patch.object(tool, "_print_json"):
            self.assertEqual(
                tool.main(["act", '{"act": "confirm_board"}', "--wait-ms", "0"]), 3)

    def test_cli_act_exit_code_requires_an_applied_confirm(self):
        # ISSUE-09: exit 0 requires both ok and confirm == "applied"; confirm=unknown never passes.
        cases = (({"ok": False, "status": "done", "confirm": "unknown"}, 3),
                 ({"ok": False, "status": "done", "confirm": "not_applied"}, 3),
                 ({"ok": True, "status": "done", "confirm": "unknown"}, 3),
                 ({"ok": True, "status": "done", "confirm": "applied"}, 0))
        for result, code in cases:
            with self.subTest(confirm=result["confirm"], ok=result["ok"]):
                with patch.object(tool.GameSession, "attach", return_value=None), \
                        patch.object(tool.GameSession, "act", return_value=result), \
                        patch.object(tool, "_print_json"):
                    self.assertEqual(
                        tool.main(["act", '{"act": "confirm_board"}', "--wait-ms", "0"]), code)

    def submit_board(self):
        clock = Clock()
        session = tool.GameSession(client=self.peer, clock=clock, sleep_fn=clock.sleep)
        self.addCleanup(session.close)
        return session.act({"act": "confirm_board"}, wait_ms=0)

    def test_cost_changed_preserves_native_reason(self):
        self.peer.on_execute = lambda *_: {"confirm": "unknown", "reason": "pending",
                                           "detail": {"expected_cost": 0, "calls_started": 1}}
        self.peer.action_status = lambda action_id, **_: {
            "action_id": action_id, "status": "done", "confirm": "unknown",
            "reason": "cost_changed", "spent": 200,
            "detail": {"business_applied": False, "ui_exited": False,
                       "next_ready": False, "terminal": True}}
        out = self.submit_board()
        self.assertEqual(out["reason"], "cost_changed")
        self.assertFalse(out["ok"])
        self.assertEqual([name for name, _, _ in self.peer.calls], ["confirm_board"])

    def test_session_waits_for_next_ready_before_returning(self):
        self.peer.on_execute = lambda *_: {"confirm": "unknown", "reason": "pending",
                                           "detail": {"expected_cost": 0, "calls_started": 1}}
        replies = [
            {"confirm": "applied", "reason": None,
             "detail": {"submitted": True, "business_applied": True, "ui_exited": False,
                        "next_ready": False, "terminal": True}},
            {"confirm": "applied", "reason": None,
             "detail": {"submitted": True, "business_applied": True, "ui_exited": False,
                        "next_ready": False, "terminal": True}},
            {"confirm": "applied", "reason": None,
             "detail": {"submitted": True, "business_applied": True, "ui_exited": True,
                        "next_ready": True, "terminal": True}},
        ]
        polls = []

        def status(action_id, **_):
            polls.append(action_id)
            item = replies.pop(0) if replies else {"confirm": "unknown", "reason": "pending",
                                                  "detail": {"terminal": False}}
            return {"action_id": action_id, "status": "done", "spent": 0, **item}

        self.peer.action_status = status
        out = self.submit_board()
        self.assertTrue(out["ok"])
        self.assertEqual(len(polls), 3)
        self.assertEqual(len(self.peer.calls), 1)


class TransportContractTests(unittest.TestCase):
    def dev_hello(self, request, transport):
        self.assertEqual(request["method"], "hello")
        self.assertEqual(request["params"]["mode"], "dev")
        return response(request["id"], {**hello_result(transport.pid), "mode": "dev"})

    def test_trace_poll_reconnects_once_and_preserves_the_cursor(self):
        def handler(request, transport):
            if request["method"] != "trace_poll":
                return self.dev_hello(request, transport)
            if len(transport.opens) == 1:
                transport.reads.append(ConnectionClosed("trace connection dropped"))
                return None
            return response(request["id"], {"events": [], "next": 15})

        client, transport = make_client(handler)
        self.addCleanup(client.close)
        client.hello(mode="dev")
        self.assertEqual(client.trace_poll(since=15, max_events=10), {"events": [], "next": 15})
        self.assertEqual(transport.methods(), ["hello", "trace_poll", "hello", "trace_poll"])
        self.assertEqual([request["params"] for request in transport.requests()
                          if request["method"] == "trace_poll"], [{"since": 15, "max": 10}] * 2)

    def test_trace_poll_timeout_is_a_read_error(self):
        def handler(request, transport):
            if request["method"] == "hello":
                return self.dev_hello(request, transport)
            transport.reads.append(PipeTimeout("trace deadline"))
            return None

        client, _ = make_client(handler)
        self.addCleanup(client.close)
        client.hello(mode="dev")
        with self.assertRaises(BridgeError) as caught:
            client.trace_poll()
        self.assertEqual(caught.exception.code, "timeout")


if __name__ == "__main__":
    unittest.main()
