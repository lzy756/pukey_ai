# -*- coding: utf-8 -*-
"""Rule-based policy (strategy doc section 8, DESIGN section 7.1).

Pure decision making: no memory access, no input.  Unknown fields (`None`)
never cause a risky action; the policy either waits (`None`) or picks the
conservative branch.
"""
from collections import Counter

# ---------------------------------------------------------------------------
# Static card table (strategy doc sections 3 and 12.2)
# ---------------------------------------------------------------------------
# thresholds: required intoxication for Lv1 / Lv2 / Lv3 / MAX
# multiplier : value multiplier for Lv1 / Lv2 / Lv3 / MAX
# chance     : per-level effect chance (see KEY per card)

CARD_CHECK = "check"
CARD_TWO_HAND = "two_hand"
CARD_COOL_DOWN = "cool_down"
CARD_BLESSING = "blessing"
CARD_BELL = "bell"
CARD_BREAKTHROUGH = "breakthrough"
CARD_DOPING = "doping"
CARD_HEAVEN_HELL = "heaven_hell"
CARD_PUKEY_KISS = "pukey_kiss"
CARD_RESET = "reset"

CARDS = {
    CARD_CHECK: {
        "no": 1, "names": ("check", "查验"),
        "thresholds": (1, 13, 25, 37), "multipliers": (1, 1, 1, 1),
        "chance": (0.0, 0.3, 0.6, 0.9),  # extra full-info reveal probability
    },
    CARD_TWO_HAND: {
        "no": 2, "names": ("two-hand", "two_hand", "twohand", "双杯"),
        "thresholds": (2, 14, 26, 38), "multipliers": (1, 1, 1, 1),
        "chance": (0.0, 0.1, 0.25, 0.5),  # own intake reduction
    },
    CARD_COOL_DOWN: {
        "no": 3, "names": ("cool down", "cool_down", "cooldown", "冷静"),
        "thresholds": (2, 14, 26, 38), "multipliers": (1, 1, 1, 1),
        "chance": (8, 8, 8, 10),  # intoxication removed
    },
    CARD_BLESSING: {
        "no": 4, "names": ("blessing", "祝福"),
        "thresholds": (10, 22, 34, 46), "multipliers": (2, 3, 4, 5),
        "chance": (0, 0, 0, 0),
    },
    CARD_BELL: {
        "no": 5, "names": ("bell", "错乱之钟", "钟"),
        "thresholds": (10, 22, 34, 46), "multipliers": (1, 1, 1, 1),
        "chance": (0.5, 0.3, 0.1, 0.0),  # failure probability
    },
    CARD_BREAKTHROUGH: {
        "no": 6, "names": ("breakthrough", "碎杯"),
        "thresholds": (2, 14, 26, 38), "multipliers": (1, 1, 1, 1),
        "chance": (0.0, 0.5, 1.0, 2.0),  # check cards gained
    },
    CARD_DOPING: {
        "no": 7, "names": ("doping", "兴奋剂"),
        "thresholds": (1, 13, 25, 37), "multipliers": (1, 1, 1, 1),
        "chance": (1, 2, 3, 4),  # intoxication reduction
    },
    CARD_HEAVEN_HELL: {
        "no": 8, "names": ("heaven hell", "heaven_hell", "heavenhell", "天堂地狱"),
        "thresholds": (2, 14, 26, 38), "multipliers": (1, 1, 1, 1),
        "chance": (1.0, 0.5, 0.25, 0.1),  # re-roll probability
    },
    CARD_PUKEY_KISS: {
        "no": 9, "names": ("pukey kiss", "pukey_kiss", "pukeykiss", "kiss", "呕吐之吻"),
        # relative threshold: max - 4 / -3 / -2 / -1 (see kiss_threshold)
        "thresholds": (-4, -3, -2, -1), "multipliers": (1, 1, 1, 1),
        "chance": (0, 1, 2, 3),  # check cards gained
    },
    CARD_RESET: {
        "no": 10, "names": ("reset", "重置"),
        "thresholds": (2, 14, 26, 38), "multipliers": (1, 1, 1, 1),
        "chance": (0.0, 0.25, 0.5, 1.0),  # guaranteed check card probability
    },
}

_CARD_BY_NO = {c["no"]: k for k, c in CARDS.items()}
_CARD_ALIASES = {}
for _kind, _card in CARDS.items():
    for _n in _card["names"]:
        _CARD_ALIASES[_n] = _kind

MAX_VALUE = 99  # blessing result is capped at 99
# Fam tricks that make us reroll the menu only when no glass is drinkable
CRITICAL_TRICKS = (9, 13, 14, 17)
# Fam tricks worth paying to change (V3 strategy doc §4 & §8.2)
BAD_TRICKS = (7, 9, 12, 13, 14, 16, 17, 18, 19)
# Menu change thresholds: cost -> minimum range worth keeping
FREE_KEEP_RANGE = 5
COST1_KEEP_RANGE = 3
NEAR_LIMIT_R = 6


def level_index(lv):
    """Map a hand-card level to a 0-based index into the static tables."""
    if lv is None:
        return 0
    if isinstance(lv, str):
        s = lv.strip().upper()
        if s.startswith("MAX"):
            return 3
        try:
            lv = int(s)
        except ValueError:
            return 0
    lv = int(lv)
    if lv >= 4 or lv <= 0:  # MAX is stored as 4 or 0 depending on the source
        return 3
    return min(lv, 4) - 1


def card_kind(card):
    """Return the static-table key of a hand card, or None when unknown."""
    if not isinstance(card, dict):
        return None
    if card.get("face_up") is False:
        return None
    cid = card.get("id")
    if isinstance(cid, bool):
        return None
    if isinstance(cid, int):
        return _CARD_BY_NO.get(cid)
    if isinstance(cid, str):
        key = cid.strip().lower()
        if key in _CARD_ALIASES:
            return _CARD_ALIASES[key]
    return None


def card_multiplier(card):
    kind = card_kind(card)
    if kind is None or card.get("lv") is None:
        return None
    return CARDS[kind]["multipliers"][level_index(card.get("lv"))]


def card_threshold(card, alcohol_max=None):
    """Absolute intoxication threshold of a card (None when unknown)."""
    if isinstance(card, dict) and _int(card.get("threshold")) is not None:
        return card["threshold"]
    kind = card_kind(card)
    if kind is None or card.get("lv") is None:
        return None
    t = CARDS[kind]["thresholds"][level_index(card.get("lv"))]
    if t < 0:  # relative to the player's limit
        if alcohol_max is None:
            return None
        return alcohol_max + t
    return t


def card_usable(card, state):
    """Whether a hand card can be played right now (conservative on None)."""
    if not isinstance(card, dict):
        return False
    if card.get("face_up") is False:
        return False
    usable = card.get("usable")
    if usable is not None:
        return bool(usable)
    blocked = card.get("blocked")
    if blocked not in (None, "none", "unknown"):
        return False
    me = state.get("me") or {}
    threshold = card_threshold(card, me.get("max"))
    alcohol = me.get("alcohol")
    if threshold is None or alcohol is None or alcohol < threshold:
        return False
    cost = card.get("cost")
    if cost is None and "cost" in card:
        return False
    if cost:
        coins = me.get("coins")
        if coins is None or coins < cost:
            return False
    return True


def usable_cards(state, kind):
    """Indices of playable hand cards of the given kind."""
    hand = state.get("hand") or []
    out = []
    for card in hand:
        if card_kind(card) == kind and card_usable(card, state):
            idx = card.get("idx")
            if idx is None and isinstance(card, dict):
                idx = hand.index(card)
            if idx is not None:
                out.append(idx)
    return out


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _live_glasses(state):
    """Glasses that can still be selected (not destroyed)."""
    glasses = state.get("glasses")
    if not isinstance(glasses, list):
        return []
    return [g for g in glasses if isinstance(g, dict) and not g.get("destroyed")]


def _slot(glass, glasses, pos):
    slot = _int(glass.get("slot"))
    return slot if slot is not None else pos


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def margin(state):
    """Safe margin R = me.max - me.alcohol, or None."""
    me = state.get("me") or {}
    mx, alcohol = _int(me.get("max")), _int(me.get("alcohol"))
    if mx is None or alcohol is None:
        return None
    return mx - alcohol


def glass_degree(glass):
    """Effective degree of a glass (blessings applied), None when unknown."""
    deg = _num(glass.get("deg"))
    if deg is None:
        return None
    return deg * blessing_multiplier(glass.get("blessings"))


def blessing_multiplier(blessings):
    """Multiply the blessing entries attached to a glass."""
    if isinstance(blessings, (list, tuple)):
        m = 1.0
        for b in blessings:
            v = b.get("multiplier") if isinstance(b, dict) else _num(b)
            if v is None or v < 1:
                continue
            m *= v
        return m
    v = _num(blessings)
    return v if v is not None and v >= 1 else 1.0


def safe_glasses(state):
    """Live glasses whose known degree is safe: degree <= R - 1."""
    r = margin(state)
    if r is None:
        return []
    out = []
    for pos, g in enumerate(_live_glasses(state)):
        deg = glass_degree(g)
        if deg is not None and deg <= r - 1:
            out.append((deg, _slot(g, state.get("glasses"), pos)))
    return out


def expected_degrees(state):
    """Expected degree of every live glass; known glasses keep their degree.

    Unknown glasses share the part of the public menu that is still unaccounted
    for.  Returns a list of (expected, slot) or [] when nothing can be said.
    """
    glasses = _live_glasses(state)
    if not glasses:
        return []
    menu = state.get("menu")
    known = sum(glass_degree(g) for g in glasses if glass_degree(g) is not None)
    unknown = [g for g in glasses if glass_degree(g) is None]
    if unknown:
        if not isinstance(menu, list) or any(_num(d) is None for d in menu):
            return [] if len(unknown) == len(glasses) else [
                (glass_degree(g), _slot(g, glasses, i))
                for i, g in enumerate(glasses) if glass_degree(g) is not None]
        rest = sum(menu) - known
        exp = rest / float(len(unknown))
    else:
        exp = None
    out = []
    for i, g in enumerate(glasses):
        deg = glass_degree(g)
        out.append((deg if deg is not None else exp, _slot(g, glasses, i)))
    return out


def menu_range(menu):
    if not isinstance(menu, list) or any(_num(d) is None for d in menu):
        return None
    if not menu:
        return None
    return max(menu) - min(menu)


# ---------------------------------------------------------------------------
# Phase handlers
# ---------------------------------------------------------------------------

def _priced_action(name, quote, state, allow_spend, limit=None):
    cost = _int(quote.get("cost"))
    if quote.get("available") is not True or cost is None or cost < 0:
        return None
    if cost == 0:
        return {"act": name}
    coins = _int((state.get("me") or {}).get("coins"))
    if allow_spend and coins is not None and coins >= cost and (limit is None or cost <= limit):
        return {"act": name, "allow_spend": True, "max_cost": cost}
    return None


def _decide_play_board(state, semantic, allow_spend):
    confirm = {"act": "confirm_board" if semantic else "skip"}
    menu = state.get("menu")
    spread = menu_range(menu)
    if spread is None or state.get("me") is None:
        return confirm
    change = state.get("change") or {}
    reroll = _priced_action("reroll_board" if semantic else "change_menu",
                            change, state, allow_spend, limit=1)
    if reroll is None:
        return confirm
    r = margin(state)
    if r is not None and r <= NEAR_LIMIT_R:
        return confirm if min(menu) < r else reroll
    bonus = state.get("board_bonus") or {}
    if ((bonus.get("coin_bonus") or 0) > 0 or (bonus.get("special_count") or 0) > 0
            or ((bonus.get("same_type_multiplier") or 0) > 1
                and (bonus.get("base_points") or 0) > 0)):
        return confirm
    free = change["cost"] == 0
    extra_free = free and (_int(change.get("free_remaining")) or 0) > 1
    keep_range = FREE_KEEP_RANGE + extra_free if free else COST1_KEEP_RANGE
    return reroll if spread < keep_range else confirm


def _decide_discard(state):
    discard = state.get("discard") or {}
    if discard.get("selection_known") is False:
        return None
    selected = set(discard.get("selected") or [])
    required = _int(discard.get("required"))
    # ISSUE-06: only the native/derived confirmation predicate may emit confirm_discard. A matching
    # selected count never substitutes for a definite CanConfirm()==false.
    if discard.get("can_confirm") is True:
        return {"act": "confirm_discard"}
    if required is None or required <= 0:
        return None
    hand = {card.get("idx", pos): card for pos, card in enumerate(state.get("hand") or [])
            if isinstance(card, dict)}
    eligible = discard.get("eligible")
    if eligible is None:
        # ISSUE-06: no candidate list means no provably selectable card; wait instead of inventing
        # candidates from the hand.
        return None
    kinds = Counter(card_kind(card) for idx, card in hand.items() if idx not in selected)
    retention = {CARD_CHECK: 4, CARD_COOL_DOWN: 3, CARD_PUKEY_KISS: 3,
                 CARD_BREAKTHROUGH: 3, CARD_RESET: 2, CARD_DOPING: 2}

    def keep_value(idx):
        card = hand.get(idx, {})
        if card.get("face_up") is False:
            return (0, 0, idx)
        kind = card_kind(card)
        return (int(card_usable(card, state)), retention.get(kind, 1) - max(0, kinds[kind] - 1), idx)

    candidates = [idx for idx in eligible if type(idx) is int and idx >= 0 and idx not in selected]
    return {"act": "discard", "idx": min(candidates, key=keep_value)} if candidates else None


def can_dismiss_modal(modal):
    """Match the native tutorial/tips registry. Older snapshots may omit the flag."""
    return (modal.get("kind") in ("tutorial", "tips")
            and modal.get("dismissable", True) is True)


def modal_dismissal(modal):
    """ISSUE-08: the single Python capability gate for automatic modal dismissal.

    A definite ``dismissable is False`` (and every non tutorial/tips kind) is final: no close is
    ever proposed. A legacy fixture without the capability key stays compatible only when it has no
    options or an explicitly free close option.
    """
    if not can_dismiss_modal(modal):
        return None
    options = modal.get("options")
    free = []
    if isinstance(options, list) and options:
        for option in options:
            if (isinstance(option, dict) and option.get("id") in ("close", "dismiss")
                    and option.get("enabled") is not False and _int(option.get("cost")) == 0):
                free.append(option["id"])
        if not free:
            # A non-empty option list without a proven free close entry is never auto-dismissed.
            return None
    result = {"act": "dismiss_modal", "modal_id": modal.get("id") or modal.get("modal_id")}
    if free:
        result["option"] = free[0]
    return result


def _glass_info_incomplete(state):
    glasses = _live_glasses(state)
    return not glasses or any(glass_degree(g) is None for g in glasses)


def _decide_select_trick(state):
    me = state.get("me") or {}
    fam = state.get("fam") or {}
    hand = state.get("hand")
    if not isinstance(hand, list):
        return None
    any_usable = any(card_usable(c, state) for c in hand if isinstance(c, dict))

    # (1) brain fog (+20 threshold) and nothing can be played: skip
    if _int(fam.get("trick")) == 9 and not any_usable:
        return {"act": "skip"}

    # (2) check card while glass information is incomplete
    if _glass_info_incomplete(state):
        checks = usable_cards(state, CARD_CHECK)
        if checks:
            return {"act": "card", "idx": checks[0]}

    r = margin(state)
    safe = safe_glasses(state)

    # (2.5) emergency survival: even the smallest glass in the menu busts us
    menu = state.get("menu")
    must_survive = (
        r is not None and isinstance(menu, list) and menu
        and all(_num(d) is not None for d in menu) and min(menu) > r - 1
    )
    if must_survive:
        for survival_kind in (CARD_BREAKTHROUGH, CARD_PUKEY_KISS, CARD_COOL_DOWN,
                              CARD_DOPING, CARD_HEAVEN_HELL, CARD_RESET):
            cands = usable_cards(state, survival_kind)
            if cands:
                return {"act": "card", "idx": cands[0]}

    # (3) bell: Fam drinks the other two glasses, we need one safe glass
    if safe:
        bells = usable_cards(state, CARD_BELL)
        if bells:
            return {"act": "card", "idx": bells[0]}

    # (4) execute: bless a glass so that its value covers Fam's remaining margin
    # (supports single blessing or combining multiple usable blessings in hand)
    remaining = None
    fmax, falcohol = _int(fam.get("max")), _int(fam.get("alcohol"))
    if fmax is not None and falcohol is not None:
        remaining = fmax - falcohol
    if remaining is not None and r is not None:
        blessings = [c for c in hand if isinstance(c, dict)
                     and card_kind(c) == CARD_BLESSING and card_multiplier(c) is not None
                     and card_usable(c, state)]
        if blessings:
            blessings.sort(key=lambda c: -(card_multiplier(c) or 1))
            total_mult = 1
            for bcard in blessings:
                total_mult *= (card_multiplier(bcard) or 1)
            best_value = None
            for pos, g in enumerate(_live_glasses(state)):
                deg = glass_degree(g)
                if deg is None or deg <= 0:
                    continue
                # we must still be able to drink one of the other glasses
                others_safe = any(
                    glass_degree(o) is not None and glass_degree(o) <= r - 1
                    for j, o in enumerate(_live_glasses(state)) if j != pos)
                if not others_safe:
                    continue
                value = min(MAX_VALUE, deg * total_mult)
                if value >= remaining and (best_value is None or value > best_value):
                    best_value = value
            if best_value is not None:
                # ISSUE-11: never name the target here. The played card only submits its idx; the
                # glass is chosen in the following select_glass (skill_target) phase.
                return {"act": "card", "idx": blessings[0].get("idx")}

    # (5) two-hand: only on a "1-1-high" menu with full information
    glasses = _live_glasses(state)
    degs = [glass_degree(g) for g in glasses]
    if (len(degs) == 3 and all(d is not None for d in degs) and r is not None):
        lo, mid, hi = sorted(degs)
        # The player drinks the two smaller glasses.
        if hi > 3 * mid and lo + mid < r:
            two_hands = usable_cards(state, CARD_TWO_HAND)
            if two_hands:
                # ISSUE-11: only the card index is submitted; the two target glasses are picked in
                # the following select_glass (skill_target) phase.
                return {"act": "card", "idx": two_hands[0]}

    # (6) nothing worth playing
    return {"act": "skip"}


def _decide_select_glass(state):
    glasses = _live_glasses(state)
    if not glasses:
        return None
    effects = state.get("effects") or []
    card_sel = _int(state.get("card_selected"))
    # Selecting a target glass for a played trick card (Check / Blessing / Breakthrough)
    if "skill_target" in effects or card_sel is not None:
        if card_sel in (1, -1, None):
            # Check (or unknown skill target): prefer an unrevealed glass
            for pos, g in enumerate(glasses):
                if glass_degree(g) is None:
                    return {"act": "select_glass", "slot": _slot(g, state.get("glasses"), pos)}
        if card_sel == 2:
            # A snapshot alone cannot identify both picks. Leave this to the caller.
            return None
        if card_sel in (4, 6, 8, 9):
            # Target the strongest known glass for these effects.
            known = [(glass_degree(g), _slot(g, state.get("glasses"), pos))
                     for pos, g in enumerate(glasses) if glass_degree(g) is not None]
            if known:
                return {"act": "select_glass", "slot": max(known, key=lambda pick: pick[0])[1]}
        return {"act": "select_glass", "slot": _slot(glasses[0], state.get("glasses"), 0)}
    safe = safe_glasses(state)
    fam = state.get("fam") or {}
    if _int(fam.get("trick")) == 17:
        # Trick 17: drinking something not stronger than Fam costs us 10 max.
        # The strongest safe glass dominates: whatever we leave her, a larger
        # own glass can only help, and it is still within the safe margin.
        if safe:
            slot = max(safe)[1]
            return {"act": "glass", "slot": slot}
    if safe:
        return {"act": "glass", "slot": min(safe)[1]}
    expected = expected_degrees(state)
    known = [e for e in expected if e[0] is not None]
    if known:
        return {"act": "glass", "slot": min(known)[1]}
    # nothing known at all: take the first glass (every choice is equivalent)
    slot = _slot(glasses[0], state.get("glasses"), 0)
    if slot is None:
        return None
    return {"act": "glass", "slot": slot}


def _suggested_trick(state):
    """Number of the trick on offer in the suggest_rules phase."""
    for key in ("suggested_trick", "new_trick", "candidate_trick"):
        v = _int(state.get(key))
        if v is not None:
            return v
    prompt = state.get("prompt")
    if isinstance(prompt, dict):
        v = _int(prompt.get("trick"))
        if v is not None:
            return v
        for opt in prompt.get("options") or []:
            if isinstance(opt, dict):
                v = _int(opt.get("trick"))
                if v is not None:
                    return v
    return None


def _choose_default(state, fallback_index=0):
    prompt = state.get("prompt")
    if not isinstance(prompt, dict):
        return None
    options = prompt.get("options")
    if not isinstance(options, list) or not options:
        return None
    idx = _int(prompt.get("default"))
    if idx is None or not 0 <= idx < len(options):
        idx = fallback_index
    return {"act": "choose", "idx": idx}


def _decide_suggest_rules(state, semantic, allow_spend):
    if _suggested_trick(state) in BAD_TRICKS:
        change = _priced_action("change_trick", state.get("trick_change") or {},
                                state, allow_spend)
        if change:
            if not semantic:
                change.update(act="pointer", name="change")
            return change
    if semantic:
        return {"act": "accept_trick"}
    return {"act": "pointer", "name": "accept"} if state.get("prompt") else {"act": "skip"}


class RulesPolicy(object):
    """Deterministic policy following the strategy document."""

    def __init__(self, *, allow_spend=False):
        self.allow_spend = allow_spend

    def decide(self, state, *, semantic=None, allow_spend=None):
        if not isinstance(state, dict) or state.get("in_game") is False:
            return None
        if semantic is None:
            semantic = any(key in state for key in ("hand_limit", "board_bonus", "drink_events", "modal"))
        allow_spend = self.allow_spend if allow_spend is None else self.allow_spend and allow_spend
        modal = state.get("modal") or {}
        if modal.get("blocking") is True:
            return modal_dismissal(modal)
        phase = state.get("phase")
        if phase == "discard":
            return _decide_discard(state)
        if phase == "play_board":
            return _decide_play_board(state, semantic, allow_spend)
        if phase == "select_trick":
            if semantic and isinstance(state.get("hand"), list):
                state = {**state, "hand": [c for c in state["hand"] if isinstance(c, dict)
                         and c.get("face_up") is True and card_usable(c, state)
                         and _int(c.get("cost")) == 0]}
            action = _decide_select_trick(state)
            return {"act": "skip_trick"} if action == {"act": "skip"} and semantic else action
        if phase == "select_glass":
            allowed = state.get("allowed")
            if isinstance(allowed, list):
                state = {**state, "glasses": [g for g in _live_glasses(state) if g.get("slot") in allowed]}
            return _decide_select_glass(state)
        if phase == "suggest_rules":
            return _decide_suggest_rules(state, semantic, allow_spend)
        if phase == "coin_flip":
            return {"act": "coin_flip"} if semantic else _choose_default(state)
        if phase not in (None, "other") and not semantic:
            return _choose_default(state)
        return None


_DEFAULT = RulesPolicy()


def decide(state):
    """Module-level entry point: same contract as RulesPolicy.decide."""
    return _DEFAULT.decide(state)
