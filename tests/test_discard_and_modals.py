# -*- coding: utf-8 -*-
"""End-to-end public snapshot replay of a match with discard and modal transitions."""
import unittest
from unittest.mock import patch

from pukey_ai import tool
from pukey_ai.tests.test_dll_session import Clock, FakeBridge


def card(idx, identity, *, face_up=True, usable=True):
    return {"idx": idx, "id": identity, "face_up": face_up, "usable": usable, "cost": 0, "lv": 1}


def discard_state(selected=()):
    return {"required": 1, "selected": list(selected), "eligible": [2, 4, 7],
            "can_confirm": len(selected) == 1}


def glasses():
    return [{"slot": index, "deg": 42, "destroyed": False} for index in range(3)]


def tutorial():
    return {"id": "coins-tutorial", "kind": "tutorial", "blocking": True, "dismissable": True,
            "options": [{"id": "close", "enabled": True, "cost": 0}]}


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeBridge(turn=0, round=18, menu=[1, 5, 5],
                                 hud_counters={"level": 4, "round": 2, "turn": 1})
        self.clock = Clock()
        self.session = tool.GameSession(client=self.bridge, clock=self.clock, sleep_fn=self.clock.sleep)
        self.addCleanup(self.session.close)

    def test_board_modal_card_drink_shuffle_discard_and_post_game(self):
        bridge = self.bridge
        bridge.update(
            board_bonus={"base_points": 11, "same_type_multiplier": 1.5, "coin_bonus": 31},
            board_bottles=[{"slot": 0, "degree": 1}, {"slot": 1, "degree": 5},
                           {"slot": 2, "degree": 5, "is_special": True}],
            focus={"group": "bottles", "target": 0},
            change={"available": True, "cost": 0, "free_remaining": 1},
            modal=tutorial(),
        )
        hand = [card(0, 1), card(1, 9)]
        bridge.update(hand=hand, fam={"trick": 9})
        observations_during_board = []

        def apply(name, args, params):
            if name == "dismiss_modal":
                self.assertEqual(args, {"modal_id": "coins-tutorial", "option": "close"})
                bridge.update(modal=None, focus={"group": "play_board_buttons", "target": 0})
            elif name == "confirm_board":
                # Coins settle while the game still reports play_board.
                bridge.state["me"]["coins"] += 31
                start = self.clock.now

                def leave_board():
                    observations_during_board.append(bridge.state["phase"])
                    if self.clock.now - start >= 0.29:
                        bridge.update(phase="select_trick", glasses=glasses(),
                                      focus={"group": "hand", "target": 0})
                        self.clock.on_sleep = None

                self.clock.on_sleep = leave_board
            elif name == "play_card":
                self.assertEqual(args, {"idx": 0})
                bridge.update(phase="select_glass", allowed=[2], card_selected=1,
                              effects=["skill_target"], hand=hand[1:])
            elif name == "select_glass" and "skill_target" in bridge.state["effects"]:
                bridge.update(allowed=[0, 1, 2], effects=[], card_selected=None)
                return {"detail": {"submitted_slot": args["slot"]}}
            elif name == "select_glass":
                self.assertEqual(args, {"slot": 0})
                bridge.update(phase="cheer", input_locked=True, drink_events=[
                    {"event_id": 1, "deal_id": "d1", "slot": 0, "degree": 5, "actor": "player",
                     "action_id": params["action_id"]},
                    {"event_id": 2, "deal_id": "d1", "slot": 1, "degree": 1, "actor": "bartender"},
                ])
                bridge.context["last_event_id"] = 2
                bridge.state["me"]["alcohol"] += 9

                def settle():
                    bridge.update(input_locked=False, drink_events=[])
                    self.clock.on_sleep = None

                self.clock.on_sleep = settle
                return {"confirm": "unknown"}
            elif name == "discard":
                self.assertEqual(args, {"idx": 7})
                bridge.update(discard=discard_state([7]))
            elif name == "confirm_discard":
                bridge.update(phase="play_board", discard=None, hand=bridge.state["hand"][:-1])
            return None

        bridge.on_execute = apply
        with patch("pukey_ai.input.Keyboard.tap", side_effect=AssertionError("keyboard")), patch(
                "pukey_ai.input.foreground_is_game", side_effect=AssertionError("focus")):
            obs = self.session.observe()
            self.assertEqual(obs["state"]["hud_counters"], {"level": 4, "round": 2, "turn": 1})
            self.assertEqual(obs["state"]["focus"]["group"], "bottles")
            self.assertEqual([b["degree"] for b in obs["state"]["board_bottles"]], [1, 5, 5])
            self.assertEqual(obs["state"]["hand"][1]["name"], "呕吐之吻")
            self.assertEqual(obs["state"]["fam"]["trick_name"], "脑雾")
            self.assertEqual(obs["meta"]["legal_actions"], ["dismiss_modal"])
            self.assertEqual(self.session.act({"act": "skip"})["reason"], "modal_blocking")
            self.assertEqual(bridge.calls, [])
            out, _ = self.session.handle_command("dismiss_modal")
            self.assertEqual(out["confirm"], "applied")
            self.assertEqual(self.session.observe()["state"]["focus"],
                             {"group": "play_board_buttons", "target": 0})

            out = self.session.act({"act": "skip"}, wait_ms=0)
            self.assertEqual(out["confirm"], "applied")
            self.assertGreaterEqual(len(observations_during_board), 2)
            self.assertEqual(out["after"]["phase"], "select_trick")
            self.assertIsNone(out["after"]["board_bottles"])
            self.assertEqual(out["after"]["me"]["coins"], 465)

            out = self.session.auto_step(wait_ms=0)
            self.assertEqual(out["action"], {"act": "card", "idx": 0})
            self.assertEqual(out["confirm"], "applied")
            self.assertEqual(self.session.act({"act": "glass", "slot": 0})["reason"], "target_not_selectable")
            out = self.session.auto_step(wait_ms=0)
            self.assertEqual(out["action"], {"act": "select_glass", "slot": 2})
            self.assertEqual(out["confirm"], "applied")
            out = self.session.act({"act": "glass", "slot": 0}, wait_ms=0)
            self.assertEqual(out["confirm"], "applied")
            self.assertEqual(out["after"]["me"]["alcohol"] - out["before"]["me"]["alcohol"], 9)
            self.assertEqual([g["deg"] for g in out["after"]["glasses"]], [5, 1, 5])
            self.assertEqual(out["after"]["glasses"][2]["deg_source"], "deduced")

            bridge.context["deal_id"] = "d2"
            bridge.update(phase="shuffle", turn=0, drink_events=[
                {"event_id": 3, "deal_id": "d1", "slot": 2, "degree": 9, "actor": "me"},
            ])
            self.assertEqual([g["deg"] for g in self.session.observe()["state"]["glasses"]], [None] * 3)
            self.assertTrue(self.session.wait_phase("shuffle", timeout=0)["reached"])

            bridge.update(phase="discard", glasses=[], allowed=[], discard=discard_state(),
                          hand_limit={"base": 5, "bonus": 2, "total": 7, "initial": 1},
                          hand=[card(i, 1 if i % 2 else 9) for i in range(7)] +
                               [card(7, 9, face_up=False, usable=False)])
            obs = self.session.observe()
            self.assertEqual(obs["context"]["match_id"], "m1")
            self.assertTrue(obs["state"]["in_game"])
            self.assertIsNone(obs["state"]["hand"][7]["id"])
            self.assertEqual(obs["state"]["hand_limit"]["total"], 7)
            self.assertEqual(obs["meta"]["suggested_action"], {"act": "discard", "idx": 7})
            self.assertEqual(obs["meta"]["legal_actions"], ["discard"])
            self.assertEqual(self.session.act({"act": "discard", "idx": 8})["reason"], "target_not_selectable")
            self.assertEqual(self.session.act({"act": "discard", "idxs": [2, 4]})["reason"],
                             "target_not_selectable")
            out, _ = self.session.handle_command("discard 7")
            self.assertEqual(out["confirm"], "applied")
            self.assertEqual(self.session.observe()["meta"]["legal_actions"], ["confirm_discard"])
            out, _ = self.session.handle_command("confirm_discard")
            self.assertEqual(out["confirm"], "applied")
            self.assertEqual(len(out["after"]["hand"]), 7)

            bridge.update(phase="post_game", in_game=False, discard=discard_state(), hand=obs["state"]["hand"])
            self.assertEqual(self.session.observe()["meta"]["legal_actions"], [])
            self.assertEqual(self.session.act({"act": "discard", "idx": 7})["reason"], "wrong_phase")

        names = [name for name, _, _ in bridge.calls]
        self.assertEqual(names, ["dismiss_modal", "confirm_board", "play_card", "select_glass",
                                 "select_glass", "discard", "confirm_discard"])
        self.assertEqual(len({params["action_id"] for _, _, params in bridge.calls}), len(names))
        self.assertTrue(all(not params["allow_spend"] for _, _, params in bridge.calls))

    def test_accept_rejects_coin_loss_and_replaced_offer_as_confirmation(self):
        self.bridge.update(phase="suggest_rules", prompt={"trick": 11, "default": 1, "options": ["accept", "change"]},
                           trick_change={"cost": 200, "available": True})
        self.assertEqual(self.session.observe()["meta"]["suggested_action"], {"act": "accept_trick"})

        def apply(*_):
            self.bridge.state["me"]["coins"] -= 200
            self.bridge.update(prompt={"trick": 9, "default": 1, "options": ["accept", "change"]})

        self.bridge.on_execute = apply
        out, _ = self.session.handle_command("accept_trick")
        self.assertEqual((out["status"], out["confirm"], out["reason"]), ("done", "not_applied", "no_ui_change"))
        self.assertEqual([name for name, _, _ in self.bridge.calls], ["accept_trick"])

    def test_unknown_modal_policy_waits_without_actions(self):
        self.bridge.update(modal={"id": "purchase", "kind": "unknown", "blocking": True},
                           phase="play_board")
        self.assertIsNone(self.session.observe()["meta"]["suggested_action"])
        self.assertEqual(self.session.auto_step()["status"], "no_action")
        self.assertEqual(self.bridge.calls, [])

    def test_discard_phase_lists_semantic_actions_and_allows_empty_selection(self):
        legal = tool.legal_actions_for({"phase": "discard"})
        self.assertIn("discard", legal)
        self.assertIn("confirm_discard", legal)
        self.bridge.update(phase="discard", hand=[card(0, 1), card(1, 2)],
                           discard={"required": 1, "selected": [], "eligible": [0, 1]})
        obs = self.session.observe()
        # ISSUE-06: the fixture carries an explicit candidate list; it is never invented.
        self.assertEqual(obs["state"]["discard"]["eligible"], [0, 1])
        self.assertEqual(obs["state"]["discard"]["remaining"], 1)
        self.assertEqual(obs["meta"]["legal_actions"], ["discard"])
        out = self.session.act({"act": "discard", "idx": 1}, wait_ms=0)
        self.assertEqual(out["status"], "done")
        self.assertEqual(self.bridge.calls[-1][:2], ("discard", {"idx": 1}))
        # ISSUE-06: an unknown candidate list stays None and suppresses discard actions.
        self.bridge.update(discard={"required": 1, "selected": []})
        obs = self.session.observe()
        self.assertIsNone(obs["state"]["discard"]["eligible"])
        self.assertIsNone(obs["meta"]["suggested_action"])
        self.assertEqual(obs["meta"]["legal_actions"], [])


if __name__ == "__main__":
    unittest.main()
