"""DLL integration with a scripted RPC peer and no desktop input."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pukey_ai import actions, tool
from pukey_ai.bridge import BridgeError


class Clock:
    def __init__(self):
        self.now = 0.0
        self.on_sleep = None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


class FakeBridge:
    pid = 123
    bridge_epoch = "epoch-a"
    level = "L2"

    def __init__(self, phase="play_board", **state):
        self.state = {
            "in_game": True, "input_locked": False, "menu_locked": False,
            "phase": phase, "me": {"coins": 434, "alcohol": 5, "max": 30},
            "menu": [1, 5, 9], "glasses": [], **state,
        }
        self.context = {"match_id": "m1", "deal_id": "d1", "decision_revision": 1, "last_event_id": 0}
        self.calls = []
        self.reads = 0
        self.closed = False
        self.on_execute = None
        self.on_snapshot = None

    def snapshot(self, *, after_event_id=None):
        self.reads += 1
        if self.on_snapshot:
            self.on_snapshot()
        return deepcopy({
            "context": {**self.context, "bridge_epoch": self.bridge_epoch, "seq": self.reads},
            "meta": {"active_tags": [self.state["phase"]], "private": "0xABC01234"},
            "state": self.state,
        })

    def update(self, **changes):
        self.state.update(changes)
        self.context["decision_revision"] += 1

    def execute(self, name, args, **params):
        self.calls.append((name, args, params))
        result = self.on_execute(name, args, params) if self.on_execute else None
        return {"status": "done", "confirm": "applied", "action_id": params["action_id"], **(result or {})}

    def status(self):
        return {"level": self.level, "address": "0xABC01234"}

    def inspect(self, what="widgets", **kwargs):
        return {"what": what, "widgets": [{"name": "visible", "DrinkDeck": [10], "ptr": "0xABC01234"}]}

    def trace_start(self, **kwargs):
        return {"resolved_functions": 2, "rng_state": 123}

    def trace_stop(self):
        return {"recorded": 2, "DrinkDeck": [99]}

    def trace_poll(self, since=0, max_events=200):
        return {"next": since + 1, "max": max_events,
                "events": [{"class": "PublicWidget", "hidden": "0xABC01234", "ptr": 900}]}

    def close(self):
        self.closed = True


class DllSessionTests(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge()
        self.clock = Clock()
        self.session = tool.GameSession(client=self.bridge, clock=self.clock, sleep_fn=self.clock.sleep)
        self.addCleanup(self.session.close)
        keyboard = patch("pukey_ai.input.Keyboard.tap", side_effect=AssertionError("unexpected keyboard input"))
        self.addCleanup(keyboard.stop)
        keyboard.start()

    def test_unattended_cli_rejected_before_attach(self):
        for args in (["auto"], ["auto", "--allow-auto"], ["observe", "--allow-auto"]):
            with self.subTest(args=args), patch.object(tool.GameSession, "attach") as attach, \
                    patch("sys.stderr"), self.assertRaises(SystemExit) as exc:
                tool.main(args)
            self.assertEqual(exc.exception.code, 2)
            attach.assert_not_called()

    def test_attach_and_cli_default_use_one_persistent_bridge(self):
        target = SimpleNamespace(pid=123)
        with patch.object(tool.injector, "resolve_target", return_value=target) as resolve, \
                patch.object(tool.injector, "ensure_loaded", return_value=SimpleNamespace(handshake_ok=True)) as load, \
                patch.object(tool.BridgeClient, "connect", return_value=self.bridge) as connect:
            session = tool.GameSession().attach(123, mode="dev", allow_spend=True, dll_path="bridge.dll")
            self.addCleanup(session.close)
            observations = [session.observe() for _ in range(3)]
            self.assertEqual(self.bridge.reads, 3)
            for observation in observations:
                self.assertEqual(observation["meta"]["active_tags"], [observation["state"]["phase"]])
                self.assertEqual(observation["context"]["decision_revision"], 1)
            resolve.assert_called_once_with(123)
            load.assert_called_once_with(target, "bridge.dll", mode="dev", timeout=10.0)
            connect.assert_called_once()
            self.assertEqual(connect.call_args.kwargs["mode"], "dev")
            self.assertTrue(connect.call_args.kwargs["allow_spend"])
            session.close()
            self.assertTrue(self.bridge.closed)
        with patch.object(tool.GameSession, "attach", return_value=None), \
                patch.object(tool.GameSession, "bridge_status", return_value={"level": "L2"}), \
                patch.object(tool, "_print_json") as output:
            self.assertEqual(tool.main(["status"]), 0)
            output.assert_called_once_with({"level": "L2"})

    def test_attach_failure_is_coded_and_has_no_external_fallback(self):
        with patch.object(tool.injector, "resolve_target", return_value=SimpleNamespace(pid=123)), \
                patch.object(tool.injector, "ensure_loaded", return_value=SimpleNamespace(
                    handshake_ok=False, error="dll_not_found")), \
                patch.object(tool.GameMemory, "attach") as external:
            with self.assertRaisesRegex(BridgeError, "dll_not_found"):
                tool.GameSession().attach(123)
            external.assert_not_called()

    def test_wait_phase_and_sanitized_diagnostics(self):
        self.clock.on_sleep = lambda: self.bridge.update(phase="select_trick") if self.clock.now >= 0.3 else None
        out = self.session.wait_phase(("select_trick", "discard"), timeout=1)
        self.assertTrue(out["reached"])
        self.assertEqual(out["phase"], "select_trick")
        self.assertAlmostEqual(out["elapsed"], 0.3)
        self.clock.on_sleep = None
        out = self.session.wait_phase("discard", timeout=0.25, poll=0.1)
        self.assertFalse(out["reached"])
        self.assertAlmostEqual(out["elapsed"], 0.25)
        self.assertEqual(self.session.handle_command("wait_phase select_trick")[0]["reached"], True)
        self.assertEqual(self.session.handle_command("status")[0], {"level": "L2"})
        self.assertEqual(self.session.handle_command("inspect bindings")[0],
                         {"what": "bindings", "widgets": [{"name": "visible"}]})
        self.assertEqual(self.session.trace_start(), {"resolved_functions": 2})
        self.assertEqual(self.session.trace_stop(), {"recorded": 2})
        out, _ = self.session.handle_command('trace poll {"since": 2, "max_events": 900}')
        self.assertEqual(out["max"], 500)
        self.assertEqual(out["next"], 3)
        self.assertNotIn("ptr", out["events"][0])
        self.assertIsNone(out["events"][0].get("hidden"))

    def test_default_spend_guard_and_explicit_opt_in(self):
        self.bridge.update(phase="suggest_rules", prompt={"trick": 9, "options": ["accept", "change"], "default": 1},
                           trick_change={"cost": 200, "available": True})
        action = {"act": "change_trick", "allow_spend": True, "max_cost": 200}
        obs = self.session.observe()
        self.assertEqual(obs["meta"]["legal_actions"], ["accept_trick"])
        self.assertEqual(obs["meta"]["suggested_action"], {"act": "accept_trick"})
        for attempt in (action, {"act": "choose", "idx": 1}):
            self.assertEqual(self.session.act(attempt, wait_ms=0)["reason"], "spend_not_allowed")
        self.assertEqual(self.bridge.calls, [])
        self.bridge.state["me"]["coins"] = 199
        opted = tool.GameSession(client=self.bridge, allow_spend=True, clock=self.clock, sleep_fn=self.clock.sleep)
        self.assertEqual(opted.act(action)["reason"], "insufficient_coins")
        self.bridge.state["me"]["coins"] = 434
        self.assertEqual(opted.act({**action, "max_cost": 199})["reason"], "cost_changed")
        self.assertEqual(opted.act({"act": "change_trick"})["reason"], "spend_not_allowed")
        self.bridge.on_execute = lambda *_: {"spent": 200}
        out = opted.act(action, wait_ms=0)
        self.assertEqual((out["confirm"], out["spent"]), ("applied", 200))
        _, _, params = self.bridge.calls[0]
        self.assertEqual((params["allow_spend"], params["max_cost"]), (True, 200))

    def test_free_board_uses_no_paid_authorization(self):
        self.bridge.update(change={"cost": 0, "available": True, "free_remaining": 1})
        self.assertIn("reroll_board", self.session.observe()["meta"]["legal_actions"])
        out, _ = self.session.handle_command("reroll_board")
        self.assertEqual((out["status"], out["spent"]), ("done", 0))
        self.assertFalse(self.bridge.calls[0][2]["allow_spend"])

    def test_session_keeps_rpc_outcome_unknown(self):
        def lost(*args):
            raise BridgeError("outcome_unknown")

        self.bridge.on_execute = lost
        out = self.session.act({"act": "confirm_board"}, wait_ms=0)
        self.assertEqual((out["confirm"], out["reason"]), ("unknown", "outcome_unknown"))
        # ISSUE-09: an unconfirmed outcome is never reported as success, and the CLI act exit code
        # is non-zero (0 only for ok + confirm=applied).
        self.assertIs(out["ok"], False)
        self.assertIsInstance(out["action_id"], str)
        self.assertEqual(len(self.bridge.calls), 1)

    def pending_bridge(self, settle_after=3, spent=0):
        """execute returns the in-flight placeholder; action_status settles later."""
        self.bridge.on_execute = lambda *_: {"confirm": "unknown", "reason": "pending"}
        polls = []

        def status(action_id, **_):
            polls.append(action_id)
            if len(polls) < settle_after:
                return {"action_id": action_id, "status": "done", "confirm": "unknown", "reason": "pending"}
            return {"action_id": action_id, "status": "done", "confirm": "applied", "spent": spent}

        self.bridge.action_status = status
        return polls

    def test_session_polls_pending_until_action_status_applies(self):
        polls = self.pending_bridge(settle_after=4)
        out = self.session.act({"act": "confirm_board"}, wait_ms=0)
        self.assertEqual((out["status"], out["confirm"], out["reason"]), ("done", "applied", None))
        self.assertEqual(len(polls), 4)
        self.assertEqual(len(self.bridge.calls), 1)

    def test_session_reports_confirmed_spent(self):
        self.bridge.update(phase="suggest_rules", prompt={"trick": 9, "options": ["accept", "change"]},
                           trick_change={"cost": 300, "available": True})
        self.pending_bridge(settle_after=2, spent=300)
        opted = tool.GameSession(client=self.bridge, allow_spend=True, clock=self.clock, sleep_fn=self.clock.sleep)
        out = opted.act({"act": "change_trick", "allow_spend": True, "max_cost": 300}, wait_ms=0)
        self.assertEqual((out["confirm"], out["spent"]), ("applied", 300))
        self.assertEqual(opted.act({"act": "change_trick", "allow_spend": True, "max_cost": 100},
                                   wait_ms=0)["reason"], "cost_changed")

    def test_slow_actions_get_a_longer_confirm_window(self):
        self.assertEqual(tool.confirm_wait(SimpleNamespace(_action={"act": "confirm_board"}), 5.0), 15.0)
        self.assertEqual(tool.confirm_wait(SimpleNamespace(_action={"act": "select_glass"}), 5.0), 15.0)
        self.assertEqual(tool.confirm_wait(SimpleNamespace(_action={"act": "accept_trick"}), 5.0), 5.0)
        # Still pending after the default 5 s, settled within the 15 s board window.
        polls = self.pending_bridge(settle_after=60)
        out = self.session.act({"act": "confirm_board"}, wait_ms=0)
        self.assertEqual(out["confirm"], "applied")
        self.assertGreater(self.clock.now, tool.DEFAULT_CONFIRM_WAIT)
        self.assertEqual(len(polls), 60)

    def test_dev_inspect_keeps_handle_ptr_but_drops_secrets(self):
        dev = tool.GameSession(client=self.bridge, mode="dev", clock=self.clock, sleep_fn=self.clock.sleep)
        out = dev.inspect("objects")
        self.assertEqual(out["widgets"], [{"name": "visible", "ptr": "0xABC01234"}])
        self.assertEqual(self.session.inspect("objects")["widgets"], [{"name": "visible"}])

    # -- ISSUE-13: wait_ready reports the real blocker, never a false success --

    def blocked_ready(self, reason, **state):
        self.bridge.update(**state)
        out = self.session.wait_ready(timeout=0)
        self.assertIs(out["ok"], False)
        self.assertEqual(out["reason"], reason)
        self.assertEqual(out["state"]["phase"], self.bridge.state["phase"])
        return out

    def test_wait_ready_reports_unknown_input_lock(self):
        out = self.blocked_ready(actions.FOCUS_UNKNOWN, input_locked=None)
        self.assertIsNone(out["state"]["input_locked"])

    def test_wait_ready_reports_unknown_menu_lock(self):
        out = self.blocked_ready(actions.FOCUS_UNKNOWN, menu_locked=None)
        self.assertIsNone(out["state"]["menu_locked"])

    def test_wait_ready_keeps_waiting_while_input_locked(self):
        self.bridge.update(input_locked=True)
        out = self.session.wait_ready(timeout=0.05)
        self.assertIs(out["ok"], False)
        self.assertEqual(out["reason"], actions.INPUT_LOCKED)
        self.assertIs(out["state"]["input_locked"], True)
        self.assertGreaterEqual(self.clock.now, 0.05)

    def test_wait_ready_reports_blocking_tutorial_modal(self):
        self.blocked_ready(actions.MODAL_BLOCKING, modal={
            "kind": "tutorial", "blocking": True, "dismissable": True})

    def test_wait_ready_reports_missing_phase_as_timeout(self):
        self.blocked_ready(actions.PHASE_TIMEOUT, phase=None)

    def test_wait_ready_returns_the_ready_frame_after_transition(self):
        self.bridge.update(phase="other", input_locked=False)

        def on_sleep():
            if self.clock.now >= 0.1:
                self.bridge.update(phase="select_glass", input_locked=False)

        self.clock.on_sleep = on_sleep
        out = self.session.wait_ready(timeout=0.5)
        self.assertIs(out["ok"], True)
        self.assertEqual(out["state"]["phase"], "select_glass")
        # state and meta come from one frame: FakeBridge stamps active_tags
        # with the phase of the same deepcopy it returns.
        self.assertEqual(out["meta"]["active_tags"], ["select_glass"])
        self.assertEqual(out["context"]["decision_revision"],
                         self.bridge.context["decision_revision"])
        # One frame for state+meta: no extra snapshot after readiness.
        self.assertEqual(self.bridge.reads, 2)


if __name__ == "__main__":
    unittest.main()
