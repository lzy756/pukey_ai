# -*- coding: utf-8 -*-
"""Rule hints and static card metadata."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pukey_ai import policy_rules
from pukey_ai.policy_rules import RulesPolicy, decide


def me(alcohol=0, max_=30, coins=10, level=10):
    return {"alcohol": alcohol, "max": max_, "coins": coins, "level": level}


def fam(alcohol=0, max_=60, trick=1):
    return {"alcohol": alcohol, "max": max_, "trick": trick,
            "trick_gauge": 0, "trick_gauge_max": 3}


def glass(slot, deg, destroyed=False, blessings=None):
    return {"slot": slot, "deg": deg, "deg_source": "check" if deg is not None else None,
            "destroyed": destroyed, "blessings": blessings}


def card(idx, kind, lv=1, usable=True, blocked="none", threshold=None):
    return {"idx": idx, "id": kind, "lv": lv, "face_up": True,
            "threshold": threshold if threshold is not None else policy_rules.CARDS[kind]["thresholds"][0],
            "cost": 0, "blocked": blocked, "usable": usable}


def state(phase, **over):
    s = {"phase": phase, "in_game": True, "input_locked": False,
         "menu_locked": False, "me": me(), "fam": fam(), "turn": 1,
         "round": 1, "menu": [1, 1, 9],
         "glasses": [glass(0, None), glass(1, None), glass(2, None)],
         "allowed": None, "hand": [], "card_selected": None,
         "focus_glass": None, "focus_card": None,
         "change": {"cost": 0, "free_used": False, "available": True},
         "trick_change": {"cost": 1, "available": True}, "prompt": None,
         "effects": []}
    s.update(over)
    return s


class StaticTableTest(unittest.TestCase):
    def test_thresholds_from_doc(self):
        self.assertEqual(policy_rules.CARDS["check"]["thresholds"], (1, 13, 25, 37))
        self.assertEqual(policy_rules.CARDS["two_hand"]["thresholds"], (2, 14, 26, 38))
        self.assertEqual(policy_rules.CARDS["blessing"]["thresholds"], (10, 22, 34, 46))
        self.assertEqual(policy_rules.CARDS["bell"]["thresholds"], (10, 22, 34, 46))
        self.assertEqual(policy_rules.CARDS["blessing"]["multipliers"], (2, 3, 4, 5))

    def test_level_index(self):
        self.assertEqual(policy_rules.level_index(1), 0)
        self.assertEqual(policy_rules.level_index(3), 2)
        self.assertEqual(policy_rules.level_index(4), 3)
        self.assertEqual(policy_rules.level_index("MAX"), 3)
        self.assertEqual(policy_rules.level_index(None), 0)


class PlayBoardTest(unittest.TestCase):
    def setUp(self):
        self.p = RulesPolicy()

    def test_free_change_low_range(self):
        self.assertEqual(self.p.decide(state("play_board", menu=[1, 1, 5])),
                         {"act": "change_menu"})

    def test_free_keep_high_range(self):
        self.assertEqual(self.p.decide(state("play_board", menu=[1, 1, 9])),
                         {"act": "skip"})

    def test_cost_one_threshold(self):
        s = state("play_board", menu=[1, 4, 5], change={"cost": 1, "free_used": True, "available": True})
        self.assertEqual(self.p.decide(s), {"act": "skip"})
        s = state("play_board", menu=[3, 4, 5], change={"cost": 1, "free_used": True, "available": True})
        self.assertEqual(self.p.decide(s), {"act": "skip"})
        self.assertEqual(RulesPolicy(allow_spend=True).decide(s),
                         {"act": "change_menu", "allow_spend": True, "max_cost": 1})

    def test_cost_three_never_change(self):
        s = state("play_board", menu=[1, 1, 1],
                  change={"cost": 3, "free_used": True, "available": True})
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_near_limit_min_safe(self):
        s = state("play_board", me=me(alcohol=25, max_=30), menu=[1, 8, 9])
        self.assertEqual(self.p.decide(s), {"act": "skip"})
        s = state("play_board", me=me(alcohol=25, max_=30), menu=[8, 8, 9])
        self.assertEqual(self.p.decide(s), {"act": "change_menu"})

    def test_missing_menu_or_me_is_conservative(self):
        self.assertEqual(self.p.decide(state("play_board", menu=None)), {"act": "skip"})
        self.assertEqual(self.p.decide(state("play_board", me=None)), {"act": "skip"})

    def test_change_unavailable_or_unaffordable(self):
        s = state("play_board", menu=[1, 1, 1],
                  change={"cost": 1, "free_used": True, "available": False})
        self.assertEqual(self.p.decide(s), {"act": "skip"})
        s = state("play_board", menu=[1, 1, 1], me=me(coins=0),
                  change={"cost": 2, "free_used": True, "available": True})
        self.assertEqual(self.p.decide(s), {"act": "skip"})


class SelectTrickTest(unittest.TestCase):
    def setUp(self):
        self.p = RulesPolicy()

    def test_brain_fog_no_usable_card_skips(self):
        s = state("select_trick", fam=fam(trick=9), hand=[card(0, "bell", usable=False)])
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_check_when_info_incomplete(self):
        s = state("select_trick", hand=[card(0, "bell"), card(1, "check")])
        self.assertEqual(self.p.decide(s), {"act": "card", "idx": 1})

    def test_bell_with_safe_glass(self):
        s = state("select_trick", hand=[card(0, "bell"), card(1, "check")],
                  glasses=[glass(0, 1), glass(1, 9), glass(2, 1)])
        self.assertEqual(self.p.decide(s), {"act": "card", "idx": 0})

    def test_bell_without_safe_glass_not_played(self):
        s = state("select_trick", me=me(alcohol=29), hand=[card(0, "bell")],
                  glasses=[glass(0, 5), glass(1, 9), glass(2, 5)])
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_unusable_cards_are_ignored(self):
        s = state("select_trick", hand=[card(0, "bell", usable=False)],
                  glasses=[glass(0, 1), glass(1, 9), glass(2, 1)])
        self.assertEqual(self.p.decide(s), {"act": "skip"})
        s = state("select_trick", hand=[card(0, "check", usable=None, blocked="threshold")])
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_blessing_execute(self):
        s = state("select_trick", fam=fam(alcohol=55), hand=[card(0, "blessing")],
                  glasses=[glass(0, 1), glass(1, 9), glass(2, 1)])
        # 9 x 2 = 18 >= 5 remaining, and a safe 1 remains for us
        self.assertEqual(self.p.decide(s), {"act": "card", "idx": 0})

    def test_no_blessing_when_not_lethal(self):
        s = state("select_trick", hand=[card(0, "blessing")],
                  glasses=[glass(0, 1), glass(1, 9), glass(2, 1)])
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_blessing_not_played_when_no_other_safe_glass(self):
        s = state("select_trick", fam=fam(alcohol=55), me=me(alcohol=29, max_=30),
                  hand=[card(0, "blessing")],
                  glasses=[glass(0, 5), glass(1, 9), glass(2, 5)])
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_two_hand_condition(self):
        hand = [card(0, "two_hand")]
        s = state("select_trick", hand=hand,
                  glasses=[glass(0, 1), glass(1, 9), glass(2, 1)])
        self.assertEqual(self.p.decide(s), {"act": "card", "idx": 0})
        # hi > 3*mid fails on {9,5,1}
        s = state("select_trick", hand=hand,
                  glasses=[glass(0, 1), glass(1, 9), glass(2, 5)])
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_two_hand_target_requires_manual_selection(self):
        s = state("select_glass", card_selected=2,
                  glasses=[glass(0, 1), glass(1, 9), glass(2, 1)])
        self.assertIsNone(self.p.decide(s))

    def test_two_hand_needs_full_info_and_margin(self):
        hand = [card(0, "two_hand")]
        s = state("select_trick", hand=hand,
                  glasses=[glass(0, 1), glass(1, None), glass(2, 1)])
        self.assertEqual(self.p.decide(s), {"act": "skip"})
        # S - hi = 2 must be < R: R = 2 is not enough
        s = state("select_trick", me=me(alcohol=28), hand=hand,
                  glasses=[glass(0, 1), glass(1, 9), glass(2, 1)])
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_missing_fields(self):
        self.assertIsNone(self.p.decide(state("select_trick", hand=None)))
        self.assertEqual(self.p.decide(state("select_trick", me=None, hand=[])),
                         {"act": "skip"})
        self.assertEqual(self.p.decide(state("select_trick", fam=None,
                                             hand=[card(0, "blessing")],
                                             glasses=[glass(0, 1), glass(1, 9), glass(2, 1)])),
                         {"act": "skip"})

    def test_empty_hand_skips(self):
        self.assertEqual(self.p.decide(state("select_trick")), {"act": "skip"})


class SelectGlassTest(unittest.TestCase):
    def setUp(self):
        self.p = RulesPolicy()

    def test_smallest_safe_known(self):
        s = state("select_glass", glasses=[glass(0, 5), glass(1, 1), glass(2, 9)])
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 1})

    def test_water_preferred(self):
        s = state("select_glass", glasses=[glass(0, 1), glass(1, -3), glass(2, 9)])
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 1})

    def test_trick_17_strongest_safe(self):
        s = state("select_glass", fam=fam(trick=17),
                  glasses=[glass(0, 5), glass(1, 1), glass(2, 9)], me=me(alcohol=24))
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 0})

    def test_trick_17_no_safe_falls_back(self):
        s = state("select_glass", fam=fam(trick=17), me=me(alcohol=29),
                  glasses=[glass(0, 5), glass(1, 9), glass(2, 5)], menu=[5, 5, 9])
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 0})

    def test_unknown_min_expected(self):
        s = state("select_glass", me=me(alcohol=25),
                  glasses=[glass(0, 9), glass(1, None), glass(2, None)])
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 1})
        s = state("select_glass", glasses=[glass(0, None), glass(1, 5), glass(2, 1)])
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 2})

    def test_all_unknown_equal_expectation(self):
        s = state("select_glass")
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 0})

    def test_no_safe_glass_min_expected(self):
        s = state("select_glass", me=me(alcohol=29),
                  glasses=[glass(0, 5), glass(1, 9), glass(2, 9)])
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 0})

    def test_destroyed_glasses_ignored(self):
        s = state("select_glass", me=me(alcohol=29),
                  glasses=[glass(0, 1, destroyed=True), glass(1, 9), glass(2, 9)])
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 1})

    def test_blessed_glass_unsafe(self):
        s = state("select_glass", me=me(alcohol=28),
                  glasses=[glass(0, 1, blessings=[2, 5]), glass(1, 5), glass(2, 9)])
        self.assertEqual(self.p.decide(s), {"act": "glass", "slot": 1})

    def test_missing_fields(self):
        self.assertIsNone(self.p.decide(state("select_glass", glasses=None)))
        self.assertIsNone(self.p.decide(state("select_glass", glasses=[])))
        # me unknown: no glass can be proven safe -> smallest expected
        s = state("select_glass", me=None, menu=[1, 1, 9],
                  glasses=[glass(0, None), glass(1, 5), glass(2, None)])
        self.assertIn(self.p.decide(s), ({"act": "glass", "slot": 0},
                                         {"act": "glass", "slot": 2}))
        # nothing can be said about any glass
        self.assertEqual(self.p.decide(state("select_glass", me=None, menu=None,
                                             glasses=[glass(0, None)])),
                         {"act": "glass", "slot": 0})


class SuggestRulesTest(unittest.TestCase):
    def setUp(self):
        self.p = RulesPolicy()
        self.prompt = {"options": [{"text": "accept"}, {"text": "change"}], "default": 0}

    ACCEPT = {"act": "pointer", "name": "accept"}

    def test_bad_trick_changed(self):
        for trick in (7, 9, 12, 16, 18, 19):
            s = state("suggest_rules", fam=fam(trick=trick), me=me(coins=500),
                      trick_change={"cost": 100, "available": True}, prompt={**self.prompt, "trick": trick})
            self.assertEqual(self.p.decide(s), self.ACCEPT)
            self.assertEqual(RulesPolicy(allow_spend=True).decide(s),
                             {"act": "pointer", "name": "change", "allow_spend": True, "max_cost": 100})

    def test_good_trick_accepted(self):
        s = state("suggest_rules", fam=fam(trick=4), prompt=self.prompt)
        self.assertEqual(self.p.decide(s), self.ACCEPT)

    def test_not_enough_coins_accepted(self):
        s = state("suggest_rules", fam=fam(trick=9), me=me(coins=0),
                  trick_change={"cost": 100, "available": True}, prompt=self.prompt)
        self.assertEqual(self.p.decide(s), self.ACCEPT)

    def test_change_unavailable_accepted(self):
        s = state("suggest_rules", fam=fam(trick=9), me=me(coins=500),
                  trick_change={"cost": 1, "available": False}, prompt=self.prompt)
        self.assertEqual(self.p.decide(s), self.ACCEPT)

    def test_missing_cost_or_trick_is_conservative(self):
        s = state("suggest_rules", fam=fam(trick=9), me=me(coins=500),
                  trick_change={"cost": None, "available": True}, prompt=self.prompt)
        self.assertEqual(self.p.decide(s), self.ACCEPT)
        s = state("suggest_rules", fam=None, prompt=self.prompt)
        self.assertEqual(self.p.decide(s), self.ACCEPT)

    def test_no_prompt_skips(self):
        s = state("suggest_rules", fam=fam(trick=4), prompt=None)
        self.assertEqual(self.p.decide(s), {"act": "skip"})

    def test_default_highlight_ignored(self):
        # the buttons are clicked by name, so the game's default focus
        # (which sits on a disabled 更改) carries no decision
        prompt = {"options": [{"text": "accept"}, {"text": "change"}], "default": 1}
        s = state("suggest_rules", fam=fam(trick=4), prompt=prompt)
        self.assertEqual(self.p.decide(s), self.ACCEPT)


class CoinFlipPromptTest(unittest.TestCase):
    def setUp(self):
        self.p = RulesPolicy()
        self.prompt = {"options": [{"text": "heads"}, {"text": "tails"}], "default": 1}

    def test_coin_flip_default(self):
        self.assertEqual(self.p.decide(state("coin_flip", prompt=self.prompt)),
                         {"act": "choose", "idx": 1})

    def test_prompt_phase_default(self):
        self.assertEqual(self.p.decide(state("prompt", prompt=self.prompt)),
                         {"act": "choose", "idx": 1})

    def test_invalid_default_falls_back_to_first(self):
        prompt = {"options": [{"text": "a"}, {"text": "b"}], "default": None}
        self.assertEqual(self.p.decide(state("coin_flip", prompt=prompt)),
                         {"act": "choose", "idx": 0})

    def test_no_prompt_returns_none(self):
        self.assertIsNone(self.p.decide(state("coin_flip", prompt=None)))
        self.assertIsNone(self.p.decide(state("coin_flip")))

    def test_unknown_phase_waits(self):
        self.assertIsNone(self.p.decide(state("other")))
        self.assertIsNone(self.p.decide(state(None)))
        self.assertIsNone(self.p.decide(None))


class ModuleDecideTest(unittest.TestCase):
    def test_module_level_decide(self):
        self.assertEqual(decide(state("select_trick")), {"act": "skip"})


class SemanticPolicyTest(unittest.TestCase):
    def test_board_bonus_and_remaining_free_changes(self):
        policy = RulesPolicy(allow_spend=True)
        board = state("play_board", menu=[1, 5, 6], board_bonus=None,
                      change={"available": True, "cost": 0, "free_remaining": 2})
        self.assertEqual(policy.decide(board), {"act": "reroll_board"})
        board["board_bonus"] = {"coin_bonus": 31}
        self.assertEqual(policy.decide(board), {"act": "confirm_board"})
        board["me"]["alcohol"] = board["me"]["max"] - 2
        board["menu"] = [3, 4, 6]
        self.assertEqual(policy.decide(board), {"act": "reroll_board"})

    def test_suggest_rules_uses_offer_and_session_permission(self):
        policy = RulesPolicy(allow_spend=True)
        offer = state("suggest_rules", modal=None, me=me(coins=434),
                      trick_change={"available": True, "cost": 200},
                      prompt={"trick": 9, "options": ["accept", "change"], "default": 1})
        self.assertEqual(policy.decide(offer, allow_spend=False), {"act": "accept_trick"})
        self.assertEqual(policy.decide(offer),
                         {"act": "change_trick", "allow_spend": True, "max_cost": 200})
        offer["trick_change"]["cost"] = None
        self.assertEqual(policy.decide(offer), {"act": "accept_trick"})


if __name__ == "__main__":
    unittest.main()
