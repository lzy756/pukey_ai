# -*- coding: utf-8 -*-
import unittest
from copy import deepcopy
from unittest.mock import Mock

from pukey_ai.state import (
    DllSnapshotBuilder, Ledger, SNAPSHOT_KEYS, SNAPSHOT_V2_KEYS, sanitize_public,
)


def event(event_id, deal, slot, degree, **fields):
    return {"event_id": event_id, "deal_id": deal, "slot": slot,
            "degree": degree, "actor": "me", **fields}


def payload(deal="d-1", *, epoch="e-1", match="m-1", **state):
    return {
        "state": {"phase": "select_glass", "in_game": True, "glasses": [{"slot": 0},
                   {"slot": 1}, {"slot": 2}], **state},
        "context": {"bridge_epoch": epoch, "match_id": match, "deal_id": deal,
                    "decision_revision": 7, "last_event_id": 12, "event_gap": False,
                    "capabilities": ["snapshot_v2"]},
        "meta": {"active_tags": ["Bacchus.MainGame.State.PlayerSelectGlass"],
                 "camera_mode": "glass", "active_widgets": []},
    }


class DllStateTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.builder = DllSnapshotBuilder(self.client)
        self.ledger = Ledger()

    def read(self, frame, **kwargs):
        self.client.snapshot.return_value = frame
        return self.builder.snapshot_frame(self.ledger, **kwargs)

    def test_strict_projection_and_visibility(self):
        raw = payload(
            "d-1", hand=[{"idx": 0, "face_up": True, "id": 1, "lv": 1},
                         {"idx": 1, "face_up": False, "id": 6, "lv": 3, "name": "hidden",
                          "threshold": 10, "cost": 200, "raw_pointer": 123},
                         {"idx": 2, "face_up": True, "id": {"ptr": 123}, "name": "hidden"}],
            fam={"trick": 11, "PendingNextFamSkillType": 4},
            prompt={"trick": 11, "options": ["accept", {"id": "change", "enabled": True,
                                                        "cost": 200, "ptr": "0xDEADBEEF"}]},
            glasses=[{"slot": 0, "deg": 2, "deg_source": "check", "DrinkDeck": [42]},
                     {"slot": 1, "deg": 99, "deg_source": None, "CandidateGlasses": [2]},
                     {"slot": 2, "deg": 99, "deg_source": "check", "bIsOpenedToPlayer": False}],
            me={"coins": 348, "alcohol": {"pointer": 123}, "FixResult": 9},
            focus={"group": "glasses", "target": {"slot": 0, "ptr": 123}},
            effects=["skill_target", {"DrinkDeck": [100]}],
        )
        raw["state"]["bWonCoinFlip"] = True
        raw["context"]["ptr"] = "0x12345678"
        raw["meta"]["active_widgets"] = [
            {"class": "WBP_Test", "visible": True, "address": 123},
        ]
        original = deepcopy(raw)
        frame = self.read(raw, after_event_id=8)
        state = frame.state
        self.client.snapshot.assert_called_once_with(after_event_id=8)
        self.assertEqual(raw, original)
        self.assertEqual(tuple(state), SNAPSHOT_V2_KEYS)
        self.assertEqual(SNAPSHOT_V2_KEYS[:19], SNAPSHOT_KEYS)
        self.assertEqual(state["me"], {"coins": 348, "alcohol": None})
        self.assertEqual(state["hand"][0]["name"], "查验")
        for card in state["hand"][1:]:
            for field in ("id", "name", "lv", "threshold", "cost"):
                self.assertIsNone(card[field])
        self.assertEqual(state["fam"]["trick_name"], state["prompt"]["trick_name"])
        self.assertTrue(state["fam"]["trick_name"])
        self.assertNotEqual(state["fam"]["trick_name"], "查验")
        self.assertEqual(state["prompt"]["options"][1],
                         {"id": "change", "enabled": True, "cost": 200})
        self.assertEqual(state["effects"], ["skill_target"])
        self.assertEqual(state["focus"], {"group": "glasses", "target": None})
        self.assertEqual([glass["deg"] for glass in state["glasses"]], [2, None, None])
        self.assertEqual(self.ledger.known(), {0: (2, "check")})
        self.assertEqual(frame.meta["active_widgets"], [{"class": "WBP_Test", "visible": True}])
        self.assertNotIn("ptr", frame.context)
        self.assertNotIn("bWonCoinFlip", state)

    def test_public_sanitizer_recurses_and_masks_private_values(self):
        self.assertEqual(sanitize_public([{"data": {"bIsKnownToPlayer": True,
                                                   "FixResult.secret": 7,
                                                   "PendingNextFamSkillId": 3,
                                                   "raw-address": 444,
                                                   "label": "0xDEADBEEF"}}]),
                         [{"data": {"label": None}}])
        self.assertEqual(sanitize_public({"face_up": False, "id": 2, "lv": 3}),
                         {"face_up": False, "id": None, "lv": None})

    def test_board_bottles_only_visible_on_board(self):
        row = {"slot": 1, "degree": 5, "name": "bottle", "is_special": False}
        frame = self.read(payload(phase="play_board", board_bottles=[{**row, "addr": 99}]))
        self.assertEqual(frame.state["board_bottles"], [row])
        frame = self.read(payload(board_bottles=[row], menu=[5, 1, 5]))
        self.assertIsNone(frame.state["board_bottles"])
        self.assertEqual(frame.state["menu"], [1, 5, 5])

    def test_duplicate_and_late_drinks_stay_with_the_original_deal(self):
        first = event(1, "d-1", 0, -3, actor="player")
        second = event(2, "d-1", 1, 5, actor="bartender")
        with unittest.mock.patch.object(self.ledger, "on_drink", wraps=self.ledger.on_drink) as drank:
            frame = self.read(payload(drink_events=[second, first, first]))
            self.assertEqual([e["actor"] for e in frame.state["drink_events"]], ["me", "fam"])
            self.assertEqual([g["deg"] for g in frame.state["glasses"]], [-3, 5, None])
            self.assertEqual(self.read(payload(drink_events=[first, second])).state["drink_events"], [])
            late = event(3, "d-1", 0, 9)
            current = event(4, "d-2", 2, 1)
            frame = self.read(payload("d-2", drink_events=[first, late, current]))
            self.assertEqual([e["event_id"] for e in frame.state["drink_events"]], [3, 4])
            self.assertEqual([g["deg"] for g in frame.state["glasses"]], [None, None, 1])
            self.assertEqual(drank.call_count, 3)

    def test_epoch_restart_resets_event_cursor_and_ledger(self):
        self.read(payload(drink_events=[event(12, "d-1", 0, 5)]))
        self.read(payload(epoch="e-2", drink_events=[event(1, "d-1", 1, -2)]))
        self.assertEqual(self.ledger.known(), {1: (-2, "drink")})

    def test_gap_keeps_visible_check_and_ignores_unattributed_degree(self):
        frame = payload(glasses=[{"slot": 0, "deg": 2, "deg_source": "check"},
                                 {"slot": 1, "deg": 5, "deg_source": "drink"}])
        frame["context"]["event_gap"] = True
        result = self.read(frame)
        self.assertTrue(result.context["event_gap"])
        self.assertEqual([g["deg"] for g in result.state["glasses"]], [2, None])

    def test_normalizes_native_and_canonical_discard(self):
        hand = [{"idx": 0, "face_up": True, "id": 1}, {"idx": 1, "face_up": False}]
        frame = self.read(payload(phase="discard", hand=hand,
                                  discard={"active": True, "need": 1, "selected": [0],
                                           "remaining": 0, "private": 123}))
        # ISSUE-06: AvailableItems is unreadable here, so the candidate list stays None instead of
        # being rebuilt from the hand.
        expected = {"active": True, "required": 1, "selected": [0], "eligible": None,
                    "remaining": 0, "can_confirm": True, "coin_per_card": None}
        self.assertEqual(frame.state["discard"], expected)
        self.client.snapshot.return_value = payload(phase="discard", hand=hand, discard=expected)
        self.assertEqual(self.builder.snapshot(self.ledger)["discard"], expected)
        # An explicit candidate list is preserved exactly as reported.
        explicit = self.read(payload(phase="discard", hand=hand, discard={
            "required": 1, "selected": [0], "eligible": [1], "can_confirm": True}))
        self.assertEqual((explicit.state["discard"]["eligible"],
                          explicit.state["discard"]["can_confirm"]), ([1], True))
        self.assertIsNone(self.read(payload(discard={"active": False})).state["discard"])

    def test_normalizes_dll_discard_without_eligible_and_empty_selection(self):
        hand = [{"idx": i, "face_up": True, "id": 1} for i in range(3)]
        frame = self.read(payload(phase="discard", hand=hand,
                                  discard={"required": 2, "selected": [], "coin_per_card": 20}))
        # ISSUE-06: missing AvailableItems stays None; it is no longer rebuilt as [0, 1, 2].
        self.assertEqual(frame.state["discard"], {
            "active": True, "required": 2, "selected": [], "eligible": None,
            "remaining": 2, "can_confirm": False, "coin_per_card": 20})
        frame = self.read(payload(phase="discard", hand=hand,
                                  discard={"required": 2, "selected": [2]}))
        self.assertEqual((frame.state["discard"]["eligible"], frame.state["discard"]["remaining"]),
                         (None, 1))
        # ISSUE-06: a definite can_confirm=False is never rewritten to True by an equal count.
        frame = self.read(payload(phase="discard", hand=hand,
                                  discard={"required": 2, "selected": [0, 1],
                                           "eligible": [2], "can_confirm": False}))
        self.assertEqual((frame.state["discard"]["eligible"],
                          frame.state["discard"]["can_confirm"],
                          frame.state["discard"]["remaining"]), ([2], False, 0))


if __name__ == "__main__":
    unittest.main()
