# -*- coding: utf-8 -*-
"""STATE: whitelisted snapshot and the knowledge ledger of revealed glasses.

Fair-play rule (DESIGN 3.1): the snapshot is built field by field from a
whitelist.  Policies only ever receive the snapshot, never the memory handle.
Glass degrees come exclusively from ``Ledger``, never from memory.
"""
import re
from dataclasses import dataclass
from weakref import WeakKeyDictionary

from .cards_meta import card_name, fam_rule_name
from .mem import MemError

# Fixed top-level key set of the snapshot.  Nothing else may ever be added.
SNAPSHOT_KEYS = (
    "phase", "in_game", "input_locked", "menu_locked", "me", "fam", "turn",
    "round", "menu", "glasses", "allowed", "hand", "card_selected",
    "focus_glass", "focus_card", "change", "trick_change", "prompt", "effects",
)

ME_KEYS = ("alcohol", "max", "coins", "level")
FAM_KEYS = ("alcohol", "max", "trick", "trick_gauge", "trick_gauge_max")
GLASS_KEYS = ("slot", "deg", "deg_source", "destroyed", "blessings")
CHANGE_KEYS = ("cost", "free_used", "available")
TRICK_CHANGE_KEYS = ("cost", "available")

# DLL frames use the same public state vocabulary, with a separate RPC context.
SNAPSHOT_V2_KEYS = SNAPSHOT_KEYS + (
    "hud_counters", "board_bottles", "board_bonus", "hand_limit", "focus",
    "modal", "discard", "drink_events",
)

FORBIDDEN_KEYS = frozenset({
    "DrinkDeck", "DrinkData", "CandidateGlasses", "PendingNextFamSkill",
    "bWonCoinFlip", "FixResult", "BCS_BartenderSelectGlassAlgorithmDataAsset",
    "bIsKnownToPlayer", "ptr", "pointer", "address", "addr", "rawptr", "rva",
    "objectptr", "objectaddress", "vtable", "uobject", "nativeptr", "bIsOpenedToPlayer",
})
_FORBIDDEN = {key.casefold() for key in FORBIDDEN_KEYS}
_ADDRESS = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
_CARD_IDENTITY = ("id", "name", "lv", "threshold", "cost")
_REVEAL_SOURCES = ("check", "revealed", "drink", "deduced")


def _forbidden_key(key):
    key = re.sub(r"[^a-z0-9.]", "", key.casefold())
    return (key in _FORBIDDEN or key.startswith(("pendingnextfamskill", "fixresult."))
            or key.endswith(("pointer", "address", "ptr")))


def sanitize_public(obj):
    """Strip private fields and visibility-dependent values from JSON data."""
    if isinstance(obj, list):
        return [sanitize_public(value) for value in obj]
    if isinstance(obj, dict):
        clean = {key: sanitize_public(value) for key, value in obj.items()
                 if isinstance(key, str) and not _forbidden_key(key)
                 and not _ADDRESS.search(key)}
        if "face_up" in obj or "idx" in obj or "bIsFaceDown" in obj:
            if (obj.get("face_up") is not True or obj.get("bIsFaceDown") is True
                    or type(clean.get("id")) is not int):
                for key in _CARD_IDENTITY:
                    if key in clean:
                        clean[key] = None
                if "face_up" in clean and obj.get("bIsFaceDown") is True:
                    clean["face_up"] = False
        if "deg" in obj and (obj.get("deg_source") not in _REVEAL_SOURCES
                            or obj.get("bIsOpenedToPlayer") is False
                            and obj.get("deg_source") in ("check", "revealed")):
            clean["deg"] = clean["deg_source"] = None
        if "board_bottles" in obj and obj.get("phase") != "play_board":
            clean["board_bottles"] = None
        return clean
    if isinstance(obj, str):
        return None if _ADDRESS.search(obj) else obj
    return obj if type(obj) in (int, float, bool) else None


def _fields(keys, kind):
    return dict.fromkeys(keys, kind)


# Leaf types are checked too: an object embedded in a scalar field cannot
# introduce a new subtree. Each tuple lists the permitted scalar alternatives.
_INDEX = (str, int)
_COUNTER = object()
_OPTION = {"id": _INDEX, "enabled": bool, "cost": int}
_OPTIONS = [(_OPTION, str, int)]
_CARD = {
    **_fields(("idx", "id", "lv", "threshold", "cost"), int),
    **_fields(("name", "blocked"), str),
    **_fields(("face_up", "usable"), bool),
}
_EVENT = {
    **_fields(("slot", "degree"), int), "event_id": _COUNTER,
    **_fields(("action_id", "match_id", "deal_id", "actor", "glass_key"), str),
}
_DISCARD = {
    "active": bool, "need": int, "remaining": int, "required": int,
    "selected": [int], "eligible": [int], "can_confirm": bool, "coin_per_card": int,
    "selection_known": bool,
}
_STATE_V2 = {
    "phase": str, "in_game": bool, "input_locked": bool, "menu_locked": bool,
    "me": _fields(ME_KEYS, int),
    "fam": {**_fields(FAM_KEYS, int), "trick_name": str},
    "turn": int, "round": int, "menu": [int],
    "glasses": [{"slot": int, "deg": int, "deg_source": str,
                 "destroyed": bool, "blessings": int}],
    "allowed": [int], "hand": [_CARD],
    "card_selected": int, "focus_glass": int, "focus_card": int,
    "change": {"cost": int, "free_used": (int, bool), "available": bool,
               "free_remaining": int},
    "trick_change": {"cost": int, "available": bool},
    "prompt": {"options": _OPTIONS, "default": int, "trick": int, "trick_name": str},
    "effects": [str],
    "hud_counters": _fields(("level", "round", "turn"), int),
    "board_bottles": [{"slot": int, "degree": int, "name": str, "is_special": bool}],
    "board_bonus": {"base_points": int, "same_type_multiplier": (float, int),
                    "special_count": int, "coin_bonus": int},
    "hand_limit": _fields(("base", "bonus", "total", "initial"), int),
    "focus": {"group": str, "target": _INDEX},
    "modal": {"id": str, "modal_id": str, "kind": str, "widget": str,
              "blocking": bool, "dismissable": bool, "options": _OPTIONS},
    "discard": _DISCARD, "drink_events": [_EVENT],
}
_CONTEXT = {
    **_fields(("bridge_epoch", "match_id", "deal_id"), str),
    "decision_revision": _COUNTER, "last_event_id": _COUNTER, "event_gap": bool,
    "modal_scan_complete": bool, "capabilities": [str],
}
_META = {
    "active_tags": [str], "camera_mode": str,
    "active_widgets": [(str, {"class": str, "in_viewport": bool, "visible": bool})],
}


def _project(value, shape):
    if isinstance(shape, dict):
        if isinstance(value, dict):
            return {key: _project(value[key], kind) for key, kind in shape.items()
                    if key in value}
    elif isinstance(shape, list):
        if isinstance(value, list):
            if shape is _OPTIONS:
                # Indices still refer to the visible list when an entry is unreadable.
                return [_project(raw, shape[0]) for raw in value]
            return [item for raw in value if (item := _project(raw, shape[0])) is not None]
    elif isinstance(shape, tuple):
        for kind in shape:
            projected = _project(value, kind)
            if projected is not None:
                return projected
    elif shape is _COUNTER:
        if type(value) is int and 0 <= value < 2 ** 63:
            return value
    elif type(value) is shape:
        if shape is not int or -(2 ** 31) <= value < 2 ** 31:
            return value
    return None


@dataclass
class SnapshotFrame:
    state: dict
    context: dict
    meta: dict = None


def _discard_view(discard, hand):
    if discard is None or discard.get("active") is False:
        return None
    required = discard.get("required", discard.get("need"))
    selected = discard.get("selected")
    eligible = discard.get("eligible")
    selection_known = discard.get("selection_known")
    # ISSUE-06: an unreadable AvailableItems list stays unknown. The candidate set is never rebuilt
    # from the hand, because that would invent options the game never offered.
    remaining = discard.get("remaining")
    if type(required) is int and selected is not None:
        remaining = max(0, required - len(selected))
    can_confirm = discard.get("can_confirm")
    if selection_known is False or can_confirm is False:
        # A definite native veto (or an unknown selection) is final; a matching count never
        # overrides it.
        can_confirm = False
    elif can_confirm is None:
        can_confirm = (type(required) is int and required > 0 and selected is not None
                       and len(set(selected)) == required and remaining in (0, None))
    view = {"active": True, "required": required, "selected": selected,
            "eligible": eligible, "remaining": remaining, "can_confirm": can_confirm,
            "coin_per_card": discard.get("coin_per_card")}
    if selection_known is not None:
        view["selection_known"] = selection_known
    return view


class DllSnapshotBuilder:
    """Read a public frame and apply same-deal observations to its ledger."""

    def __init__(self, client):
        self.client = client
        self._ledgers = WeakKeyDictionary()

    def snapshot_frame(self, ledger, *, after_event_id=None) -> SnapshotFrame:
        payload = self.client.snapshot(after_event_id=after_event_id)
        clean = sanitize_public(payload) if isinstance(payload, dict) else {}
        context = _project(clean.get("context"), _CONTEXT) or {}
        meta = _project(clean.get("meta"), _META) or {}
        public = _project(clean.get("state"), _STATE_V2) or {}
        state = {key: public.get(key) for key in SNAPSHOT_V2_KEYS}
        if state["menu"] is not None:
            state["menu"].sort()

        identity = tuple(context.get(key) for key in ("bridge_epoch", "match_id", "deal_id"))
        previous, last_seen = self._ledgers.get(ledger, (None, -1))
        if previous != identity:
            ledger.on_shuffle()
            if previous is None or previous[0] != identity[0]:
                last_seen = -1

        glasses = state["glasses"] or []
        can_record = identity[2] is not None and state["in_game"] is not False
        # ISSUE-14: the public menu of the current batch is loaded as soon as the frame is seen, so
        # a shuffle frame carrying the menu confirmed in play_board keeps it while the old slot
        # observations (already dropped by on_shuffle) are re-derived. Loading it before the event
        # loop also makes every same-deal entry below record against the correct multiset.
        if can_record and state["menu"]:
            ledger.set_menu(state["menu"])
        if can_record:
            for glass in glasses:
                slot, degree = glass.get("slot"), glass.get("deg")
                if (slot is not None and slot >= 0 and degree is not None
                        and glass.get("deg_source") in ("check", "revealed")):
                    ledger.on_check(slot, degree)

        events = []
        received = [event for event in state["drink_events"] or [] if event.get("event_id") is not None]
        for event in sorted(received, key=lambda item: item["event_id"]):
            event_id, slot, degree = (event.get(key) for key in ("event_id", "slot", "degree"))
            deal = event.get("deal_id")
            actor = {"player": "me", "bartender": "fam"}.get(event.get("actor"), event.get("actor"))
            if (event_id <= last_seen or deal is None or actor not in ("me", "fam")
                    or slot is not None and slot < 0):
                continue
            last_seen = event_id
            event["actor"] = actor
            events.append(event)
            # ISSUE-14: every event of this deal is applied, including two different slots with the
            # same degree. The native side already rejects true duplicates by cup identity, so the
            # ledger must never merge events that only share a degree.
            if (can_record and slot is not None and degree is not None and deal == identity[2]
                    and event.get("match_id", identity[1]) == identity[1]):
                ledger.on_drink(slot, degree)
        self._ledgers[ledger] = identity, last_seen
        state["drink_events"] = events

        for glass in glasses:
            known = ledger.get(glass.get("slot")) if can_record else None
            glass["deg"] = known["deg"] if known else None
            glass["deg_source"] = known["source"] if known else None
        for card in state["hand"] or []:
            if card.get("face_up") is True and card.get("id") is not None:
                card["name"] = card.get("name") or card_name(card["id"])
            else:
                card.update(dict.fromkeys(_CARD_IDENTITY))
        for field in ("fam", "prompt"):
            row = state[field]
            if row is not None:
                row["trick_name"] = row.get("trick_name") or fam_rule_name(row.get("trick"))
        state["discard"] = _discard_view(state["discard"], state["hand"])
        return SnapshotFrame(state, context, meta)

    def snapshot(self, ledger) -> dict:
        return self.snapshot_frame(ledger).state


PHASES = ("play_board", "select_trick", "select_glass", "suggest_rules", "coin_flip")
# Game tags that mark the round's step, read from the live process.
# Priority order matters: when a targeted trick card is selected, BOTH
# SelectTrickCard and PlayerSelectGlass (plus Bacchus.SkillEffect.Wait) are
# active simultaneously; PlayerSelectGlass must win so target selection is visible.
STATE_TAG_PRIORITY = (
    ("Bacchus.MainGame.State.PlayerSelectGlass", "select_glass"),
    ("Bacchus.MainGame.State.CoinFlip", "coin_flip"),
    ("Bacchus.MainGame.State.SuggestChangeRules", "suggest_rules"),
    ("Bacchus.MainGame.State.SelectTrickCard", "select_trick"),
    ("Bacchus.MainGame.State.PlayDrinkToBoard", "play_board"),
)
STATE_TAG_TO_PHASE = dict(STATE_TAG_PRIORITY)
SKILL_WAIT_TAG = "Bacchus.SkillEffect.Wait"
SKILL_EFFECT_PREFIX = "Bacchus.SkillEffect."
ASC_BASE = "AbilitySystemComponent"
TAG_COUNT = 0x20          # fallback offset used by older mocks
TAG_NUM_OFFSET = 0x08     # TArray/TMap NumElements in live UE5.8 container
TAG_STRIDE = 16           # TPair<FGameplayTag, int32>

DEFAULT_GLASS_SLOTS = 3
DEFAULT_GLASS_CLASS = "BP_Glass"

# key -> [(class, property), ...] tried in order; first one present in offsets
# wins.  Every entry was read off the live process (locate.py); properties
# whose home is not yet established are listed in UNRESOLVED_FIELDS and read
# as None until offsets["fields"] supplies them.
SUBSYSTEM = "MainGameSubsystem"
PROGRESS = "PlayerProgressSubsystem"
PHASE_SUBSYSTEM = "BCS_GamePhaseSubsystem"
STATUS = "BCS_DrinkerStatusComponent"
DEFAULT_FIELDS = {
    # bIsGamePhase reads 0 during a roulette round, so it is not the in-game
    # flag; a round is on when the board holds glasses (see _in_game).
    "in_game": [],
    "me.alcohol": [("@player", "AlcoholCurrent")],
    "me.max": [("@player", "AlcoholMax")],
    "me.coins": [(PROGRESS, "CurrentCoins")],
    "me.level": [(PROGRESS, "CurrentGameLevel")],
    "fam.alcohol": [("@fam", "AlcoholCurrent")],
    "fam.max": [("@fam", "AlcoholMax")],
    "fam.trick_gauge": [(SUBSYSTEM, "FamRuleGauge")],
    "turn": [(SUBSYSTEM, "CurrentTurn")],
    "round": [(PROGRESS, "CurrentRound")],
}
# Snapshot keys whose source is not established yet; the policy sees None.
UNRESOLVED_FIELDS = ("input_locked", "menu_locked", "fam.trick", "fam.trick_gauge_max",
                     "card_selected", "focus_glass", "focus_card",
                     "glass.destroyed", "glass.blessings", "glass.deg")
RULE_CLASS = "BCS_MainGameRuleDataAsset"
SKILL_CLASS = "BCS_SkillItemDataAsset"
# "@player" / "@fam" name the drinker status component of that role; the
# property table used for them is the one of the status component class.
ROLE_CLASS = STATUS


class Ledger(object):
    """Knowledge of revealed glasses.  Degrees enter through three channels
    only: ``check`` (inspect), ``drink`` (consumed after a clash) and
    ``deduced`` (two glasses known, one degree left in the public menu)."""

    def __init__(self, slots=DEFAULT_GLASS_SLOTS):
        self.slots = slots
        self._known = {}  # slot -> (deg, source)
        self.menu = None

    def on_shuffle(self, menu=None):
        """A shuffle invalidates every revealed glass.  ``menu`` is the public
        multiset of degrees after the shuffle."""
        self._known = {}
        self.menu = None
        if menu is not None:
            self.set_menu(menu)

    def reset(self):
        self.on_shuffle()

    def set_menu(self, menu):
        degrees = sorted(menu)
        if degrees:
            self.slots = max(self.slots, len(degrees))
        self.menu = degrees
        self._deduce()

    def on_check(self, slot, deg):
        self._record(slot, deg, "check")

    def on_drink(self, slot, deg):
        self._record(slot, deg, "drink")

    def get(self, slot):
        """Return ``{"deg": int, "source": str}`` or ``None`` if unrevealed."""
        entry = self._known.get(slot)
        return None if entry is None else {"deg": entry[0], "source": entry[1]}

    def known(self):
        """Return ``{slot: (deg, source)}`` for revealed glasses."""
        return dict(self._known)

    def _record(self, slot, deg, source):
        # An observation always supersedes an earlier deduction.
        self._known[slot] = (deg, source)
        self._deduce()

    def _deduce(self):
        """Fill in glasses the public menu pins down.

        The glasses are a permutation of the menu multiset, so once the
        unknown slots outnumber the distinct leftover degrees a single value
        is forced: one unknown slot with one leftover degree, or every
        leftover degree equal (a uniform menu like [-3, -3, -3])."""
        if self.menu is None:
            return
        self._known = {slot: entry for slot, entry in self._known.items() if entry[1] != "deduced"}
        unknown = [s for s in range(self.slots) if s not in self._known]
        if not unknown:
            return
        remaining = list(self.menu)
        for slot, (deg, _src) in self._known.items():
            if slot < 0 or slot >= self.slots:
                return
            if deg in remaining:
                remaining.remove(deg)
        if len(remaining) != len(unknown) or len(set(remaining)) != 1:
            return
        for slot in unknown:
            self._known[slot] = (remaining[0], "deduced")


class SnapshotBuilder(object):
    """Builds the whitelisted STATE dict from ``offsets`` (output of
    ``locate.locate``).  Every number is read at
    ``offsets["instances"][cls][i] + offsets["classes"][cls]["props"][prop]["offset"]``;
    anything that cannot be read is ``None`` and never guessed."""

    def __init__(self, mem, offsets):
        self.mem = mem
        self.offsets = offsets or {}
        fields = {}
        for key in list(DEFAULT_FIELDS) + list(UNRESOLVED_FIELDS):
            override = self.offsets.get("fields", {}).get(key)
            fields[key] = override if override else DEFAULT_FIELDS.get(key, [])
        self._fields = fields
        self._err = MemError

    # -- raw reads ---------------------------------------------------------
    def _raw(self, cls, prop, instance_index=0):
        try:
            if cls.startswith("@"):
                # role name -> that drinker's status component
                instances = [self.offsets["roles"][cls[1:]]]
                cls = ROLE_CLASS
            else:
                instances = self.offsets["instances"][cls]
            entry = self.offsets["classes"][cls]["props"][prop]
        except (KeyError, TypeError):
            return None
        if not isinstance(instances, (list, tuple)) or not instances:
            return None
        index = self.offsets.get("instance_index", {}).get(cls, 0) + instance_index
        if index < 0 or index >= len(instances):
            return None
        return self._value(instances[index] + entry["offset"], entry)

    def _value(self, addr, entry):
        """Typed read at ``addr``; ``None`` on failure."""
        size = entry["size"]
        try:
            if entry.get("fmt") == "f32":
                return self.mem.f32(addr)
            return {1: self.mem.u8, 2: self.mem.u16, 4: self.mem.i32,
                    8: self.mem.i64}[size](addr)
        except self._err:
            return None

    def _field(self, key, instance_index=0):
        for cls, prop in self._fields[key]:
            value = self._raw(cls, prop, instance_index)
            if value is not None:
                return value
        return None

    def _bool(self, key):
        value = self._field(key)
        return None if value is None else bool(value)

    @staticmethod
    def _int(value):
        return None if value is None else int(value)

    # -- snapshot ----------------------------------------------------------
    def snapshot(self, ledger):
        off = self.offsets
        in_game = self._in_game()
        phase = self._phase(in_game, off.get("phase_reader"))

        me = {
            "alcohol": self._int(self._field("me.alcohol")),
            "max": self._int(self._field("me.max")),
            "coins": self._int(self._field("me.coins")),
            "level": self._int(self._field("me.level")),
        }
        fam_trick = self._int(self._field("fam.trick"))
        if fam_trick is None:
            fam_trick = self._fam_trick()
        fam_gauge_max = self._int(self._field("fam.trick_gauge_max"))
        if fam_gauge_max is None:
            fam_gauge_max = self._fam_trick_gauge_max()
        fam = {
            "alcohol": self._int(self._field("fam.alcohol")),
            "max": self._int(self._field("fam.max")),
            "trick": fam_trick,
            "trick_gauge": self._int(self._field("fam.trick_gauge")),
            "trick_gauge_max": fam_gauge_max,
        }
        menu = self._menu()
        if menu is not None:
            ledger.set_menu(menu)

        state = dict.fromkeys(SNAPSHOT_KEYS)
        state["phase"] = phase
        state["in_game"] = in_game
        state["input_locked"] = self._input_locked() if not self._fields.get("input_locked") else self._bool("input_locked")
        state["menu_locked"] = self._bool("menu_locked")
        state["me"] = me
        state["fam"] = fam
        state["turn"] = self._int(self._field("turn"))
        state["round"] = self._int(self._field("round"))
        state["menu"] = menu
        state["glasses"] = self._glasses(ledger)
        state["allowed"] = None
        state["hand"] = self._hand(me, fam_trick)
        effects = self._effects()
        card_selected = self._int(self._field("card_selected"))
        if card_selected is None:
            card_selected = self._card_selected(effects)
        state["card_selected"] = card_selected
        focus = self.focus_glass()
        state["focus_glass"] = None if focus is None or focus < 0 else focus
        state["focus_card"] = self._int(self._field("focus_card"))
        state["change"] = dict.fromkeys(CHANGE_KEYS)
        state["trick_change"] = dict.fromkeys(TRICK_CHANGE_KEYS)
        state["prompt"] = self._prompt(phase)
        state["effects"] = effects
        return state

    def _skill_ranks(self):
        """Return {SkillItemID: max_unlocked_rank (0..3)} from SkillItemRanks TMap."""
        try:
            sub = self.offsets["instances"][PROGRESS][0]
            prop = self.offsets["classes"][PROGRESS]["props"]["SkillItemRanks"]
            data = self.mem.ptr(sub + prop["offset"])
            num = self.mem.i32(sub + prop["offset"] + 8)
        except (KeyError, IndexError, TypeError, self._err):
            return {}
        if not 0 < num <= 64 or not 0x10000 < data < 0x7FF000000000:
            return {}
        ranks = {}
        # TSparseArray<TSetElement<TPair<int32, int32>>>: 16-byte elements
        # [key: i32, value: i32, HashNextId: i32, HashIndex: i32]
        for i in range(num):
            try:
                key = self.mem.i32(data + 16 * i)
                val = self.mem.i32(data + 16 * i + 4)
            except self._err:
                break
            if 0 < key <= 1000 and 0 <= val <= 10:
                ranks[key] = val
        return ranks

    def _fam_trick(self):
        """Active Fam trick ID from MainGameSubsystem.CurrentFamSkill(s), or None."""
        try:
            mgs = self.offsets["instances"][SUBSYSTEM][0]
            mprops = self.offsets["classes"][SUBSYSTEM]["props"]
            id_off = self.offsets["classes"][SKILL_CLASS]["props"]["SkillItemID"]["offset"]
        except (KeyError, IndexError, TypeError):
            return None
        for pname in ("CurrentFamSkill",):
            if pname in mprops:
                try:
                    ptr = self.mem.ptr(mgs + mprops[pname]["offset"])
                    if 0x10000 < ptr < 0x7FF000000000:
                        return self._int(self.mem.i32(ptr + id_off))
                except self._err:
                    pass
        if "CurrentFamSkills" in mprops:
            try:
                arr = self.mem.ptr(mgs + mprops["CurrentFamSkills"]["offset"])
                cnt = self.mem.i32(mgs + mprops["CurrentFamSkills"]["offset"] + 8)
                if 0 < cnt <= 16 and 0x10000 < arr < 0x7FF000000000:
                    ptr = self.mem.ptr(arr + 8 * (cnt - 1))
                    if 0x10000 < ptr < 0x7FF000000000:
                        return self._int(self.mem.i32(ptr + id_off))
            except self._err:
                pass
        return None

    def _suggested_fam_trick(self):
        """Suggested Fam trick ID in suggest_rules from LastSuggestedFamSkill."""
        try:
            mgs = self.offsets["instances"][SUBSYSTEM][0]
            mprops = self.offsets["classes"][SUBSYSTEM]["props"]
            id_off = self.offsets["classes"][SKILL_CLASS]["props"]["SkillItemID"]["offset"]
            ptr = self.mem.ptr(mgs + mprops["LastSuggestedFamSkill"]["offset"])
        except (KeyError, IndexError, TypeError, self._err):
            return None
        if not 0x10000 < ptr < 0x7FF000000000:
            return None
        try:
            return self._int(self.mem.i32(ptr + id_off))
        except self._err:
            return None

    def _fam_trick_gauge_max(self):
        """FamRuleGaugeMax from DA_MainGameRule (MainGameSubsystem.MainGameRule)."""
        try:
            rule = self.offsets.get("main_game_rule")
            if not rule:
                mgs = self.offsets["instances"][SUBSYSTEM][0]
                off = self.offsets["classes"][SUBSYSTEM]["props"]["MainGameRule"]["offset"]
                rule = self.mem.ptr(mgs + off)
            if not 0x10000 < rule < 0x7FF000000000:
                return None
            goff = self.offsets["classes"][RULE_CLASS]["props"]["FamRuleGaugeMax"]["offset"]
            val = self.mem.i32(rule + goff)
            return val if 0 < val <= 32 else None
        except (KeyError, IndexError, TypeError, self._err):
            return None

    def _prompt(self, phase):
        """Prompt dict for suggest_rules / coin_flip."""
        if phase == "suggest_rules":
            suggested = self._suggested_fam_trick()
            if suggested is not None:
                # Live 2026-12-11: the screen offers [更改(硬币)][接受] and
                # keyboard focus starts on 更改, so the default option index is
                # 1 ("change"); plain Enter rerolls for coins.
                return {"trick": suggested, "options": ["accept", "change"], "default": 1}
        if phase == "coin_flip":
            return {"options": ["confirm"], "default": 0}
        return None

    def _hand(self, me=None, fam_trick=None):
        """Cards the player holds from PlayerProgressSubsystem.CurrentSkillItems.

        Reads SkillItemID, face-down/sealed/selectable flags, and effective
        rank/threshold from SkillItemRanks + RankRequiredAlcohol.  Face-down
        cards hide their id (None) to preserve fair-play.  Returns [] when
        empty, None when unreadable."""
        try:
            sub = self.offsets["instances"][PROGRESS][0]
            prop = self.offsets["classes"][PROGRESS]["props"]["CurrentSkillItems"]
            si_props = self.offsets["classes"][SKILL_CLASS]["props"]
            id_off = si_props["SkillItemID"]["offset"]
        except (KeyError, IndexError, TypeError):
            return None
        try:
            first = self.mem.ptr(sub + prop["offset"])
            count = self.mem.i32(sub + prop["offset"] + 8)
        except self._err:
            return None
        if not 0 <= count <= 32:
            return None
        if count == 0:
            return []
        if not 0x10000 < first < 0x7FF000000000:
            return None
        ranks = self._skill_ranks()
        me_alc = me.get("alcohol") if isinstance(me, dict) else None
        me_max = me.get("max") if isinstance(me, dict) else None
        fog_bonus = 20 if fam_trick == 9 else 0
        cards = []
        for index in range(count):
            try:
                item = self.mem.ptr(first + 8 * index)
                raw_id = self.mem.i32(item + id_off)
            except self._err:
                return None
            face_up = True
            if "bIsFaceDown" in si_props:
                try:
                    face_up = self.mem.u8(item + si_props["bIsFaceDown"]["offset"]) == 0
                except self._err:
                    pass
            sealed = False
            if "bIsSealed" in si_props:
                try:
                    sealed = self.mem.u8(item + si_props["bIsSealed"]["offset"]) != 0
                except self._err:
                    pass
            can_select = True
            if "bCanSelect" in si_props:
                try:
                    can_select = self.mem.u8(item + si_props["bCanSelect"]["offset"]) != 0
                except self._err:
                    pass
            # Read rank thresholds if present
            thresholds = []
            if "RankRequiredAlcohol" in si_props:
                try:
                    roff = si_props["RankRequiredAlcohol"]["offset"]
                    rarr = self.mem.ptr(item + roff)
                    rcnt = self.mem.i32(item + roff + 8)
                    if 0 < rcnt <= 8 and 0x10000 < rarr < 0x7FF000000000:
                        thresholds = [self.mem.i32(rarr + 4 * j) for j in range(rcnt)]
                except self._err:
                    pass
            if not thresholds and "RequiredAlcohol" in si_props:
                try:
                    thresholds = [self.mem.i32(item + si_props["RequiredAlcohol"]["offset"])]
                except self._err:
                    pass
            max_rank = ranks.get(raw_id, 0)
            lv = None
            threshold = None
            blocked = "none"
            usable = None
            if thresholds:
                cap = min(max_rank, len(thresholds) - 1)
                eff_thresh = [
                    (me_max + t + fog_bonus if (t < 0 and me_max is not None) else (t + fog_bonus if t >= 0 else None))
                    for t in thresholds[:cap + 1]
                ]
                if me_alc is not None:
                    best_r = None
                    for r_idx, th in enumerate(eff_thresh):
                        if th is not None and me_alc >= th:
                            best_r = r_idx
                    if best_r is not None:
                        lv = best_r + 1
                        threshold = eff_thresh[best_r]
                    else:
                        lv = 1
                        threshold = eff_thresh[0]
                        blocked = "threshold"
                else:
                    lv = cap + 1
                    threshold = eff_thresh[cap]
            if sealed or not can_select:
                blocked = "trick" if sealed else "unknown"
                usable = False
            elif blocked == "threshold":
                usable = False
            elif threshold is not None and me_alc is not None:
                usable = True
            if not face_up:
                # Fair-play (B2): hide threshold & usability hints that could
                # fingerprint a face-down card under Trick 16 (Blind Shuffle).
                cards.append({
                    "idx": index,
                    "id": None,
                    "lv": None,
                    "face_up": False,
                    "threshold": None,
                    "cost": 0,
                    "blocked": "trick" if sealed else "unknown",
                    "usable": False if sealed else None,
                })
            else:
                cards.append({
                    "idx": index,
                    "id": raw_id,
                    "lv": lv,
                    "face_up": True,
                    "threshold": threshold,
                    "cost": 0,
                    "blocked": blocked,
                    "usable": usable,
                })
        return cards

    def _in_game(self):
        """True while a roulette round is on.  A round is either the board
        stage (the shelf already holds the drink menu, tag PlayDrinkToBoard)
        or any later stage (glasses sit on the board).  The glasses array is
        empty during the board stage, so a state tag is the only evidence
        there; a state tag also keeps working when the glasses array itself
        cannot be read."""
        if self._fields.get("in_game"):
            return self._bool("in_game")
        tags = self.active_tags()
        if tags is not None and any(t in STATE_TAG_TO_PHASE for t in tags):
            return True
        glasses = self._glass_objects(self.offsets.get("glasses") or {})
        if glasses is None:
            return None
        return len(self._live(glasses)) > 0

    def active_tags(self):
        """Return list of active GameplayTag names on the Director ASC, or None.

        In UE5.8 FGameplayTagCountContainer, the active array length sits at
        +0x08 (falling back to +0x20 for legacy mocks).  Slots with count <= 0
        or literal 'None' are ignored."""
        try:
            asc = self._ability_system()
            prop = self.offsets["classes"][ASC_BASE]["props"]["GameplayTagCountContainer"]["offset"]
            elements = self.mem.ptr(asc + prop)
        except (KeyError, IndexError, TypeError, self._err):
            return None
        count = None
        try:
            c8 = self.mem.i32(asc + prop + TAG_NUM_OFFSET)
            if 0 <= c8 <= 64:
                count = c8
        except self._err:
            pass
        if count is None:
            try:
                count = self.mem.i32(asc + prop + TAG_COUNT)
            except self._err:
                return None
        if not 0 <= count <= 64 or not 0x10000 < elements < 0x7FF000000000:
            return None
        tags = []
        for index in range(count):
            try:
                tag = self.mem.resolve_name(self.mem.ptr(elements + TAG_STRIDE * index))
            except self._err:
                return None
            if not tag or tag == "None":
                continue
            # Filter out freed/zero-count entries when live count field is readable
            try:
                tcnt = self.mem.i32(elements + TAG_STRIDE * index + 8)
                if not 0 < tcnt <= 100:
                    continue
            except self._err:
                pass
            if tag not in tags:
                tags.append(tag)
        return tags

    def _effects(self):
        """Visible gameplay effects: Bacchus.SkillEffect.* tags + skill_target marker."""
        tags = self.active_tags() or []
        out = [t for t in tags if t.startswith(SKILL_EFFECT_PREFIX)]
        waiting_glass = False
        if SKILL_WAIT_TAG in tags and "Bacchus.MainGame.State.PlayerSelectGlass" in tags:
            waiting_glass = True
        else:
            ws_flags = self._bp_glass_flags("WaitSelectForSkill")
            if ws_flags and any(ws_flags):
                waiting_glass = True
        if waiting_glass and "skill_target" not in out:
            out.append("skill_target")
        return out

    def _card_selected(self, effects):
        """Active card SkillItemID when a targeted card is awaiting target selection."""
        try:
            mgs = self.offsets["instances"][SUBSYSTEM][0]
            off = self.offsets["classes"][SUBSYSTEM]["props"]["TrickCancelSkillItem"]["offset"]
            ptr = self.mem.ptr(mgs + off)
            if 0x10000 < ptr < 0x7FF000000000:
                id_off = self.offsets["classes"][SKILL_CLASS]["props"]["SkillItemID"]["offset"]
                return self._int(self.mem.i32(ptr + id_off))
        except (KeyError, IndexError, TypeError, self._err):
            pass
        if "skill_target" in (effects or ()):
            return -1
        return None

    def camera_mode(self):
        """Active camera mode suffix (e.g. 'near') from Director ASC tags, or None."""
        tags = self.active_tags()
        if not tags:
            return None
        prefix = "Bacchus.MainGame.Camera.Mode."
        for tag in tags:
            if tag.startswith(prefix):
                return tag[len(prefix):].lower()
        return None

    def _phase(self, in_game, reader=None):
        """Current phase from the state tags on the director's ability system.

        Uses STATE_TAG_PRIORITY so PlayerSelectGlass takes precedence over
        SelectTrickCard when a targeted card is waiting for glass selection."""
        if in_game is not True:
            return None
        tags = self.active_tags()
        if tags is None:
            return None
        tag_set = set(tags)
        for tag, phase in STATE_TAG_PRIORITY:
            if tag in tag_set:
                return phase
        return "other"

    def _ability_system(self):
        """Address of the director's ability system component."""
        director = self.offsets["instances"]["MainGameDirector"][0]
        prop = self.offsets["classes"]["MainGameDirector"]["props"]["AbilitySystem"]["offset"]
        return self.mem.ptr(director + prop)

    def _input_locked(self):
        """True while the game inhibits ability activation (input ignored)."""
        try:
            asc = self._ability_system()
            prop = self.offsets["classes"][ASC_BASE]["props"]["UserAbilityActivationInhibited"]["offset"]
            return self.mem.u8(asc + prop) != 0
        except (KeyError, IndexError, TypeError, self._err):
            return None

    def _menu(self):
        """Public multiset of degrees still up for grabs, sorted, or None.

        Primary source is the shelf (BP_Board_C.'Watch Drinks' -> BCS_Drink_DrinkData
        -> Alcohol), which is what the HUD shows and what shrinks as glasses are
        drunk. When the shelf cannot be read, use the board only if every
        standing glass is open to the player."""
        src = self.offsets.get("glasses")
        if not src:
            return None
        shelf = self._watch_drinks_menu(src)
        if shelf is not None:
            return shelf
        glasses = self._glass_objects(src)
        if glasses is None:
            return None
        live = self._live(glasses)
        if not live:
            return []
        try:
            opened = self.offsets["classes"]["BCS_Glass"]["props"]["bIsOpenedToPlayer"]["offset"]
            if not all(self.mem.u8(glass + opened) == 1 for glass in live):
                return None
        except (KeyError, TypeError, self._err):
            return None
        items = []
        for glass in live:
            deg = self._degree(glass, src)
            if deg is None:
                return None
            items.append(deg)
        return sorted(items)

    @staticmethod
    def _live(objects):
        """Entries of a UObject array that actually point at an object."""
        return [o for o in objects if o and 0x10000 < o < 0x7FF000000000]

    def _watch_drinks_menu(self, src):
        """Fallback menu degrees from BP_Board_C.'Watch Drinks' (BCS_Drink actors)."""
        try:
            board = self.offsets["instances"][src["class"]][0]
            bcls = src.get("board_class", src["class"])
            wd = self.offsets["classes"][bcls]["props"]["Watch Drinks"]
            dd_off = self.offsets["classes"]["BCS_Drink"]["props"]["DrinkData"]["offset"]
            dclass = src["drink_class"]
            alc_entry = self.offsets["classes"][dclass]["props"][src["degree_prop"]]
        except (KeyError, IndexError, TypeError):
            return None
        try:
            arr = self.mem.ptr(board + wd["offset"])
            cnt = self.mem.i32(board + wd["offset"] + 8)
            if not 0 < cnt <= 16 or not 0x10000 < arr < 0x7FF000000000:
                return None
            items = []
            for i in range(cnt):
                drink_actor = self.mem.ptr(arr + 8 * i)
                if not 0x10000 < drink_actor < 0x7FF000000000:
                    return None
                data = self.mem.ptr(drink_actor + dd_off)
                if not 0x10000 < data < 0x7FF000000000:
                    return None
                val = self._int(self._value(data + alc_entry["offset"], alc_entry))
                if val is None:
                    return None
                items.append(val)
            return sorted(items)
        except self._err:
            return None

    def _glass_objects(self, src):
        """Addresses of the glasses on the board, or None when unreadable."""
        try:
            board = self.offsets["instances"][src["class"]][0]
            entry = self.offsets["classes"][src.get("board_class", src["class"])]["props"][src["prop"]]
        except (KeyError, IndexError, TypeError):
            return None
        try:
            first = self.mem.ptr(board + entry["offset"])
            count = self.mem.i32(board + entry["offset"] + 8)
        except self._err:
            return None
        # An empty board carries a null buffer: that is "no glasses", not an
        # unreadable board.
        if not 0 <= count <= 64:
            return None
        if count == 0:
            return []
        if not 0x10000 < first < 0x7FF000000000:
            return None
        try:
            return [self.mem.ptr(first + 8 * i) for i in range(count)]
        except self._err:
            return None


    def _degree(self, glass, src):
        """Degree of the drink in `glass`, or None when unreadable."""
        try:
            dclass = src["drink_class"]
            # DrinkData is declared on the native base BCS_Glass; the live
            # class BP_Glass_C only adds widgets.
            data = self.mem.ptr(glass + self.offsets["classes"]["BCS_Glass"]["props"][src["drink_prop"]]["offset"])
            entry = self.offsets["classes"][dclass]["props"][src["degree_prop"]]
        except (KeyError, TypeError, self._err):
            return None
        return self._int(self._value(data + entry["offset"], entry))

    def refresh_glasses(self, snap, ledger):
        """Re-populate snap['glasses'] from `ledger` after ledger sync (fixes B1)."""
        if isinstance(snap, dict):
            snap["glasses"] = self._glasses(ledger)
        return snap

    def _glasses(self, ledger):
        slots = ledger.slots
        glasses = []
        for slot in range(slots):
            known = ledger.get(slot)
            glasses.append({
                "slot": slot,
                "deg": None if known is None else known["deg"],
                "deg_source": None if known is None else known["source"],
                "destroyed": self._bool_slot("glass.destroyed", slot),
                "blessings": self._int(self._field("glass.blessings", slot)),
            })
        return glasses

    def _glass_flags(self, prop, cls_name="BCS_Glass"):
        """[value of the bool `prop` on each glass on the board], or None."""
        src = self.offsets.get("glasses")
        if not src:
            return None
        objects = self._glass_objects(src)
        if objects is None:
            return None
        try:
            entry = self.offsets["classes"][cls_name]["props"][prop]
            return [self.mem.u8(obj + entry["offset"]) for obj in objects]
        except (KeyError, self._err):
            return None

    def _bp_glass_flags(self, prop):
        """Read a bool property declared on BP_Glass_C across board glasses."""
        src = self.offsets.get("glasses") or {}
        gcls = src.get("glass_class", "BP_Glass_C")
        return self._glass_flags(prop, cls_name=gcls)

    def focus_glass(self):
        """Index of the focused glass on the board, -1 when none, None when
        the board cannot be read."""
        flags = self._glass_flags("bIsFocusing")
        if flags is None:
            return None
        for index, value in enumerate(flags):
            if value:
                return index
        return -1

    def revealed_degrees(self):
        """[(index, degree)] of the glasses currently opened/revealed to the
        player on screen, or None when the board cannot be read.  Uses
        bIsOpenedToPlayer (NOT bIsKnownToPlayer, which stays 1 for all
        unrevealed glasses in memory after the menu preview)."""
        src = self.offsets.get("glasses")
        flags = self._glass_flags("bIsOpenedToPlayer")
        if not src or flags is None:
            return None
        objs = self._glass_objects(src)
        if objs is None:
            return None
        out = []
        for index, opened in enumerate(flags):
            if opened and index < len(objs):
                degree = self._degree(objs[index], src)
                if degree is not None:
                    out.append((index, degree))
        return out

    def _bool_slot(self, key, slot):
        value = self._field(key, slot)
        return None if value is None else bool(value)
