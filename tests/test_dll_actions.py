# -*- coding: utf-8 -*-
import unittest

from pukey_ai.actions import ActionResult, DllExecutor
from pukey_ai.bridge import BridgeError
from pukey_ai.state import SnapshotFrame


def frame(phase="play_board", *, match="m-1", revision=4, **state):
    return SnapshotFrame(
        {"phase": phase, "in_game": True, "input_locked": False, "menu_locked": False,
         "me": {"coins": 434}, **state},
        {"bridge_epoch": "e-1", "match_id": match, "decision_revision": revision,
         "deal_id": "d-1", "last_event_id": 7},
    )


def discard_frame(selected=(), **fields):
    return frame("discard", hand=[{"idx": i} for i in range(4)],
                 discard={"required": 2, "eligible": [0, 1, 2],
                          "selected": list(selected), "can_confirm": len(selected) == 2},
                 **fields)


class FakeClient:
    bridge_epoch = "e-1"

    def __init__(self):
        self.requests = []
        self.reply = {"status": "done", "confirm": "applied"}
        self.closed = False

    def execute(self, action, args, **kwargs):
        self.requests.append((action, args, kwargs))
        if isinstance(self.reply, Exception):
            raise self.reply
        return {"action_id": kwargs["action_id"], **self.reply}

    def close(self):
        self.closed = True


class DllActionsTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.executor = DllExecutor(self.client)

    def assert_rejected(self, action, snapshot, reason, executor=None):
        executor = executor or self.executor
        before = len(self.client.requests)
        result = executor.execute(action, snapshot)
        self.assertEqual((result.status, result.confirm, result.reason),
                         ("rejected", "not_applied", reason))
        self.assertEqual(len(self.client.requests), before)

    def test_free_reroll_and_rpc_preconditions(self):
        s = frame(change={"cost": 0, "available": True})
        attempt = self.executor.execute({"act": "change_menu", "action_id": "test-a"}, s)
        self.assertEqual(attempt.to_dict(),
                         ActionResult("done", "applied", action_id="test-a").to_dict())
        self.assertEqual(self.client.requests, [
            ("reroll_board", {}, {"action_id": "test-a", "allow_spend": False,
                                   "max_cost": None, "expect_match_id": "m-1",
                                   "expect_revision": 4}),
        ])

    def test_charge_requires_both_opt_ins_budget_balance_and_enabled_button(self):
        executor = DllExecutor(self.client, allow_spend=True)
        s = frame(change={"cost": 200, "available": True})
        action = {"act": "reroll_board", "allow_spend": True, "max_cost": 200}
        self.assert_rejected(action, s, "spend_not_allowed")
        for invalid in ({}, {"allow_spend": 1, "max_cost": 250}, {"allow_spend": True}):
            self.assert_rejected({"act": "reroll_board", **invalid}, s, "spend_not_allowed", executor)
        # Authorized, but the quote exceeds the ceiling: the price moved.
        self.assert_rejected({"act": "reroll_board", "allow_spend": True, "max_cost": 199},
                             s, "cost_changed", executor)
        s.state["me"]["coins"] = 199
        self.assert_rejected(action, s, "insufficient_coins", executor)
        s.state["me"]["coins"] = 200
        s.state["change"]["available"] = False
        self.assert_rejected(action, s, "button_disabled", executor)
        s.state["change"]["cost"] = None
        self.assert_rejected(action, s, "cost_unknown", executor)
        s.state["change"] = {"cost": 200, "available": True}
        self.assertEqual(executor.execute(action, s).status, "done")
        self.assertEqual(self.client.requests[0][2]["allow_spend"], True)
        self.assertEqual(self.client.requests[0][2]["max_cost"], 200)

    def test_choose_uses_explicit_visible_option_and_checks_price(self):
        s = frame("suggest_rules", prompt={"options": ["accept", "change"], "default": 1},
                  trick_change={"cost": 200, "available": True})
        self.assert_rejected({"act": "choose"}, s, "target_not_selectable")
        self.assert_rejected({"act": "choose", "idx": 1}, s, "spend_not_allowed")
        self.executor.execute({"act": "choose", "idx": 0}, s)
        self.assertEqual(self.client.requests[0][:2], ("accept_trick", {}))
        s.state["prompt"]["options"] = ["change", "accept"]
        self.assert_rejected({"act": "choose", "idx": 0}, s, "spend_not_allowed")

    def test_modal_blocks_actions_and_only_selected_dismissal_is_sent(self):
        modal = {"id": "tutorial-1", "kind": "tutorial", "blocking": True, "dismissable": True,
                 "options": [{"id": "close", "enabled": True, "cost": 0},
                             {"id": "buy", "enabled": True, "cost": 200}]}
        s = frame(modal=modal)
        self.assert_rejected({"act": "confirm_board"}, s, "modal_blocking")
        self.assert_rejected({"act": "choose", "idx": 0}, s, "modal_blocking")
        self.assert_rejected({"act": "dismiss_modal", "option": "buy"}, s, "spend_not_allowed")
        self.assert_rejected({"act": "dismiss_modal", "modal_id": "stale", "option": "close"},
                             s, "stale_snapshot")
        self.assertEqual(self.executor.execute({"act": "wait", "ms": 0}, s).confirm, "applied")
        self.assertEqual(self.executor.execute({"act": "handback"}, s).status, "rejected")
        self.assertEqual(self.client.requests, [])
        attempt = self.executor.execute({"act": "dismiss_modal", "option": "close"}, s)
        self.assertEqual(attempt.status, "done")
        self.assertEqual(self.client.requests[0][:2],
                         ("dismiss_modal", {"modal_id": "tutorial-1", "option": "close"}))
        # Native zero-arg tutorial modal (WB_TutorialDialog_C::Confirm) with options=[]
        tut = {"modal_id": "tutorial-42-1", "kind": "tutorial", "widget": "WB_TutorialDialog_C",
               "blocking": True, "dismissable": True, "options": []}
        s_tut = frame(modal=tut)
        attempt2 = self.executor.execute({"act": "dismiss_modal"}, s_tut)
        self.assertEqual(attempt2.status, "done")
        self.assertEqual(self.client.requests[-1][:2],
                         ("dismiss_modal", {"modal_id": "tutorial-42-1"}))

    def test_reject_raw_input_wrong_phase_locked_and_stale(self):
        for action in ({"act": "key", "key": "enter"}, {"act": "pointer", "name": "change"}):
            self.assert_rejected(action, frame(), "unsupported_action")
        action = {"act": "confirm_board"}
        self.assert_rejected(action, frame("discard"), "wrong_phase")
        self.assert_rejected(action, frame(input_locked=True), "input_locked")
        self.assert_rejected(action, frame(revision=None), "stale_snapshot")
        s = frame()
        s.context["bridge_epoch"] = "old"
        self.assert_rejected(action, s, "stale_snapshot")
        self.executor.close()
        self.assertTrue(self.client.closed)

    def test_write_errors_preserve_action_id_and_do_not_retry(self):
        action = {"act": "confirm_board", "action_id": "test-b"}
        for code in ("ERR_BRIDGE_DISCONNECTED", "timeout", "ERR_OUTCOME_UNKNOWN"):
            with self.subTest(code=code):
                before = len(self.client.requests)
                self.client.reply = BridgeError(code)
                attempt = self.executor.execute(action, frame())
                self.assertEqual((attempt.confirm, attempt.reason, attempt.action_id),
                                 ("unknown", "outcome_unknown", "test-b"))
                self.assertEqual(len(self.client.requests), before + 1)
        for code in ("STALE_SNAPSHOT", "COST_CHANGED", "UNBOUND_ACTION", "SELFTEST_FAILED"):
            self.client.reply = BridgeError("ERR_" + code, detail={"ptr": 123, "x": 7})
            attempt = self.executor.execute(action, frame())
            self.assertEqual((attempt.confirm, attempt.reason, attempt.detail),
                             ("not_applied", code.lower(), {"x": 7}))

    def test_skip_board_waits_for_phase_and_ignores_coin_increase(self):
        for focus in ({"group": "play_board_buttons", "target": "change"},
                      {"group": "bottles", "target": 1}):
            s = frame(focus=focus)
            attempt = self.executor.execute({"act": "skip"}, s)
            self.assertEqual(self.client.requests[-1][0], "confirm_board")
            self.assertEqual(attempt.confirm, "unknown")
            self.assertEqual(self.executor.confirm(attempt, frame(me={"coins": 450})), "not_applied")
            self.assertEqual(self.executor.confirm(attempt, frame(None)), "unknown")
            self.assertEqual(self.executor.confirm(attempt, frame("select_trick")), "applied")
            self.assertEqual(self.executor.confirm(attempt, frame("select_trick", match="m-2")),
                             "unknown")

    def test_accept_cannot_be_confirmed_by_paid_rule_change(self):
        s = frame("suggest_rules", prompt={"trick": 11}, fam={"trick": 2})
        attempt = self.executor.execute({"act": "skip"}, s)
        self.assertEqual(self.client.requests[0][0], "accept_trick")
        after = frame("suggest_rules", me={"coins": 234}, prompt={"trick": 9})
        self.assertEqual(self.executor.confirm(attempt, after), "not_applied")
        after = frame("select_trick", me={"coins": 434}, fam={"trick": 11})
        self.assertEqual(self.executor.confirm(attempt, after), "applied")

    def test_discard_confirms_target_selection_or_completed_removal(self):
        s = discard_frame()
        for args in ({"idx": 3}, {"idxs": [0, 0]}, {"idxs": [0, 1, 2]},
                     {"idx": 0, "idxs": [1]}):
            self.assert_rejected({"act": "discard", **args}, s, "target_not_selectable")
        self.assert_rejected({"act": "confirm_discard"}, s, "target_not_selectable")
        attempt = self.executor.execute({"act": "discard", "idxs": [0, 1]}, s)
        self.assertEqual(self.client.requests[0][:2], ("discard", {"idxs": [0, 1]}))
        self.assertEqual(self.executor.confirm(attempt, discard_frame([1, 2])), "not_applied")
        self.assertEqual(self.executor.confirm(attempt, discard_frame([0, 1])), "applied")
        selected = discard_frame([0, 1])
        submit = self.executor.execute({"act": "confirm_discard"}, selected)
        self.assertEqual(self.client.requests[1][:2], ("confirm_discard", {}))
        same_phase = frame("discard", hand=[{}, {}])
        self.assertEqual(self.executor.confirm(submit, same_phase), "not_applied")
        after = frame("select_trick", hand=[{}, {}], discard=None)
        self.assertEqual(self.executor.confirm(submit, after), "applied")
        self.assertEqual(self.executor.confirm(attempt, after), "applied")

    def test_select_glass_requires_evidence_of_requested_slot(self):
        s = frame("select_glass", allowed=[0, 2])
        self.assert_rejected({"act": "glass", "slot": 1}, s, "target_not_selectable")
        attempt = self.executor.execute({"act": "glass", "slot": 0, "action_id": "pick"}, s)
        self.assertEqual(self.client.requests[0][:2], ("select_glass", {"slot": 0}))
        event = {"event_id": 8, "action_id": "pick", "deal_id": "d-1", "slot": 2}
        after = frame("cheer", drink_events=[event])
        self.assertEqual(self.executor.confirm(attempt, after), "not_applied")
        event.update(slot=0, action_id="another-action")
        self.assertEqual(self.executor.confirm(attempt, after), "not_applied")
        event.update(action_id="pick")
        self.assertEqual(self.executor.confirm(attempt, after), "applied")

    def test_play_card_and_other_semantic_actions(self):
        s = frame("select_trick", hand=[{"idx": 0, "usable": False},
                                        {"idx": 1, "usable": True, "cost": 0}])
        self.assert_rejected({"act": "card", "idx": 0}, s, "card_unusable")
        # ISSUE-11: a play_card that carries a target is a protocol violation, never a silent drop.
        self.assert_rejected({"act": "card", "idx": 1, "target": 2}, s, "unsupported_action")
        self.assertEqual(self.client.requests, [])
        result = self.executor.execute({"act": "card", "idx": 1}, s)
        self.assertEqual(self.client.requests[0][:2], ("play_card", {"idx": 1}))
        self.assertEqual(self.executor.confirm(result, frame("select_glass", hand=[])),
                         "applied")
        self.executor.execute({"act": "skip"}, s)
        self.assertEqual(self.client.requests[1][:2], ("skip_trick", {}))
        self.executor.execute({"act": "coin_flip"}, frame("coin_flip"))
        self.assertEqual(self.client.requests[2][:2], ("coin_flip", {}))


class StatusClient(FakeClient):
    """Bridge whose execute returns the in-flight placeholder."""

    def __init__(self):
        super().__init__()
        self.reply = {"status": "done", "confirm": "unknown", "reason": "pending"}
        self.statuses = []
        self.status_calls = []

    def action_status(self, action_id):
        self.status_calls.append(action_id)
        item = self.statuses.pop(0) if self.statuses else {
            "status": "done", "confirm": "unknown", "reason": "pending"}
        if isinstance(item, Exception):
            raise item
        return {"action_id": action_id, **item}


def rules_frame(coins=434, **state):
    s = frame("suggest_rules", prompt={"trick": 11, "options": ["accept", "change"]},
              trick_change={"cost": 300, "available": True}, **state)
    s.state["me"]["coins"] = coins
    return s


class PendingActionTests(unittest.TestCase):
    def setUp(self):
        self.client = StatusClient()
        self.executor = DllExecutor(self.client, allow_spend=True)

    def test_pending_placeholder_is_in_flight_not_terminal(self):
        attempt = self.executor.execute({"act": "confirm_board"}, frame())
        self.assertEqual((attempt.status, attempt.confirm, attempt.reason), ("done", "unknown", "pending"))
        self.client.reply = {"status": "done", "confirm": "unknown", "reason": "outcome_unknown",
                             "detail": {"calls_started": 1}}
        attempt = self.executor.execute({"act": "confirm_board"}, frame())
        self.assertEqual(attempt.reason, "pending")

    def test_confirm_polls_action_status_and_records_spent(self):
        action = {"act": "change_trick", "allow_spend": True, "max_cost": 300}
        attempt = self.executor.execute(action, rules_frame())
        self.assertEqual(attempt.reason, "pending")
        self.assertEqual(self.executor.confirm(attempt, rules_frame(input_locked=True)), "unknown")
        self.client.statuses = [{"status": "done", "confirm": "applied", "spent": 300}]
        self.assertEqual(self.executor.confirm(attempt, rules_frame(coins=134)), "applied")
        self.assertEqual((attempt.spent, attempt.reason), (300, None))
        self.assertEqual(len(self.client.status_calls), 2)
        # Settled: no further status queries.
        self.assertEqual(self.executor.confirm(attempt, rules_frame(coins=134)), "applied")
        self.assertEqual(len(self.client.status_calls), 2)

    def test_spent_falls_back_to_coin_drop(self):
        action = {"act": "change_trick", "allow_spend": True, "max_cost": 300}
        attempt = self.executor.execute(action, rules_frame())
        self.client.statuses = [{"status": "done", "confirm": "applied", "spent": 0}]
        self.assertEqual(self.executor.confirm(attempt, rules_frame(coins=134)), "applied")
        self.assertEqual(attempt.spent, 300)

    def test_accept_applied_by_status_but_charged_is_not_applied(self):
        attempt = self.executor.execute({"act": "accept_trick"}, rules_frame())
        self.client.statuses = [{"status": "done", "confirm": "applied"}]
        self.assertEqual(self.executor.confirm(attempt, rules_frame(coins=134)), "not_applied")
        attempt = self.executor.execute({"act": "accept_trick"}, rules_frame())
        self.client.statuses = [{"status": "done", "confirm": "not_applied", "reason": "no_ui_change"}]
        self.assertEqual(self.executor.confirm(attempt, rules_frame()), "not_applied")
        self.assertEqual(attempt.reason, "no_ui_change")

    def test_status_error_falls_back_to_frame_evidence(self):
        attempt = self.executor.execute({"act": "confirm_board"}, frame())
        self.client.statuses = [BridgeError("ERR_TIMEOUT")]
        self.assertEqual(self.executor.confirm(attempt, frame("select_trick")), "applied")

    def test_outcome_unknown_error_queries_status_once(self):
        self.client.reply = BridgeError("ERR_OUTCOME_UNKNOWN")
        self.client.statuses = [{"status": "done", "confirm": "applied", "spent": 0}]
        attempt = self.executor.execute({"act": "skip_trick"}, frame("select_trick"))
        self.assertEqual((attempt.status, attempt.confirm), ("done", "applied"))
        self.client.statuses = [{"status": "done", "confirm": "unknown", "reason": "pending"}]
        attempt = self.executor.execute({"act": "skip_trick"}, frame("select_trick"))
        self.assertEqual((attempt.confirm, attempt.reason), ("unknown", "pending"))
        self.client.statuses = [BridgeError("ERR_NOT_FOUND")]
        attempt = self.executor.execute({"act": "skip_trick"}, frame("select_trick"))
        self.assertEqual((attempt.confirm, attempt.reason), ("unknown", "outcome_unknown"))
        self.assertEqual(len(self.client.requests), 3)

    def test_cost_above_max_cost_is_cost_changed(self):
        s = rules_frame()
        result = self.executor.execute({"act": "change_trick", "allow_spend": True, "max_cost": 100}, s)
        self.assertEqual(result.reason, "cost_changed")
        result = self.executor.execute({"act": "change_trick", "allow_spend": True}, s)
        self.assertEqual(result.reason, "spend_not_allowed")
        result = DllExecutor(self.client).execute(
            {"act": "change_trick", "allow_spend": True, "max_cost": 300}, s)
        self.assertEqual(result.reason, "spend_not_allowed")
        result = self.executor.execute({"act": "change_trick", "allow_spend": True, "max_cost": 300},
                                       rules_frame(coins=299))
        self.assertEqual(result.reason, "insufficient_coins")
        self.assertEqual(self.client.requests, [])

    def test_discard_with_empty_selection_is_sent(self):
        attempt = self.executor.execute({"act": "discard", "idx": 0}, discard_frame())
        self.assertEqual(attempt.status, "done")
        self.assertEqual(self.client.requests[-1][:2], ("discard", {"idx": 0}))

    def test_terminal_unknown_is_not_overridden_by_a_phase_change(self):
        # ISSUE-09: a terminal outcome_unknown recorded by action_status is final. The phase really
        # moved to a successor a weak predicate would accept, and it must still stay unknown.
        attempt = self.executor.execute({"act": "confirm_board"}, frame())
        self.client.statuses = [{"status": "done", "confirm": "unknown",
                                 "reason": "outcome_unknown",
                                 "detail": {"submitted": True, "business_applied": False,
                                            "terminal": True}}]
        self.assertEqual(self.executor.confirm(attempt, frame("select_trick")), "unknown")
        self.assertEqual((attempt.confirm, attempt.reason, attempt._settled),
                         ("unknown", "outcome_unknown", True))
        # Terminal entries are never re-queried and never re-derived locally.
        queries = len(self.client.status_calls)
        self.assertEqual(self.executor.confirm(attempt, frame("select_trick")), "unknown")
        self.assertEqual(len(self.client.status_calls), queries)

    def test_cost_changed_terminal_is_preserved(self):
        action = {"act": "change_trick", "allow_spend": True, "max_cost": 300}
        attempt = self.executor.execute(action, rules_frame())
        self.client.statuses = [{"status": "done", "confirm": "unknown",
                                 "reason": "cost_changed", "spent": 300,
                                 "detail": {"terminal": True, "business_applied": False}}]
        self.assertEqual(self.executor.confirm(attempt, rules_frame(coins=134)), "unknown")
        self.assertEqual((attempt.confirm, attempt.reason), ("unknown", "cost_changed"))
        self.assertEqual(attempt.spent, 300)


if __name__ == "__main__":
    unittest.main()
