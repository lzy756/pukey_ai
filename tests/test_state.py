# -*- coding: utf-8 -*-
"""Offline tests for state.py (fake memory, no game process)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from pukey_ai import state as ST
from pukey_ai.state import (SnapshotBuilder, Ledger, SNAPSHOT_KEYS, ME_KEYS,
                   FAM_KEYS, GLASS_KEYS, MemError)


class FakeMem(object):
    """Map of address -> value.  Reading an unknown address raises MemError."""

    def __init__(self, values=None):
        self.values = values or {}
        self.reads = []

    def _get(self, addr):
        self.reads.append(addr)
        if addr not in self.values:
            raise MemError("unreadable")
        return self.values[addr]

    u8 = u16 = i32 = i64 = f32 = _get

    def ptr(self, addr):
        value = self._get(addr)
        if value is None:
            raise MemError("null pointer")
        return value

    def read(self, addr, size):
        return bytes(self._get(addr + i) & 0xFF for i in range(size))


BOARD, GLASSES, DRINKS = 0x1003000, 0x1004000, 0x1005000
GLASS = [0x1006000, 0x1006100, 0x1006200]
DEGREES = {0x1005000: 5, 0x1005008: 12, 0x1005010: 30}


def menu_world(values):
    """Board -> Glasses[3] -> glass.DrinkData -> drink.Alcohol."""
    values[BOARD + 0x100] = GLASSES          # Glasses array pointer
    values[BOARD + 0x108] = 3                # count
    for i, glass in enumerate(GLASS):
        values[GLASSES + 8 * i] = glass
        values[glass + 0x80] = DRINKS + 8 * i   # DrinkData
        values[DRINKS + 8 * i] = DEGREES[DRINKS + 8 * i]   # Alcohol
    return values


GLASSES_SRC = {"class": "Board", "prop": "Glasses", "glass_class": "Glass",
               "drink_prop": "DrinkData", "drink_class": "Drink",
               "degree_prop": "Alcohol"}


def offsets(extra=None):
    off = {
        "classes": {
            "C": {"addr": 0x1000, "props": {
                "bIsGamePhase": {"offset": 0x10, "size": 1},
                "lock": {"offset": 0x14, "size": 4},
                "coins": {"offset": 0x18, "size": 4},
                "bDestroyed": {"offset": 0x20, "size": 1},
            }},
            "Board": {"addr": 0x900, "props": {"Glasses": {"offset": 0x100, "size": 16}}},
            "BCS_Glass": {"addr": 0xA00, "props": {"DrinkData": {"offset": 0x80, "size": 8},
                                                  "bIsOpenedToPlayer": {"offset": 0x88, "size": 1}}},
            "Drink": {"addr": 0xB00, "props": {"Alcohol": {"offset": 0, "size": 4}}},
        },
        "instances": {"C": [0x2000], "Board": [BOARD]},
        "fields": {"me.coins": [("C", "coins")]},
        "glasses": GLASSES_SRC,
    }
    if extra:
        off.update(extra)
    return off


class LedgerTests(unittest.TestCase):
    def test_unknown_slot(self):
        self.assertIsNone(Ledger().get(0))

    def test_check_and_drink_sources(self):
        lg = Ledger()
        lg.on_check(1, 12)
        lg.on_drink(0, 5)
        self.assertEqual(lg.get(1), {"deg": 12, "source": "check"})
        self.assertEqual(lg.get(0), {"deg": 5, "source": "drink"})
        self.assertIsNone(lg.get(2))

    def test_shuffle_clears(self):
        lg = Ledger()
        lg.on_check(1, 12)
        lg.set_menu([5, 12, 30])
        self.assertIsNone(lg.get(2))
        lg.on_drink(0, 5)
        self.assertEqual(lg.get(2), {"deg": 30, "source": "deduced"})
        lg.on_shuffle([9, 9, 15])
        self.assertEqual([lg.get(i) for i in range(3)], [None, None, None])
        self.assertEqual(lg.get(1), None)
        # menu kept from the shuffle, nothing known -> nothing deduced
        lg.on_check(0, 9)
        self.assertIsNone(lg.get(1))

    def test_deduced_only_when_unique(self):
        lg = Ledger()
        lg.set_menu([5, 5, 30])
        lg.on_check(0, 5)
        # two 5s in the menu, two unknown slots -> not unique
        self.assertIsNone(lg.get(1))
        self.assertIsNone(lg.get(2))
        lg.on_check(2, 30)
        self.assertEqual(lg.get(1), {"deg": 5, "source": "deduced"})

    def test_uniform_menu_reveals_every_glass(self):
        # [-3, -3, -3] (all water): a permutation of the menu is all -3, so
        # every glass is known without any check or drink.
        lg = Ledger()
        lg.set_menu([-3, -3, -3])
        for slot in range(3):
            self.assertEqual(lg.get(slot), {"deg": -3, "source": "deduced"})

    def test_inconsistent_menu_deduces_nothing(self):
        lg = Ledger()
        lg.on_check(0, 12)
        lg.set_menu([5, 5, 5])  # 12 is not on this shelf: stay silent
        self.assertIsNone(lg.get(1))
        self.assertIsNone(lg.get(2))

    def test_observation_overrides_deduction(self):
        lg = Ledger()
        lg.set_menu([5, 12, 30])
        lg.on_check(0, 5)
        lg.on_drink(1, 12)
        self.assertEqual(lg.get(2)["source"], "deduced")
        lg.on_drink(2, 30)
        self.assertEqual(lg.get(2)["source"], "drink")

    def test_reset(self):
        lg = Ledger()
        lg.on_check(0, 5)
        lg.set_menu([5, 12, 30])
        lg.reset()
        self.assertEqual(lg.known(), {})
        self.assertIsNone(lg.menu)

    def test_inconsistent_knowledge_deduces_nothing(self):
        lg = Ledger()
        lg.set_menu([5, 12, 30])
        lg.on_check(0, 7)
        lg.on_drink(1, 12)
        self.assertIsNone(lg.get(2))


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.lg = Ledger()

    def _values(self, *, opened=False):
        values = {0x2010: 1, 0x2014: 0, 0x2018: 3, 0x201C: 3, 0x2020: 0}
        values.update({glass + 0x88: int(opened) for glass in GLASS})
        return menu_world(values)

    def test_missing_offsets_yield_none(self):
        snap = SnapshotBuilder(FakeMem(), None).snapshot(self.lg)
        self.assertEqual(set(snap), set(SNAPSHOT_KEYS))
        self.assertIsNone(snap["in_game"])
        self.assertIsNone(snap["phase"])
        self.assertIsNone(snap["menu"])
        self.assertEqual(snap["me"], dict.fromkeys(ME_KEYS))
        self.assertEqual(snap["fam"], dict.fromkeys(FAM_KEYS))
        self.assertEqual(len(snap["glasses"]), 3)
        for g in snap["glasses"]:
            self.assertEqual(set(g), set(GLASS_KEYS))
            self.assertEqual((g["deg"], g["deg_source"]), (None, None))
        self.assertEqual(snap["glasses"][0]["destroyed"], None)

    def test_empty_offsets(self):
        snap = SnapshotBuilder(FakeMem(), {}).snapshot(self.lg)
        self.assertIsNone(snap["in_game"])

    def test_fixed_key_set_and_no_leaks(self):
        off = offsets()
        off["fields"] = {"in_game": [("C", "bIsGamePhase")],
                         "input_locked": [("C", "lock")],
                         "menu_locked": [("C", "lock")],
                         "me.coins": [("C", "coins")]}
        mem = FakeMem(self._values())
        snap = SnapshotBuilder(mem, off).snapshot(self.lg)
        self.assertEqual(set(snap), set(SNAPSHOT_KEYS))
        self.assertEqual(set(snap["me"]), set(ME_KEYS))
        self.assertEqual(set(snap["fam"]), set(FAM_KEYS))
        self.assertEqual(set(snap["change"]), {"cost", "free_used", "available"})
        self.assertEqual(set(snap["trick_change"]), {"cost", "available"})
        text = repr(snap)
        for banned in ("CandidateGlasses", "DrinkDeck", "bFront", "SealChance",
                       "mem", "base", "addr", "offset"):
            self.assertNotIn(banned, text)
        self.assertTrue(snap["in_game"])
        self.assertFalse(snap["input_locked"])
        self.assertFalse(snap["menu_locked"])
        self.assertEqual(snap["me"]["coins"], 3)
        self.assertIsNone(snap["me"]["alcohol"])

    def test_menu_sorted_and_deduction_feeds_glasses(self):
        self.lg.on_check(0, 30)
        snap = SnapshotBuilder(FakeMem(self._values(opened=True)), offsets()).snapshot(self.lg)
        self.assertEqual(snap["menu"], [5, 12, 30])
        self.assertEqual([g["deg"] for g in snap["glasses"]], [30, None, None])
        self.lg.on_drink(2, 12)
        snap = SnapshotBuilder(FakeMem(self._values(opened=True)), offsets()).snapshot(self.lg)
        self.assertEqual(snap["glasses"][1], {"slot": 1, "deg": 5, "deg_source": "deduced",
                                              "destroyed": None, "blessings": None})
        self.assertEqual(snap["glasses"][0]["deg_source"], "check")

    def test_glass_deg_only_from_ledger(self):
        """The menu is readable, but an empty ledger means every deg is null."""
        snap = SnapshotBuilder(FakeMem(self._values(opened=True)), offsets()).snapshot(self.lg)
        self.assertEqual(snap["menu"], [5, 12, 30])
        self.assertEqual([g["deg"] for g in snap["glasses"]], [None, None, None])

    def test_menu_partial_read_is_null(self):
        values = self._values(opened=True)
        del values[0x1005008]
        snap = SnapshotBuilder(FakeMem(values), offsets()).snapshot(self.lg)
        self.assertIsNone(snap["menu"])

    def test_menu_fallback_never_reads_hidden_glass_data(self):
        values = self._values(opened=True)
        values[GLASS[1] + 0x88] = 0
        mem = FakeMem(values)
        snap = SnapshotBuilder(mem, offsets()).snapshot(self.lg)
        self.assertIsNone(snap["menu"])
        self.assertTrue(set(mem.reads).isdisjoint([*DEGREES, *(g + 0x80 for g in GLASS)]))

    def test_menu_empty_board_is_empty_and_not_in_game(self):
        # No glasses on the board: an empty menu and no round in progress.
        values = self._values()
        values[BOARD + 0x108] = 0
        snap = SnapshotBuilder(FakeMem(values), offsets()).snapshot(self.lg)
        self.assertEqual(snap["menu"], [])
        self.assertFalse(snap["in_game"])

    DIRECTOR, ASC, TAGS = 0x1007000, 0x1008000, 0x1009000
    TAG_IDS = {"Bacchus.MainGame.State.SelectTrickCard": 0x110,
               "Bacchus.MainGame.State.PlayerSelectGlass": 0x111,
               "Bacchus.MainGame.Camera.Mode.Near": 0x112,
               "Bacchus.SkillEffect.Wait": 0x113,
               "Bacchus.MainGame.State.PlayDrinkToBoard": 0x115}

    def _phase_world(self, tags, extra_classes=None, values=None):
        """(FakeMem, offsets) with a director whose ability system holds `tags`."""
        values = dict(self._values() if values is None else values)
        values[self.DIRECTOR + 0x330] = self.ASC
        values[self.ASC + 0xF18] = self.TAGS
        values[self.ASC + 0xF18 + ST.TAG_COUNT] = len(tags)
        for i, tag in enumerate(tags):
            values[self.TAGS + ST.TAG_STRIDE * i] = self.TAG_IDS[tag]
        classes = dict(offsets()["classes"], **{
            "MainGameDirector": {"addr": 0xC00, "props": {"AbilitySystem": {"offset": 0x330, "size": 8}}},
            ST.ASC_BASE: {"addr": 0xD00, "props": {
                "GameplayTagCountContainer": {"offset": 0xF18, "size": 240},
                "UserAbilityActivationInhibited": {"offset": 0x3B8, "size": 1}}}})
        if extra_classes:
            classes.update(extra_classes)
        off = offsets({"classes": classes,
                       "instances": dict(offsets()["instances"], MainGameDirector=[self.DIRECTOR])})
        mem = FakeMem(values)
        by_id = {v: k for k, v in self.TAG_IDS.items()}
        mem.resolve_name = lambda nid: by_id.get(nid)
        return mem, off

    def test_phase_from_state_tag(self):
        for tag, expected in (("Bacchus.MainGame.State.SelectTrickCard", "select_trick"),
                              ("Bacchus.MainGame.State.PlayerSelectGlass", "select_glass")):
            mem, off = self._phase_world([tag, "Bacchus.MainGame.Camera.Mode.Near"])
            self.assertEqual(SnapshotBuilder(mem, off).snapshot(self.lg)["phase"], expected)

    def test_skill_target_glass_overrides_select_trick(self):
        mem, off = self._phase_world([
            "Bacchus.MainGame.State.SelectTrickCard",
            "Bacchus.MainGame.State.PlayerSelectGlass",
            "Bacchus.SkillEffect.Wait",
        ])
        snap = SnapshotBuilder(mem, off).snapshot(self.lg)
        self.assertEqual(snap["phase"], "select_glass")
        self.assertIn("skill_target", snap["effects"])
        self.assertIn("Bacchus.SkillEffect.Wait", snap["effects"])
        self.assertEqual(snap["card_selected"], -1)

    def test_suggest_rules_prompt_starts_on_change(self):
        # Live: the screen's focus sits on 更改 (option index 1), so a bare
        # Enter rerolls for coins; accepting is right+enter.
        b = SnapshotBuilder(None, {})
        b._suggested_fam_trick = lambda: 17
        self.assertEqual(b._prompt("suggest_rules"),
                         {"trick": 17, "options": ["accept", "change"], "default": 1})

    def test_coin_flip_provides_default_prompt(self):
        self.TAG_IDS["Bacchus.MainGame.State.CoinFlip"] = 0x114
        mem, off = self._phase_world(["Bacchus.MainGame.State.CoinFlip"])
        snap = SnapshotBuilder(mem, off).snapshot(self.lg)
        self.assertEqual(snap["phase"], "coin_flip")
        self.assertEqual(snap["prompt"], {"options": ["confirm"], "default": 0})

    def test_face_down_card_hides_id_lv_and_threshold(self):
        # B2 fair-play: Trick 16 face-down card must not leak id, lv, or threshold
        PPS, ARR, ITEM = 0x200000, 0x201000, 0x202000
        values = self._values()
        values[PPS + 0x10] = ARR      # CurrentSkillItems ptr
        values[PPS + 0x18] = 1        # count = 1
        values[ARR] = ITEM
        values[ITEM + 0x34] = 5       # SkillItemID = 5 (Bell)
        values[ITEM + 0x84] = 10      # RequiredAlcohol = 10
        values[ITEM + 0x131] = 1      # bIsFaceDown = 1
        values[ITEM + 0x130] = 0      # bIsSealed = 0
        values[ITEM + 0xA1] = 1       # bCanSelect = 1
        off = offsets({
            "classes": dict(offsets()["classes"], **{
                "PlayerProgressSubsystem": {"addr": 0xE00, "props": {
                    "CurrentSkillItems": {"offset": 0x10, "size": 16},
                }},
                "BCS_SkillItemDataAsset": {"addr": 0xF00, "props": {
                    "SkillItemID": {"offset": 0x34, "size": 4},
                    "RequiredAlcohol": {"offset": 0x84, "size": 4},
                    "bCanSelect": {"offset": 0xA1, "size": 1},
                    "bIsSealed": {"offset": 0x130, "size": 1},
                    "bIsFaceDown": {"offset": 0x131, "size": 1},
                }},
            }),
            "instances": dict(offsets()["instances"], PlayerProgressSubsystem=[PPS]),
        })
        snap = SnapshotBuilder(FakeMem(values), off).snapshot(self.lg)
        self.assertEqual(len(snap["hand"]), 1)
        card = snap["hand"][0]
        self.assertFalse(card["face_up"])
        self.assertIsNone(card["id"])
        self.assertIsNone(card["lv"])
        self.assertIsNone(card["threshold"])
        self.assertEqual(card["blocked"], "unknown")

    def test_phase_other_for_unknown_tag(self):
        mem, off = self._phase_world(["Bacchus.MainGame.Camera.Mode.Near"])
        self.assertEqual(SnapshotBuilder(mem, off).snapshot(self.lg)["phase"], "other")

    def test_phase_null_when_board_empty_and_no_state_tag(self):
        # Empty board and no state tag: not in a round, so no phase.
        mem, off = self._phase_world(["Bacchus.MainGame.Camera.Mode.Near"])
        mem.values[BOARD + 0x108] = 0
        snap = SnapshotBuilder(mem, off).snapshot(self.lg)
        self.assertFalse(snap["in_game"])
        self.assertIsNone(snap["phase"])

    def test_board_stage_tag_is_in_game_without_glasses(self):
        # play_board: the shelf holds the menu, no glass has spawned yet, so
        # the state tag alone must mark the round and expose the phase.
        mem, off = self._phase_world(["Bacchus.MainGame.State.PlayDrinkToBoard"])
        mem.values[BOARD + 0x108] = 0
        snap = SnapshotBuilder(mem, off).snapshot(self.lg)
        self.assertTrue(snap["in_game"])
        self.assertEqual(snap["phase"], "play_board")

    def _shelf_world(self, glass_count):
        """(mem, off): shelf (Watch Drinks) = 1/1/5, Glasses pre-sized to
        `glass_count` null entries, as the live board has before spawning."""
        BOARD_WD = 0x120
        SHELF, ARR = 0x100A000, 0x100D000
        DRINK_ACTORS = [0x100B000, 0x100B100, 0x100B200]
        SHELF_DATA = [0x100C000, 0x100C100, 0x100C200]
        values = self._values()
        values[BOARD + 0x100] = ARR                   # Glasses buffer
        values[BOARD + 0x108] = glass_count
        for i in range(3):
            values[ARR + 8 * i] = 0                   # no glass in the slot
        values[BOARD + BOARD_WD] = SHELF              # Watch Drinks array
        values[BOARD + BOARD_WD + 8] = 3
        for i, actor in enumerate(DRINK_ACTORS):
            values[SHELF + 8 * i] = actor
            values[actor + 0x40] = SHELF_DATA[i]      # DrinkData
            values[SHELF_DATA[i]] = [1, 1, 5][i]      # Alcohol
        return self._phase_world(
            ["Bacchus.MainGame.State.PlayDrinkToBoard"],
            extra_classes={
                "Board": {"addr": 0x900, "props": {
                    "Glasses": {"offset": 0x100, "size": 16},
                    "Watch Drinks": {"offset": BOARD_WD, "size": 16}}},
                "BCS_Drink": {"addr": 0xA80, "props": {
                    "DrinkData": {"offset": 0x40, "size": 8}}}},
            values=values)

    def test_menu_falls_back_to_shelf_before_glasses(self):
        mem, off = self._shelf_world(0)
        snap = SnapshotBuilder(mem, off).snapshot(self.lg)
        self.assertEqual(snap["menu"], [1, 1, 5])
        self.assertTrue(snap["in_game"])

    def test_menu_from_shelf_when_glass_slots_are_null(self):
        # Live board: Glasses is already sized to 3 but every entry is null
        # until the glasses spawn; the shelf still carries the menu.
        mem, off = self._shelf_world(3)
        snap = SnapshotBuilder(mem, off).snapshot(self.lg)
        self.assertEqual(snap["menu"], [1, 1, 5])
        self.assertTrue(snap["in_game"])

    def test_read_error_is_none(self):
        snap = SnapshotBuilder(FakeMem(), offsets()).snapshot(self.lg)
        self.assertIsNone(snap["in_game"])
        self.assertIsNone(snap["menu"])

    def test_field_override_and_unknown_class(self):
        off = offsets({"fields": {"in_game": [("Nope", "x"), ("C", "bIsGamePhase")]}})
        self.assertTrue(SnapshotBuilder(FakeMem(self._values()), off).snapshot(self.lg)["in_game"])

    def test_glass_props_per_instance(self):
        off = offsets({"classes": {"C": {"addr": 0x1000, "props": {
            "bDestroyed": {"offset": 0x0, "size": 1}}}},
            "instances": {"C": [0x3000, 0x4000, 0x5000]},
            "fields": {"glass.destroyed": [("C", "bDestroyed")]}})
        snap = SnapshotBuilder(FakeMem({0x3000: 0, 0x4000: 1}), off).snapshot(self.lg)
        self.assertEqual([g["destroyed"] for g in snap["glasses"]], [False, True, None])


if __name__ == "__main__":
    unittest.main()
