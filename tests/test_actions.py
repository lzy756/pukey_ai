# -*- coding: utf-8 -*-
import copy
import unittest

from pukey_ai import actions
from pukey_ai import input as input_mod
from pukey_ai.input import FakeBackend


def snap(phase="select_glass", **kw):
    s = {"phase": phase, "in_game": True, "input_locked": False,
         "menu_locked": False, "focus_glass": 1, "card_selected": None,
         "menu": [3, 4], "prompt": None,
         "me": {"coins": 5}, "fam": {"trick": 2}, "hand": [{"idx": 0}, {"idx": 1}]}
    s.update(kw)
    return s


# The tool is keyboard-only (hard rule: no mouse, resolution-independent), so
# the only layout data that matters is a key override.
LAYOUT = {}


class RunTests(unittest.TestCase):
    def setUp(self):
        self.b = FakeBackend()
        self._old = input_mod.backend
        self._old_settle = actions.NAV_SETTLE
        self._old_waits = (actions.GLASS_MOVE_WAIT, actions.GLASS_WAKE_WAIT,
                           actions.NAV_STEP, actions.TARGET_DELAY)
        actions.NAV_SETTLE = 0.0
        actions.GLASS_MOVE_WAIT = 0.05
        actions.GLASS_WAKE_WAIT = 0.05
        actions.NAV_STEP = 0.0
        actions.TARGET_DELAY = 0.0
        input_mod.backend = self.b
        self._old_pid = input_mod.GAME_PID
        input_mod.GAME_PID = 1
        self.b.fg_pid = 1
        self.layout = copy.deepcopy(LAYOUT)
        # make taps feed a game model so focus stepping can be observed
        self.on_key = None
        orig_tap = input_mod.Keyboard.tap

        def tap(key, ms=30):
            orig_tap(key, ms)
            if self.on_key:
                self.on_key(input_mod.VK[key] if isinstance(key, str) else key)
        self._old_tap = input_mod.Keyboard.tap
        input_mod.Keyboard.tap = tap

    def tearDown(self):
        (actions.GLASS_MOVE_WAIT, actions.GLASS_WAKE_WAIT,
         actions.NAV_STEP, actions.TARGET_DELAY) = self._old_waits
        actions.NAV_SETTLE = self._old_settle
        input_mod.backend = self._old
        input_mod.GAME_PID = self._old_pid
        input_mod.Keyboard.tap = self._old_tap

    def act(self, action, state, layout=None):
        return actions.run_action(action, lambda: state,
                                self.layout if layout is None else layout)

    def downs(self):
        return [e[1] for e in self.b.events if e[0] == "key_down"]

    def moves(self):
        return [e for e in self.b.events if e[0] == "set_cursor"]

    def test_legal_table(self):
        self.assertEqual(actions.LEGAL["glass"], frozenset(["select_glass"]))
        self.assertIn("play_board", actions.LEGAL["skip"])
        self.assertEqual(actions.min_interval, 0.25)

    def test_rejected_send_nothing(self):
        cases = [
            ({"act": "glass", "slot": 1}, snap(phase="play_board")),
            ({"act": "glass", "slot": 1}, snap(input_locked=True)),
            ({"act": "glass", "slot": 1}, snap(menu_locked=True)),
            ({"act": "glass", "slot": 3}, snap()),          # 0-based: 3 is out of range
            ({"act": "glass"}, snap()),
            ({"act": "card", "idx": "x"}, snap(phase="select_trick")),
            ({"act": "card", "idx": 0, "target": 3}, snap(phase="select_trick")),
            ({"act": "card", "idx": 0, "target": 4}, snap(phase="select_trick")),
            ({"act": "wait", "ms": -1}, snap()),
            ({"act": "choose", "idx": 0}, snap(phase="play_board")),
            ({"act": "shot"}, snap()),
            ({"act": "glass"}, snap()),
            ({"act": "wait", "ms": "x"}, snap()),
        ]
        for action, state in cases:
            self.assertEqual(self.act(action, state), "rejected",
                             "%r should be rejected" % (action,))
            self.assertEqual(self.b.events, [], "%r sent input" % (action,))
        self.assertEqual(self.act({"act": "shot"}, snap()), "rejected")
        self.assertEqual(self.act("glass", snap()), "unknown_action")
        self.assertEqual(self.act({"act": "bogus"}, snap()), "unknown_action")
        self.assertEqual(self.b.events, [])

    def test_rejected_not_foreground(self):
        self.b.fg_pid = 99
        self.assertEqual(self.act({"act": "glass", "slot": 1}, snap()), "rejected")
        self.assertEqual(self.b.events, [])

    def test_glass_focus_steps(self):
        # focus_glass and slot are 0-based: slot 2 is the third glass.
        s = snap(focus_glass=0)
        self.on_key = lambda vk: s.__setitem__("focus_glass", s["focus_glass"] + 1) \
            if vk == 0x27 else None
        self.assertEqual(self.act({"act": "glass", "slot": 2}, s), "done")
        self.assertEqual(self.downs(), [0x27, 0x27, 0x0D])
        self.assertEqual(self.moves(), [])

    def test_glass_first_slot_needs_no_move(self):
        s = snap(focus_glass=0)
        self.assertEqual(self.act({"act": "glass", "slot": 0}, s), "done")
        self.assertEqual(self.downs(), [0x0D])
        self.assertEqual(self.moves(), [])

    def test_glass_stops_sending_when_locked_midway(self):
        s = snap(focus_glass=0)
        self.on_key = lambda vk: s.__setitem__("input_locked", True) if vk == 0x27 else None
        self.assertEqual(self.act({"act": "glass", "slot": 2}, s), "rejected")
        self.assertEqual(self.downs(), [0x27])  # no Enter after the lock
        self.assertEqual(self.moves(), [])

    def test_glass_unfocused_and_wake_fails(self):
        # Focus stays unreadable after the wake tap: report it, never press
        # Enter blind (that drank a glass the user did not ask for).
        s = snap(focus_glass=None)
        self.assertEqual(self.act({"act": "glass", "slot": 2}, s, {}), "rejected")
        self.assertEqual(self.downs(), [0x27])

    def test_glass_wakes_keyboard_focus_when_unfocused(self):
        s = snap(focus_glass=None)
        self.on_key = lambda vk: s.__setitem__(
            "focus_glass", 1 if s["focus_glass"] is None else (s["focus_glass"] + 1) % 3
        ) if vk == 0x27 else None
        self.assertEqual(self.act({"act": "glass", "slot": 2}, s, {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x27, 0x0D])
        self.assertEqual(self.moves(), [])

    def test_glass_target_of_a_selected_card(self):
        # A card that needs a target (查验/干预) is followed by the same
        # arrow-key + Enter glass pick as a normal drink selection.
        s = snap(focus_glass=None, card_selected=1)
        self.on_key = lambda vk: s.__setitem__("focus_glass", 1) \
            if vk == 0x27 and s["focus_glass"] is None else None
        self.assertEqual(self.act({"act": "glass", "slot": 1}, s, {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x0D])
        self.assertEqual(self.moves(), [])

    def test_key_action(self):
        s = snap(phase="play_board",
                 focus={"group": "play_board_buttons", "target": "change"})
        key = {"act": "key", "keys": ["right", "enter"]}
        self.assertEqual(self.act(key, s, {}), "rejected")
        self.assertEqual(self.downs(), [0x27])
        self.b.events[:] = []
        self.on_key = lambda vk: s["focus"].update(target="confirm_board") if vk == 0x27 else None
        self.assertEqual(self.act(key, s, {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x0D])
        self.b.events[:] = []
        self.assertEqual(self.act({"act": "key", "keys": ["f12"]}, s, {}), "rejected")
        self.assertEqual(self.b.events, [])

    def test_card_and_target(self):
        s = snap(phase="select_trick", focus_glass=1,
                 hand=[{"idx": 0}, {"idx": 1}, {"idx": 2}])
        self.assertEqual(self.act({"act": "card", "idx": 1, "target": 1}, s), "done")
        # right to card 1, Enter plays it, Enter picks the already-focused glass.
        self.assertEqual(self.downs(), [0x27, 0x0D, 0x0D])
        self.assertEqual(self.moves(), [])

    def test_card_keyboard_without_coords(self):
        # No calibrated hand points: focus sits on the first navigable card
        # when the stage opens, so right x usable-rank lands on the card.
        s = snap(phase="select_trick",
                 hand=[{"idx": 0}, {"idx": 1}, {"idx": 2}])
        self.assertEqual(self.act({"act": "card", "idx": 2}, s, {"hand": []}), "done")
        self.assertEqual(self.downs(), [0x27, 0x27, 0x0D])

    def test_card_rank_is_hand_index(self):
        # Live (screenshot walk): every card takes focus, including one whose
        # requirement is unmet, so card k is k taps from the unselected row.
        s = snap(phase="select_trick",
                 hand=[{"idx": 0, "usable": False}, {"idx": 1, "usable": True},
                       {"idx": 2, "usable": True}])
        self.assertEqual(self.act({"act": "card", "idx": 2}, s, {"hand": []}), "done")
        self.assertEqual(self.downs(), [0x27, 0x27, 0x0D])

    def test_card_unusable_still_navigates(self):
        # Enter on it does nothing in game, but the tool must not claim a
        # different card's position: the row index is the hand index.
        s = snap(phase="select_trick",
                 hand=[{"idx": 0, "usable": True}, {"idx": 1, "usable": False}])
        self.assertEqual(self.act({"act": "card", "idx": 1}, s, {"hand": []}), "done")
        self.assertEqual(self.downs(), [0x27, 0x0D])

    def test_card_keyboard_target(self):
        # Targeted card without hand/glass points: Enter plays the card, then
        # the glass focus is stepped by keys like a plain `glass` action.
        s = snap(phase="select_trick", focus_glass=0)
        def on_key(vk):
            if vk == 0x27:
                s["focus_glass"] = min(2, s["focus_glass"] + 1)
            elif vk == 0x25:
                s["focus_glass"] = max(0, s["focus_glass"] - 1)
        self.on_key = on_key
        self.assertEqual(self.act({"act": "card", "idx": 0, "target": 2}, s, {"hand": []}),
                         "done")
        self.assertEqual(self.downs(), [0x0D, 0x27, 0x27, 0x0D])

    def test_choose_accept_and_change_on_rule_screen(self):
        # Live: 梵诡 screen offers [更改(硬币)][接受], focus starts on 更改.
        s = snap(phase="suggest_rules",
                 prompt={"trick": 17, "options": ["accept", "change"], "default": 1},
                 focus={"group": "suggest_rules", "target": "change"})
        self.on_key = lambda vk: s["focus"].update(target="accept") if vk == 0x27 else None
        self.assertEqual(self.act({"act": "choose", "idx": 0}, s, {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x0D])
        self.b.events[:] = []
        self.assertEqual(self.act({"act": "choose", "idx": 1}, s, {}), "rejected")
        self.assertEqual(actions.last_reason, "cost_unknown")
        self.assertEqual(self.downs(), [])

    def test_choose_prompt_any_phase(self):
        # Unknown option names fall back to list navigation (S x idx + Enter).
        s = snap(phase="other", prompt={"options": ["a", "b"], "default": 1})
        self.assertEqual(self.act({"act": "choose", "idx": 1}, s), "done")
        self.assertEqual(self.downs(), [0x53, 0x0D])
        self.assertEqual(self.moves(), [])

    def test_choose_keyboard_fallback(self):
        s = snap(phase="coin_flip")
        self.assertEqual(self.act({"act": "choose", "idx": 2}, s, {}), "done")
        self.assertEqual(self.downs(), [0x53, 0x53, 0x0D])

    def test_buttons(self):
        board = snap(phase="play_board", change={"cost": 0, "available": True},
                     focus={"group": "play_board_buttons", "target": "change"})
        self.assertEqual(self.act({"act": "change_menu"}, board), "done")
        self.assertEqual(self.act({"act": "change_trick"}, snap(phase="suggest_rules")), "rejected")
        self.assertEqual(actions.last_reason, "cost_unknown")
        self.assertEqual(self.downs(), [0x25, 0x0D])
        self.assertEqual(self.moves(), [])
        # A layout keymap overrides the default sequence.
        self.b.events[:] = []
        self.assertEqual(self.act({"act": "change_menu"}, board,
                                  {"keymap": {"change": ["enter"]}}), "done")
        self.assertEqual(self.downs(), [0x0D])

    def test_external_explicit_authorization(self):
        state = snap(phase="suggest_rules", me={"coins": 434},
                     trick_change={"cost": 200, "available": True},
                     focus={"group": "suggest_rules", "target": "change"})
        action = {"act": "change_trick", "allow_spend": True, "max_cost": 200}
        denied = actions.ExternalExecutor().execute(action, state)
        self.assertEqual(denied.reason, "spend_not_allowed")
        self.assertEqual(self.downs(), [])
        allowed = actions.ExternalExecutor(allow_spend=True)
        self.assertEqual(allowed.execute(action, state).status, "done")
        self.assertEqual(self.downs(), [0x0D])

    def test_external_stops_on_changed_quote(self):
        state = snap(phase="play_board", me={"coins": 434},
                     change={"cost": 100, "available": True},
                     focus={"group": "play_board_buttons", "target": "change"})
        self.on_key = lambda vk: state["change"].update(cost=200)
        action = {"act": "change_menu", "allow_spend": True, "max_cost": 200}
        result = actions.ExternalExecutor(allow_spend=True).execute(action, lambda: state)
        self.assertEqual(result.reason, "cost_changed")
        self.assertEqual(self.downs(), [0x25])

    def test_static_external_frame_requires_current_button(self):
        state = snap(phase="play_board", focus={"group": "bottles", "target": 0})
        executor = actions.ExternalExecutor()
        self.assertEqual(executor.execute({"act": "confirm_board"}, state).reason, "focus_unknown")
        self.assertEqual(self.downs(), [])
        state["focus"] = {"group": "play_board_buttons", "target": "confirm_board"}
        self.assertEqual(executor.execute({"act": "confirm_board"}, state).status, "done")
        self.assertEqual(self.downs(), [0x0D])

    def test_paid_pointer_and_unverified_board_prompt_send_no_input(self):
        state = snap(phase="suggest_rules", trick_change={"cost": 200, "available": True})
        self.assertEqual(self.act({"act": "pointer", "name": "change"}, state), "rejected")
        state = snap(phase="play_board", prompt={"options": ["a", "b"], "default": 1})
        self.assertEqual(self.act({"act": "choose", "idx": 1}, state), "rejected")
        self.assertEqual(self.b.events, [])

    def test_skip(self):
        # skip on the rule screen = 接受 (right of 更改).
        rule = snap(phase="suggest_rules", focus={"group": "suggest_rules", "target": "accept"})
        self.assertEqual(self.act({"act": "skip"}, rule, {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x0D])
        self.b.events[:] = []
        board = snap(phase="play_board", focus={"group": "bottles", "target": 1})
        self.assertEqual(self.act({"act": "skip"}, board, {}), "rejected")
        self.assertEqual(actions.last_reason, "focus_unknown")
        self.assertEqual(self.downs(), [0x27])
        self.b.events[:] = []
        self.on_key = lambda vk: board.update(focus={"group": "play_board_buttons",
                                                    "target": "confirm_board"})
        self.assertEqual(self.act({"act": "skip"}, board, {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x0D])
        # select_trick: [all cards][跳过出牌], so skip = right x len(hand).
        self.b.events[:] = []
        self.assertEqual(self.act({"act": "skip"}, snap(phase="select_trick"), {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x27, 0x0D])
        # an unusable card still takes focus: 3 cards -> 3 rights.
        self.b.events[:] = []
        s = snap(phase="select_trick",
                 hand=[{"idx": 0, "usable": True}, {"idx": 1, "usable": False},
                       {"idx": 2, "usable": True}])
        self.assertEqual(self.act({"act": "skip"}, s, {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x27, 0x27, 0x0D])
        self.b.events[:] = []
        s = snap(phase="select_trick", hand=[{"idx": 0, "usable": False}])
        self.assertEqual(self.act({"act": "skip"}, s, {}), "done")
        self.assertEqual(self.downs(), [0x27, 0x0D])
        self.b.events[:] = []
        self.assertEqual(self.act({"act": "skip"}, snap(phase="select_glass")), "rejected")
        self.assertEqual(self.b.events, [])

    def test_wait_is_passive_and_handback_is_unknown(self):
        self.assertEqual(self.act({"act": "wait", "ms": 0}, snap(phase="other")), "done")
        self.assertEqual(self.act({"act": "handback"}, None), "unknown_action")
        self.assertEqual(self.b.events, [])


class ConfirmTests(unittest.TestCase):
    def test_glass(self):
        b, a = snap(), snap(phase="play_board")
        self.assertEqual(actions.confirm({"act": "glass", "slot": 1}, b, a), "applied")
        a = snap(input_locked=True, phase="play_board")
        self.assertEqual(actions.confirm({"act": "glass"}, b, a), "unknown")
        self.assertEqual(actions.confirm({"act": "glass"}, b, snap()), "not_applied")
        self.assertEqual(actions.confirm({"act": "glass"}, snap(phase=None), snap()), "not_applied")

    def test_card(self):
        b = snap(phase="select_trick")
        a = snap(phase="select_trick", hand=[{"idx": 0}])
        self.assertEqual(actions.confirm({"act": "card", "idx": 0}, b, a), "applied")
        a = snap(phase="select_trick", card_selected=1)
        self.assertEqual(actions.confirm({"act": "card", "idx": 0}, b, a), "applied")
        a = snap(phase="select_trick", hand=None, card_selected=None)
        self.assertEqual(actions.confirm({"act": "card", "idx": 0}, b, a), "unknown")
        a = snap(phase="select_trick")
        self.assertEqual(actions.confirm({"act": "card", "idx": 0}, b, a), "not_applied")
        self.assertEqual(
            actions.confirm({"act": "card"}, snap(hand=None), snap(hand=None)), "unknown")

    def test_choose(self):
        b = snap(phase="coin_flip")
        a = snap(phase="coin_flip", prompt={"options": ["x"], "default": 0})
        self.assertEqual(actions.confirm({"act": "choose"}, b, a), "applied")
        self.assertEqual(actions.confirm({"act": "choose"}, b, snap(phase="other")),
                         "applied")
        self.assertEqual(actions.confirm({"act": "choose"}, b, snap(phase="coin_flip")),
                         "not_applied")
        self.assertEqual(actions.confirm({"act": "choose"}, snap(phase=None, prompt=None),
                                         snap(phase=None, prompt=None)), "unknown")
        self.assertEqual(actions.confirm({"act": "choose"}, snap(phase=None, prompt=None),
                                         snap(phase=None, prompt=None)), "unknown")

    def test_change_menu(self):
        b = snap(phase="play_board")
        a = snap(phase="play_board", menu=[4, 5])
        self.assertEqual(actions.confirm({"act": "change_menu"}, b, a), "applied")
        a = snap(phase="play_board", me={"coins": 4})
        self.assertEqual(actions.confirm({"act": "change_menu"}, b, a), "applied")
        a = snap(phase="play_board", change={"free_used": True})
        b2 = snap(phase="play_board", change={"free_used": False})
        self.assertEqual(actions.confirm({"act": "change_menu"}, b2, a), "applied")
        self.assertEqual(actions.confirm({"act": "change_menu"}, b, snap()), "not_applied")
        self.assertEqual(
            actions.confirm({"act": "change_menu"}, snap(menu=None, me=None), snap(menu=None, me=None)),
            "unknown")

    def test_change_trick(self):
        b = snap(phase="suggest_rules")
        a = snap(phase="suggest_rules", me={"coins": 3})
        self.assertEqual(actions.confirm({"act": "change_trick"}, b, a), "applied")
        a = snap(phase="suggest_rules", fam={"trick": 9})
        self.assertEqual(actions.confirm({"act": "change_trick"}, b, a), "applied")
        bp = snap(phase="suggest_rules", prompt={"trick": 9})
        ap = snap(phase="suggest_rules", prompt={"trick": 4})
        self.assertEqual(actions.confirm({"act": "change_trick"}, bp, ap), "applied")
        self.assertEqual(actions.confirm({"act": "change_trick"}, b, snap()), "not_applied")
        self.assertEqual(
            actions.confirm({"act": "change_trick"}, snap(me=None, fam=None),
                            snap(me=None, fam=None)), "unknown")

    def test_skip(self):
        b = snap(phase="suggest_rules")
        self.assertEqual(actions.confirm({"act": "skip"}, b, snap(phase="coin_flip")), "applied")
        self.assertEqual(actions.confirm({"act": "skip"}, b, snap(phase="play_board")), "applied")
        self.assertEqual(actions.confirm({"act": "skip"}, b, snap(phase="suggest_rules")), "not_applied")
        self.assertEqual(actions.confirm({"act": "skip"}, b, snap(phase=None)), "unknown")
        self.assertEqual(actions.confirm({"act": "skip"}, snap(phase=None), snap()), "unknown")
        self.assertEqual(actions.confirm({"act": "skip"}, snap(), snap(phase=None)), "unknown")

    def test_unknown_inputs(self):
        self.assertEqual(actions.confirm({"act": "glass"}, None, snap()), "unknown")
        self.assertEqual(actions.confirm({"act": "x"}, snap(), snap()), "unknown")
        self.assertEqual(actions.confirm({"act": "wait"}, snap(), snap()), "applied")


if __name__ == "__main__":
    unittest.main()
