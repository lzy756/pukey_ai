# -*- coding: utf-8 -*-
"""Offline tests for pukey_ai.tool (AI exploration & full-keyboard control)."""
import unittest

from pukey_ai import input as input_mod
from pukey_ai import tool
from pukey_ai.input import FakeBackend


class StubBuilder(object):
    def __init__(self, state_fn):
        self._fn = state_fn
        self.tags = ["Bacchus.MainGame.State.PlayerSelectGlass", "Bacchus.MainGame.Camera.Mode.Near"]
        self.cam = "near"
        self.revealed = []

    def snapshot(self, ledger):
        s = dict(self._fn())
        glasses = []
        for slot in range(3):
            k = ledger.get(slot)
            glasses.append({
                "slot": slot,
                "deg": k["deg"] if k else None,
                "deg_source": k["source"] if k else None,
                "destroyed": None,
                "blessings": None,
            })
        s.setdefault("glasses", glasses)
        return s

    def active_tags(self):
        return list(self.tags)

    def camera_mode(self):
        return self.cam

    def revealed_degrees(self):
        return list(self.revealed)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.b = FakeBackend()
        self.b.fg_pid = 100
        self._old_backend = input_mod.backend
        self._old_pid = input_mod.GAME_PID
        input_mod.backend = self.b
        input_mod.GAME_PID = 100
        self.t = 0.0
        self.state = {
            "phase": "select_glass",
            "in_game": True,
            "input_locked": False,
            "menu_locked": False,
            "me": {"alcohol": 5, "max": 30, "coins": 10, "level": 5},
            "fam": {"alcohol": 0, "max": 60, "trick": None, "trick_gauge": 0, "trick_gauge_max": 3},
            "turn": 1,
            "round": 2,
            "menu": [1, 5, 9],
            "allowed": None,
            "hand": [],
            "card_selected": None,
            "focus_glass": None,
            "focus_card": None,
            "change": {"cost": None, "free_used": None, "available": None},
            "trick_change": {"cost": None, "available": None},
            "prompt": None,
            "effects": [],
        }
        orig_tap = input_mod.Keyboard.tap

        def fake_tap(key, ms=0):
            orig_tap(key, ms=0)
            vk = input_mod.VK[key] if isinstance(key, str) else key
            if vk == input_mod.VK["right"]:
                cur = self.state["focus_glass"]
                self.state["focus_glass"] = 1 if cur is None else (cur + 1) % 3
            elif vk == input_mod.VK["left"]:
                cur = self.state["focus_glass"]
                self.state["focus_glass"] = 0 if cur is None else (cur - 1) % 3
            elif vk == input_mod.VK["enter"]:
                self.state["phase"] = "other"

        self._old_tap = input_mod.Keyboard.tap
        input_mod.Keyboard.tap = fake_tap

        self.session = tool.GameSession(
            clock=lambda: self.t,
            sleep_fn=lambda dt: setattr(self, "t", self.t + dt),
        )
        self.session.builder = StubBuilder(lambda: self.state)

    def tearDown(self):
        input_mod.backend = self._old_backend
        input_mod.GAME_PID = self._old_pid
        input_mod.Keyboard.tap = self._old_tap

    def test_observe_returns_state_and_meta(self):
        obs = self.session.observe()
        self.assertEqual(obs["state"]["phase"], "select_glass")
        self.assertTrue(obs["meta"]["foreground"])
        self.assertEqual(obs["meta"]["camera_mode"], "near")
        self.assertIn("glass", obs["meta"]["legal_actions"])
        self.assertIn("key", obs["meta"]["legal_actions"])
        self.assertEqual(obs["meta"]["suggested_action"], {"act": "glass", "slot": 0})

    def test_press_wakes_focus_and_reports_diff(self):
        res = self.session.press(["right"], wait_ms=0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["sent"], ["right"])
        self.assertEqual(res["diff"]["focus_glass"], {"before": None, "after": 1})

    def test_press_rejects_bad_or_hotkey(self):
        res = self.session.press(["f12"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "unknown_key")

    def test_raw_enter_cannot_purchase_default_rule(self):
        self.state.update(phase="suggest_rules", me={"coins": 434},
                          focus={"group": "suggest_rules", "target": "change"},
                          trick_change={"cost": 200, "available": True})
        out = self.session.press("enter", wait_ms=0, allow_out_of_game=True)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "spend_not_allowed")
        self.assertEqual(out["sent"], [])
        self.assertEqual(self.b.events, [])

    def test_raw_navigation_stops_at_blocking_modal(self):
        self.state["modal"] = {"kind": "tutorial", "blocking": True, "dismissable": True}
        out = self.session.press("right", wait_ms=0)
        self.assertEqual(out["reason"], "modal_blocking")
        self.assertEqual(self.b.events, [])

    def test_act_glass_keyboard_only_from_unfocused(self):
        # No layout.json mouse coords at all, focus starts at None!
        res = self.session.act({"act": "glass", "slot": 2}, wait_ms=0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["confirm"], "applied")
        self.assertEqual(res["after"]["phase"], "other")
        # right (None->1), right (1->2), enter
        downs = [e[1] for e in self.b.events if e[0] == "key_down"]
        self.assertEqual(downs, [input_mod.VK["right"], input_mod.VK["right"], input_mod.VK["enter"]])

    def test_repl_json_and_shorthand(self):
        resp, q = self.session.handle_command('{"cmd":"observe"}')
        self.assertFalse(q)
        self.assertEqual(resp["state"]["round"], 2)

        resp, q = self.session.handle_command("k right")
        self.assertFalse(q)
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["after"]["focus_glass"], 1)

        resp, q = self.session.handle_command('{"cmd":"quit"}')
        self.assertTrue(q)

    def test_ledger_no_one_call_lag_and_blessing_no_wipe(self):
        # B1: first observe() after check shows deg immediately; Blessing
        # changing menu mid-turn does NOT wipe checked slots and updates deg.
        obs0 = self.session.observe()
        self.assertEqual([g["deg"] for g in obs0["state"]["glasses"]], [None, None, None])

        self.session.builder.revealed = [(0, 5)]
        obs1 = self.session.observe()
        self.assertEqual(obs1["state"]["glasses"][0]["deg"], 5)
        self.assertEqual(obs1["state"]["glasses"][0]["deg_source"], "check")

        # Mid-turn Blessing multiplies slot 0 from 5 -> 15 and updates menu
        self.state["menu"] = [1, 9, 15]
        self.session.builder.revealed = [(0, 15)]
        obs2 = self.session.observe()
        self.assertEqual(obs2["state"]["glasses"][0]["deg"], 15)

        # Next turn (turn increments) immediately clears on FIRST observe()
        self.state["turn"] = 2
        self.session.builder.revealed = []
        obs3 = self.session.observe()
        self.assertEqual([g["deg"] for g in obs3["state"]["glasses"]], [None, None, None])

    def test_act_pauses_confirm_timeout_while_input_locked(self):
        # B4: long input_locked animation (>5s) must not prematurely return unknown
        orig_tap = input_mod.Keyboard.tap

        def locked_tap(key, ms=0):
            orig_tap(key, ms=0)
            vk = input_mod.VK[key] if isinstance(key, str) else key
            if vk == input_mod.VK["enter"]:
                self.state["input_locked"] = True
                self.state["phase"] = "select_glass"

        input_mod.Keyboard.tap = locked_tap
        self.state["focus_glass"] = 0

        def adv_sleep(dt):
            self.t += dt
            # Stay locked for 6.5s (> DEFAULT_CONFIRM_WAIT=5.0s), then unlock into play_board
            if self.t >= 6.5:
                self.state["input_locked"] = False
                self.state["phase"] = "play_board"
                self.state["me"]["alcohol"] = 10

        self.session.sleep = adv_sleep
        res = self.session.act({"act": "glass", "slot": 0}, wait_ms=0, confirm_timeout=5.0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["confirm"], "applied")
        self.assertEqual(res["after"]["phase"], "play_board")
        self.assertEqual(res["after"]["me"]["alcohol"], 10)

    def _reset_state(self, **changes):
        self.state.update({
            "in_game": True, "input_locked": False, "menu_locked": False,
            "phase": "select_glass", "modal": None,
        })
        self.state.update(changes)

    def test_wait_ready_external_reports_blocker_from_one_frame(self):
        cases = [
            ({"input_locked": True}, "input_locked"),
            ({"modal": {"kind": "tutorial", "blocking": True, "dismissable": True}},
             "modal_blocking"),
            ({"input_locked": None}, "focus_unknown"),
            ({"phase": None}, "phase_timeout"),
            ({"in_game": False}, "wrong_phase"),
        ]
        for changes, expected in cases:
            with self.subTest(reason=expected):
                self._reset_state(**changes)
                reads = []
                original = self.session._raw_snapshot

                def read():
                    snap = original()
                    reads.append(snap)
                    return snap

                self.session._raw_snapshot = read
                try:
                    out = self.session.wait_ready(timeout=0)
                finally:
                    self.session._raw_snapshot = original
                self.assertFalse(out["ok"])
                self.assertEqual(out["reason"], expected)
                # One frame for state+meta: no extra snapshot during timeout.
                self.assertEqual(len(reads), 1)
                self.assertIs(out["state"], reads[-1])

    def test_wait_ready_external_meta_uses_the_same_ready_frame(self):
        # First read is a transition, second is ready, a third read would be
        # post_game: the old wait_settle()+observe() path reported that third
        # frame's meta against the second frame's state.
        self._reset_state(phase="other")
        base = dict(self.state)
        calls = []

        def state_fn():
            calls.append(1)
            if len(calls) == 1:
                return {**base, "phase": "other"}
            if len(calls) == 2:
                return {**base, "phase": "select_glass"}
            return {**base, "phase": "post_game"}

        self.session.builder = StubBuilder(state_fn)
        reads = []
        original = self.session._raw_snapshot

        def read():
            snap = original()
            reads.append(snap)
            return snap

        self.session._raw_snapshot = read
        try:
            out = self.session.wait_ready(timeout=1)
        finally:
            self.session._raw_snapshot = original
        self.assertTrue(out["ok"])
        self.assertEqual(out["state"]["phase"], "select_glass")
        self.assertIn("glass", out["meta"]["legal_actions"])
        self.assertIs(out["state"], reads[-1])
        self.assertEqual((len(reads), len(calls)), (2, 2))


if __name__ == "__main__":
    unittest.main()
