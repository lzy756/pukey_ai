# -*- coding: utf-8 -*-
"""ACTION legality, key sequences and confirmation predicates.

run_action(action, get_snapshot, layout) validates the action, re-reads the
snapshot right before every injection and refuses to send anything when the
action is illegal, a field is missing, the game is not in the foreground or
input is locked. `shot` is not implemented and is always rejected.
"""
import json
import os
from copy import deepcopy
from dataclasses import dataclass, field
from time import monotonic, sleep
from uuid import uuid4

from . import input as input_mod
from .bridge import BridgeError
from .policy_rules import can_dismiss_modal, card_usable
from .state import SnapshotFrame, sanitize_public

KEYMAP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "keymap.json")


def load_keymap_file(path=None):
    """Optional {"keymap": {name: key|keys}} overrides from keymap.json.

    Only key sequences are configurable: the tool never uses the mouse, so
    screen coordinates would not survive a different resolution."""
    path = path or KEYMAP_FILE
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# action -> set of legal phases; None = any phase
LEGAL = {
    "glass": frozenset(["select_glass"]),
    "card": frozenset(["select_trick"]),
    "choose": frozenset(["coin_flip", "suggest_rules"]),
    "pointer": None,
    "change_menu": frozenset(["play_board"]),
    "change_trick": frozenset(["suggest_rules"]),
    "skip": frozenset(["suggest_rules", "play_board", "select_trick"]),
    "key": None,
    "wait": None,
}

# smallest gap between two actions, seconds
min_interval = 0.25

STEP_INTERVAL = 0.15      # gap between focus moves for `glass` (focus readable)
# The 出牌 row's focus is NOT exposed by the game (only the glass focus is),
# so a dropped tap silently shifts every later step.  Slow taps plus a
# settle wait and the input-lock check in _nav_ready are what keep it honest.
NAV_STEP = 0.35
# The glass focus flag (BCS_Glass.bIsFocusing) is set about a second after the
# arrow key (measured 2026-12-11: 0.3-1.3 s), so every glass move polls for the
# new value instead of reading once.
GLASS_MOVE_WAIT = 3.0
# The board carries null glass pointers while the cups animate in
# (measured up to ~20 s on a deal), so the wake wait is generous.
GLASS_WAKE_WAIT = 8.0
GLASS_POLL = 0.06
NAV_HOLD_MS = 60
# Phase-entry settle.  The card and cup rows ignore the first taps while
# the deal animation runs (live 2026-12-11: a skip sent right after the
# phase flip was swallowed, the retry then walked the row from the wrong
# position).  1.4 s covers the deal; taps start after it.
NAV_SETTLE = 1.4
MAX_STEPS = 4             # 3 glasses -> at most 2 real moves; allow retries
TARGET_DELAY = 0.30       # pause between picking a card and its target glass
MAX_WAIT_MS = 10000

# focus_glass and ACTION slot are both the 0-based index of the glass on
# the board (0..2), the same numbering as glasses[].slot in the snapshot.

# candidate keys for moving the glass focus, most likely first; verified per
# step against focus_glass, see _move_focus
DEFAULT_GLASS_KEYS = {"left": "left", "right": "right"}

# Key sequences verified live on 2026-12-11 (DESIGN §5, no layout.json).
# Phase-specific names win over the generic one; layout["keymap"] overrides
# any entry here.  An action with no mapping is rejected rather than guessed
# at; the tool is keyboard-only (no mouse, resolution-independent).
DEFAULT_KEYMAP = {
    "skip_play_board": ["right", "enter"],    # 就是它了: confirm the board
    "change": ["left", "enter"],              # 更改: reroll the menu
    "change_trick": ["enter"],                # 更改 (梵诡): focus starts here
    "accept": ["right", "enter"],             # 接受: right of 更改
    "skip_suggest_rules": ["right", "enter"],  # skip = 接受 the offered rule
    # select_trick is handled dynamically: [usable cards][跳过出牌], skip is
    # right x usable + enter (see _exec_skip).
}

# suggest_rules prompt option -> keymap entry (the screen's two buttons)
PROMPT_KEYMAP = {"accept": "accept", "change": "change_trick"}

# The suggest_rules modal ignores the keyboard while 更改 is unaffordable
# (live 2026-12-11: right/left/enter/space/tab all did nothing with 245 coins
# against a 300 cost), so its two buttons are clicked at a normalized screen
# point instead.  Measured on 1920x1080 with the whole window; a different
# UI scale is handled by keymap.json's "buttons" override.
DEFAULT_BUTTONS = {
    "accept": (0.900, 0.760),
    "change": (0.108, 0.780),
    # Skill-target mode: the cups are off the memory board and the highlighted
    # cup follows the cursor, so the target is clicked by position instead of
    # walked with the arrow keys.
    "cup0": (0.388, 0.790),
    "cup1": (0.487, 0.790),
    "cup2": (0.584, 0.790),
}

# ---------------------------------------------------------------- helpers

def _nav_ready(action, get_snapshot):
    """Reason the arrow-key row must not be walked yet, or None.

    The transition input lock at phase entry eats the first taps, so it is
    checked before the row is walked.
    """
    snap = get_snapshot()
    if not isinstance(snap, dict):
        return "no_snapshot"
    if snap.get("input_locked") is True:
        return "input_locked"
    # A stationary cursor over the window does NOT override keyboard
    # navigation (live 2026-12-11: a skip with the cursor over the board
    # still walked the row correctly), so it is only a warning, never a
    # rejection; rejecting there blocked a legitimate skip.
    return None


def _press_seq(get_snapshot, action, keys, step=STEP_INTERVAL, hold=None):
    """Tap `keys` in order, re-checking legality before every tap."""
    if not get_snapshot.live and get_snapshot.before.get("phase") in _FOCUS_GROUP:
        commits = [key for key in keys if key not in _NAV_KEYS]
        if commits and len(keys) > 1:
            if len(commits) != 1 or keys[-1] != commits[0] or action["act"] == "key":
                get_snapshot.reason = FOCUS_UNKNOWN
                return "rejected"
            # A fixed frame can verify the current button before a single tap.
            keys = commits
    for i, key in enumerate(keys):
        if not _recheck(action, get_snapshot, key=key):
            return "rejected"
        if hold:
            input_mod.Keyboard.tap(key, ms=hold)
        else:
            input_mod.Keyboard.tap(key)
        if i + 1 < len(keys):
            sleep(step)
    return "done"


def _nav_cards(snap):
    """Every card on the 出牌 row, in hand order.

    Live-verified 2026-12-11 (screenshot walk): the row is
    [card .. card][跳过出牌] and *every* card takes focus, including one whose
    requirement is unmet (it renders its detail with a red 醉酒度要求 and
    Enter on it does nothing).  Nothing is selected when the phase opens, so
    the first tap lands on the first card: card k needs k taps and 跳过出牌
    needs len(hand) taps.
    """
    hand = snap.get("hand") if isinstance(snap, dict) else None
    if not isinstance(hand, list):
        return []
    return [c for c in hand if isinstance(c, dict)]


def _map_seq(mapping, *names):
    """Key sequence mapped for the first of `names`, or None."""
    if not isinstance(mapping, dict):
        return None
    for name in names:
        km = mapping.get(name)
        if isinstance(km, str) and km in input_mod.GAME_KEYS:
            return [km]
        if isinstance(km, (list, tuple)) and km \
                and all(k in input_mod.GAME_KEYS for k in km):
            return list(km)
    return None

def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def check(action, snapshot):
    """Return None when the action may be sent now, else a rejection reason."""
    return _check_external(action, snapshot, allow_spend=False)


def _check_external(action, snapshot, *, allow_spend):
    if not isinstance(action, dict) or not isinstance(action.get("act"), str):
        return "bad_action"
    act = action["act"]
    if act == "shot":
        return "not_implemented"
    if act not in LEGAL:
        return "unknown_action"
    if act == "wait":
        return _check_fields(action)  # no input: no state guard needed
    if not isinstance(snapshot, dict):
        return "no_snapshot"
    if _obj(snapshot.get("modal")).get("blocking") is True:
        return MODAL_BLOCKING
    if snapshot.get("in_game") is False:
        return "not_in_game"
    # ISSUE-13: an unknown lock is not permission to send keys. Fail closed so
    # an external snapshot without lock evidence never gets blind input.
    if snapshot.get("input_locked") is None or (
            "menu_locked" in snapshot and snapshot.get("menu_locked") is None):
        return FOCUS_UNKNOWN
    if snapshot.get("input_locked") is True:
        return "input_locked"
    if snapshot.get("menu_locked") is True:
        return "menu_locked"
    if not input_mod.foreground_is_game():
        return "not_foreground"
    phase = snapshot.get("phase")
    allowed = LEGAL[act]
    if allowed is None:
        pass
    elif act == "choose" and isinstance(snapshot.get("prompt"), dict):
        pass  # a prompt is up: its options are clickable from any phase
    elif phase not in allowed:
        return "illegal_phase"
    reason = _check_fields(action)
    if reason is not None:
        return reason
    return _external_fee(action, snapshot, allow_spend)[1]


def _check_fields(action):
    act = action["act"]
    if act == "glass":
        if not _is_int(action.get("slot")) or not 0 <= action["slot"] <= 2:
            return "bad_field"
        if action.get("target") is not None:
            return "bad_field"
    elif act == "card":
        if not _is_int(action.get("idx")) or action["idx"] < 0:
            return "bad_field"
        if "target" in action and (not _is_int(action["target"])
                                  or not 0 <= action["target"] <= 2):
            return "bad_field"
    elif act == "choose":
        if not _is_int(action.get("idx")) or action["idx"] < 0:
            return "bad_field"
    elif act == "pointer":
        if not isinstance(action.get("name"), str) or not action["name"]:
            return "bad_field"
    elif act == "key":
        keys = action.get("keys")
        if keys is None and isinstance(action.get("key"), str):
            keys = [action["key"]]
        if not isinstance(keys, (list, tuple)) or not 1 <= len(keys) <= 8:
            return "bad_field"
        if any(not isinstance(k, str) or k not in input_mod.GAME_KEYS for k in keys):
            return "bad_field"
    elif act == "wait":
        if not _is_int(action.get("ms")) or not 0 <= action["ms"] <= MAX_WAIT_MS:
            return "bad_field"
    return None


def _recheck(action, get_snapshot, *, key=None):
    """Re-read right before an injection; False = stop sending."""
    snap = get_snapshot()
    reason = _check_external(action, snap, allow_spend=get_snapshot.allow_spend)
    if reason is None:
        reason = get_snapshot.guard(action, snap, key)
    if reason is not None:
        get_snapshot.reason = reason
    return reason is None


# ---------------------------------------------------------------- executors

def _await_focus(get_snapshot, prev, timeout=None):
    """focus_glass once it differs from `prev`, or None on timeout.

    Reads during the highlight animation report the old slot or none at all,
    so a single tap-then-read would mis-count the steps."""
    deadline = monotonic() + (GLASS_MOVE_WAIT if timeout is None else timeout)
    while True:
        snap = get_snapshot()
        val = snap.get("focus_glass") if isinstance(snap, dict) else None
        if _is_int(val) and val != prev:
            return val
        if monotonic() >= deadline:
            return None
        sleep(GLASS_POLL)


def _await_any_focus(action, get_snapshot, timeout=None):
    """The first readable focus_glass, or None on timeout.

    Right after the phase flips the highlight is not assigned yet; tapping
    then is wasted (the transition eats it).  Polls with a legality check so
    a phase change during the wait aborts the action."""
    deadline = monotonic() + (GLASS_WAKE_WAIT if timeout is None else timeout)
    while True:
        snap = get_snapshot()
        val = snap.get("focus_glass") if isinstance(snap, dict) else None
        if _is_int(val):
            return val
        reason = check(action, snap)
        if reason is not None and reason != "input_locked":
            get_snapshot.reason = reason
            return None
        if monotonic() >= deadline:
            return None
        sleep(GLASS_POLL)


def _select_glass_by_keys(action, get_snapshot, layout, target):
    """Select glass `target` (0..2) using pure keyboard arrow keys + Enter.

    When focus_glass is initially None (unfocused on phase entry), taps the
    right key once to wake keyboard focus and re-reads focus_glass before
    stepping.  Returns "done" on success, None if keyboard focus is unreadable
    or stuck."""
    sleep(NAV_SETTLE)
    snap = get_snapshot()
    focus = snap.get("focus_glass") if isinstance(snap, dict) else None
    keys = dict(DEFAULT_GLASS_KEYS)
    if isinstance(layout, dict) and isinstance(layout.get("glass_keys"), dict):
        keys.update(layout["glass_keys"])
    if not _is_int(focus):
        focus = _await_any_focus(action, get_snapshot)
    if not _is_int(focus):
        if not _recheck(action, get_snapshot):
            return "rejected"
        input_mod.Keyboard.tap(keys["right"], ms=NAV_HOLD_MS)
        focus = _await_focus(get_snapshot, None)
    if not _is_int(focus):
        return None
    pref = {"left": keys["left"], "right": keys["right"]}
    visited = {focus}
    locked_dir = None
    for _ in range(MAX_STEPS):
        if focus == target:
            break
        direction = locked_dir or ("right" if target > focus else "left")
        new = _move_focus(action, get_snapshot, focus, direction, pref)
        if new is None:
            return None
        if new in visited:
            locked_dir = "right" if direction == "left" else "left"
        visited.add(new)
        focus = new
    if focus == target:
        return _click_key(get_snapshot, action, "enter")
    return None


def _exec_glass(action, get_snapshot, layout):
    """Drink/target glass `slot` with arrow keys + Enter (no mouse)."""
    res = _select_glass_by_keys(action, get_snapshot, layout, action["slot"])
    if res is None:
        get_snapshot.reason = get_snapshot.reason or "focus_not_reached"
        return "rejected"
    return res


def _click_key(get_snapshot, action, key):
    if not _recheck(action, get_snapshot, key=key):
        return "rejected"
    input_mod.Keyboard.tap(key)
    return "done"


def _move_focus(action, get_snapshot, focus, direction, pref):
    """One verified step in `direction`. Tries the preferred key for the
    direction first, then the alternative; remembers the one that worked.
    Returns the new focus or None when no key moved it."""
    candidates = [pref[direction]] + [k for k in ("left", "right", "a", "d")
                                       if k != pref[direction]]
    for key in candidates:
        if not _recheck(action, get_snapshot):
            return None
        input_mod.Keyboard.tap(key, ms=NAV_HOLD_MS)
        new = _await_focus(get_snapshot, focus)
        if new is not None:
            pref[direction] = key
            return new
    return None


def _exec_card(action, get_snapshot, layout):
    """Pick card `idx` with arrow keys and Enter (no mouse).

    The 出牌 row is [cards..][跳过出牌]; every card takes focus, so card k is
    k taps from the unselected entry (see _nav_cards).  A card that asks for a
    target then picks its glass like the `glass` action."""
    idx = action["idx"]
    target = action.get("target")
    nav = _nav_cards(get_snapshot())
    rank = None
    for i, card in enumerate(nav):
        if card.get("idx") == idx:
            rank = i
            break
    if rank is None:
        get_snapshot.reason = TARGET_NOT_SELECTABLE
        return "rejected"
    input_mod.park_cursor()
    sleep(NAV_SETTLE)
    if rank:
        reason = _nav_ready(action, get_snapshot)
        if reason is not None:
            get_snapshot.reason = reason
            return "rejected"
    for _ in range(rank):
        if not _recheck(action, get_snapshot):
            return "rejected"
        input_mod.Keyboard.tap("right", ms=NAV_HOLD_MS)
        sleep(NAV_STEP)
    res = _click_key(get_snapshot, action, "enter")
    if res != "done" or target is None:
        return res
    sleep(TARGET_DELAY)
    target_state = get_snapshot()
    if isinstance(target_state, dict) and target_state.get("phase") == "select_glass":
        target_read = _ExternalReader(get_snapshot, deepcopy(target_state), False)
        res = _exec_glass({"act": "glass", "slot": target}, target_read, layout)
        get_snapshot.reason = target_read.reason
        return res
    sel = _select_glass_by_keys(action, get_snapshot, layout, target)
    if sel == "done":
        return "done"
    if sel == "rejected":
        return "rejected"
    # The card went out but its target was never picked: say so instead of
    # reporting success (live 2026-12-11: 查验 left the game waiting for a
    # target while the action claimed "done").
    get_snapshot.reason = "target_not_reached"
    return "rejected"


def _exec_choose(action, get_snapshot, layout):
    idx = action["idx"]
    snap = get_snapshot()
    prompt = snap.get("prompt") if isinstance(snap, dict) else None
    if isinstance(prompt, dict) and isinstance(prompt.get("options"), list) \
            and 0 <= idx < len(prompt["options"]):
        # suggest_rules shows one button per option; walk the prompt the same
        # way the policy does instead of guessing a list position.
        option = _option_id(prompt["options"][idx])
        target = _choice_target(snap.get("phase"), option)
        name = {"accept_trick": "accept", "change_trick": "change_trick",
                "confirm_board": "skip_play_board", "reroll_board": "change"}.get(target)
        km = layout.get("keymap") if isinstance(layout, dict) else None
        keys = _map_seq(km, name) if name else None
        keys = keys or (_map_seq(DEFAULT_KEYMAP, name) if name else None)
        if keys is not None:
            return _press_seq(get_snapshot, action, keys)
        if name is not None:
            return "rejected"
    # plain list prompt: navigate with S (list down) and confirm
    for _ in range(idx):
        if not _recheck(action, get_snapshot):
            return "rejected"
        input_mod.Keyboard.tap("s")
        sleep(STEP_INTERVAL)
    return _click_key(get_snapshot, action, "enter")


def _button_coords(layout, name):
    """Normalized (nx, ny) of a named modal button, or None."""
    buttons = layout.get("buttons") if isinstance(layout, dict) else None
    coords = buttons.get(name) if isinstance(buttons, dict) else None
    if not (isinstance(coords, (list, tuple)) and len(coords) == 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in coords)):
        coords = DEFAULT_BUTTONS.get(name)
    return coords


def _exec_pointer(action, get_snapshot, layout):
    """Click a named modal button (the only mouse use in the tool)."""
    coords = _button_coords(layout, action["name"])
    if coords is None:
        get_snapshot.reason = "unknown_button"
        return "rejected"
    sleep(NAV_SETTLE)
    if not _recheck(action, get_snapshot):
        return "rejected"
    input_mod.click_norm(coords[0], coords[1])
    # The hover would re-select a card after the keyboard moved the focus.
    input_mod.park_cursor()
    return "done"


def _exec_key(action, get_snapshot, layout):
    keys = action.get("keys")
    if keys is None:
        keys = [action["key"]]
    return _press_seq(get_snapshot, action, keys)


def _exec_button(name):
    """Named screen button: layout keymap, then the live-verified default."""
    def run(action, get_snapshot, layout):
        km = layout.get("keymap") if isinstance(layout, dict) else None
        keys = _map_seq(km, name) or _map_seq(DEFAULT_KEYMAP, name)
        if keys is None:
            return "rejected"
        return _press_seq(get_snapshot, action, keys)
    return run


def _exec_skip(action, get_snapshot, layout):
    """Skip the stage with keys: layout keymap, then the live-verified default."""
    snap = get_snapshot()
    phase = snap.get("phase") if isinstance(snap, dict) else None
    names = ["skip_" + phase, "skip"] if phase else ["skip"]
    km = layout.get("keymap") if isinstance(layout, dict) else None
    keys = _map_seq(km, *names) or _map_seq(DEFAULT_KEYMAP, *names)
    if keys is None and phase == "select_trick":
        # 跳过出牌 sits right of the cards (verified with the UI owner), so
        # walk past every card that can take focus, then confirm.
        keys = ["right"] * len(_nav_cards(snap)) + ["enter"]
    if keys is None:
        return "rejected"
    if phase in ("select_trick", "select_glass"):
        # the row's focus is unreadable: settle, guard, then slow navigation.
        # A cursor left on the row re-points the focus at the hovered card.
        input_mod.park_cursor()
        sleep(NAV_SETTLE)
        if len(keys) > 1:
            reason = _nav_ready(action, get_snapshot)
            if reason is not None:
                get_snapshot.reason = reason
                return "rejected"
        return _press_seq(get_snapshot, action, keys, step=NAV_STEP,
                          hold=NAV_HOLD_MS)
    return _press_seq(get_snapshot, action, keys)


def _exec_wait(action, get_snapshot, layout):
    sleep(action["ms"] / 1000.0)
    return "done"


EXECUTORS = {
    "glass": _exec_glass,
    "card": _exec_card,
    "choose": _exec_choose,
    "change_menu": _exec_button("change"),
    "change_trick": _exec_button("change_trick"),
    "skip": _exec_skip,
    "key": _exec_key,
    "pointer": _exec_pointer,
    "wait": _exec_wait,
}


# why the last run_action() returned "rejected" (surfaced by tool.py)
last_reason = None


def run_action(action, get_snapshot, layout):
    """Validate and execute one ACTION.

    get_snapshot() -> dict | None is re-read before every injection.
    Returns "done", "rejected" (nothing or no further input sent) or
    "unknown_action".
    """
    global last_reason
    status, last_reason = _run_external(action, get_snapshot, layout, allow_spend=False)
    return status


def _run_external(action, get_snapshot, layout, *, allow_spend, before=None, live=True):
    if not isinstance(action, dict) or not isinstance(action.get("act"), str):
        return "unknown_action", UNSUPPORTED_ACTION
    if action["act"] == "shot":
        return "rejected", "not_implemented"
    if action["act"] not in LEGAL:
        return "unknown_action", UNSUPPORTED_ACTION
    if before is None:
        before = deepcopy(get_snapshot())
    reason = _check_external(action, before, allow_spend=allow_spend)
    if reason is not None:
        return "rejected", reason
    reader = _ExternalReader(get_snapshot, before, allow_spend, live=live)
    status = EXECUTORS[action["act"]](action, reader, layout or {})
    return status, (reader.reason or "recheck") if status == "rejected" else None


# ---------------------------------------------------------------- confirm

def _changed(a, b):
    # a readable value becoming unreadable (or appearing) counts as a change
    return a != b and (a is not None or b is not None)


def _phase_changed(before, after):
    # phase turning unreadable is not evidence that the action worked
    return _changed(before.get("phase"), after.get("phase")) \
        and before.get("phase") is not None and after.get("phase") is not None

def _left_phase(before, after, phase):
    bp, ap = before.get("phase"), after.get("phase")
    if ap is None:
        return "unknown"
    if bp == phase and ap != phase:
        return "applied"
    return "not_applied"


# ISSUE-09: the only phases that prove a board/skip/coin interaction really completed. Any other
# transition (notably "other") and an unreadable phase are never business evidence.
_BOARD_SUCCESSORS = ("shuffle", "select_trick", "select_glass", "coin_flip",
                     "suggest_rules", "discard")
_SKIP_SUCCESSORS = ("select_glass", "play_board", "shuffle", "suggest_rules",
                    "coin_flip", "post_game")
_COIN_SUCCESSORS = ("play_board", "shuffle", "select_trick", "select_glass", "suggest_rules")


def _entered(before, after, phase, successors):
    """Three-state verdict: only a documented successor of `phase` proves completion."""
    if before.get("phase") != phase:
        return "not_applied"
    ap = after.get("phase")
    if ap is None or ap == "other":
        return "unknown"
    return "applied" if ap in successors else "not_applied"


def _exp_glass(before, after):
    return _left_phase(before, after, "select_glass")


def _hand_len(snap):
    hand = snap.get("hand")
    return len(hand) if isinstance(hand, list) else None


def _exp_card(before, after):
    b, a = _hand_len(before), _hand_len(after)
    if b is not None and a is not None:
        if a < b:
            return "applied"
    cs_b, cs_a = before.get("card_selected"), after.get("card_selected")
    if _changed(cs_b, cs_a):
        return "applied"
    if (b is not None and a is not None) or (cs_b is not None and cs_a is not None):
        return "not_applied"
    return "unknown"


def _exp_choose(before, after):
    bp, ap = before.get("prompt"), after.get("prompt")
    if _phase_changed(before, after) or _changed(bp, ap):
        return "applied"
    if bp is None and ap is None:
        if before.get("phase") is None or after.get("phase") is None:
            return "unknown"  # nothing comparable
    return "not_applied"


def _coins(snap):
    me = snap.get("me")
    if isinstance(me, dict):
        c = me.get("coins")
        if _is_int(c):
            return c
    return None


def _exp_change_menu(before, after):
    bm, am = before.get("menu"), after.get("menu")
    if isinstance(bm, list) and isinstance(am, list) and bm != am:
        return "applied"
    bc, ac = _coins(before), _coins(after)
    if bc is not None and ac is not None and ac < bc:
        return "applied"
    bch, ach = before.get("change"), after.get("change")
    if isinstance(bch, dict) and isinstance(ach, dict) \
            and bch.get("free_used") is False and ach.get("free_used") is True:
        return "applied"
    if (isinstance(bm, list) and isinstance(am, list)) \
            or (bc is not None and ac is not None) \
            or (isinstance(bch, dict) and isinstance(ach, dict)):
        return "not_applied"
    return "unknown"


def _fam_trick(snap):
    fam = snap.get("fam")
    if isinstance(fam, dict):
        t = fam.get("trick")
        if _is_int(t):
            return t
    return None


def _prompt_trick(snap):
    pr = snap.get("prompt")
    if isinstance(pr, dict):
        t = pr.get("trick")
        if _is_int(t):
            return t
    return None


def _exp_change_trick(before, after):
    bc, ac = _coins(before), _coins(after)
    if bc is not None and ac is not None and ac < bc:
        return "applied"
    bt, at = _fam_trick(before), _fam_trick(after)
    if _changed(bt, at):
        return "applied"
    bpt, apt = _prompt_trick(before), _prompt_trick(after)
    if _changed(bpt, apt):
        return "applied"
    if ((bc is not None and ac is not None) or (bt is not None and at is not None)
            or (bpt is not None and apt is not None)):
        return "not_applied"
    return "unknown"


def _exp_skip(before, after):
    # a skip never plays a card: the hand must be unchanged when the phase
    # moves, otherwise the row walked one step short and Enter played a card
    if _phase_changed(before, after):
        hl = _hand_len(before), _hand_len(after)
        if None not in hl and hl[0] != hl[1]:
            return "not_applied"
        return "applied"
    if before.get("phase") is None or after.get("phase") is None:
        return "unknown"
    return "not_applied"


def _exp_key(before, after):
    """Any observable change in phase, focus, hand, menu, stats or prompt."""
    for field in ("phase", "focus_glass", "focus_card", "card_selected",
                  "menu", "me", "fam", "prompt", "turn", "round"):
        if _changed(before.get(field), after.get(field)):
            return "applied"
    if _hand_len(before) != _hand_len(after):
        return "applied"
    return "not_applied"


def _exp_none(before, after):
    return "applied"


# action -> predicate(before, after) -> "applied" | "not_applied" | "unknown"
EXPECTED = {
    "glass": _exp_glass,
    "card": _exp_card,
    "choose": _exp_choose,
    "change_menu": _exp_change_menu,
    "change_trick": _exp_change_trick,
    "skip": _exp_skip,
    "key": _exp_key,
    "pointer": _exp_key,
    "wait": _exp_none,
}


def confirm(action, before, after):
    """Three-state confirmation of an action's effect."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return "unknown"
    if after.get("input_locked") is True:
        return "unknown"  # transition in progress: wait, do not count
    act = action.get("act") if isinstance(action, dict) else None
    if act in ("skip", "choose", "pointer"):
        name = _external_target(action, before)
        if name == "confirm_board":
            return _left_phase(before, after, "play_board")
        if name == "accept_trick":
            return _confirm_accept(before, after, spent=0)
    pred = EXPECTED.get(act)
    if pred is None:
        return "unknown"
    return pred(before, after)


# Stable reasons shared by both backends.
MODAL_BLOCKING = "modal_blocking"
FOCUS_UNKNOWN = "focus_unknown"
STALE_SNAPSHOT = "stale_snapshot"
TARGET_NOT_SELECTABLE = "target_not_selectable"
COST_UNKNOWN = "cost_unknown"
SPEND_NOT_ALLOWED = "spend_not_allowed"
INSUFFICIENT_COINS = "insufficient_coins"
COST_CHANGED = "cost_changed"
ACTION_CACHE_FULL = "action_cache_full"
BUTTON_DISABLED = "button_disabled"
WRONG_PHASE = "wrong_phase"
INPUT_LOCKED = "input_locked"
CARD_UNUSABLE = "card_unusable"
NO_UI_CHANGE = "no_ui_change"
PHASE_TIMEOUT = "phase_timeout"
BRIDGE_DISCONNECTED = "bridge_disconnected"
OUTCOME_UNKNOWN = "outcome_unknown"
# Submitted to the GameThread; action_status resolves it within seconds.
PENDING = "pending"
SELFTEST_FAILED = "selftest_failed"
UNBOUND_ACTION = "unbound_action"
UNSUPPORTED_ACTION = "unsupported_action"


@dataclass
class ActionResult:
    status: str
    confirm: str
    reason: str = None
    action_id: str = None
    spent: int = 0
    detail: dict = None
    _action: dict = field(default=None, init=False, repr=False, compare=False)
    _before: SnapshotFrame = field(default=None, init=False, repr=False, compare=False)
    # True once the bridge's action_status recorded a final outcome.
    _settled: bool = field(default=False, init=False, repr=False, compare=False)

    def to_dict(self):
        return {key: getattr(self, key) for key in
                ("status", "confirm", "reason", "action_id", "spent", "detail")}


def _obj(value):
    return value if isinstance(value, dict) else {}


def _state(frame):
    return _obj(frame.state if isinstance(frame, SnapshotFrame) else frame)


def interactivity_reason(state, context=None, *, backend="dll"):
    """Return None only when this frame is provably interactive.

    ISSUE-13: ``wait_ready`` and both action gates share one fail-closed
    predicate instead of each keeping its own list of "looks ready" cases.
    Anything unproven (unknown locks, an incomplete modal scan, a blocking
    dialog, a missing/transition phase) yields an explicit reason so callers
    never report success on a frame they could not verify.
    """
    state = _obj(state)
    modal = _obj(state.get("modal"))
    if modal.get("blocking") is True:
        return MODAL_BLOCKING
    # ISSUE-07: a partial DLL modal scan cannot prove that no dialog exists.
    if backend == "dll" and isinstance(context, dict) \
            and context.get("modal_scan_complete") is False:
        return FOCUS_UNKNOWN
    input_locked = state.get("input_locked")
    menu_locked = state.get("menu_locked")
    if input_locked is True or menu_locked is True:
        return INPUT_LOCKED
    # Unknown lock state: fail closed, exactly like the native C++ gate.
    if input_locked is None:
        return FOCUS_UNKNOWN
    if backend == "dll" and "menu_locked" in state and menu_locked is None:
        return FOCUS_UNKNOWN
    if backend == "dll":
        # A non-bool lock in a DLL frame is unproven, not unlocked.
        if not isinstance(input_locked, bool):
            return FOCUS_UNKNOWN
        if "menu_locked" in state and not isinstance(menu_locked, bool):
            return FOCUS_UNKNOWN
    phase = state.get("phase")
    if state.get("in_game") is False or phase == "post_game":
        return WRONG_PHASE
    # Transitions (and a missing phase) are not an actionable UI yet.
    if phase is None or phase in ("other", "shuffle", "cheer", "bust"):
        return PHASE_TIMEOUT
    return None


def _index(value):
    return _is_int(value) and value >= 0


def _choice(action, options):
    idx = action.get("idx")
    if isinstance(options, list) and _index(idx) and idx < len(options):
        return options[idx]
    return None


def _option_id(option):
    return option.get("id") if isinstance(option, dict) else option


_ALIASES = {"change_menu": "reroll_board", "card": "play_card", "glass": "select_glass"}
_SKIP = {"play_board": "confirm_board", "select_trick": "skip_trick",
         "suggest_rules": "accept_trick"}
SEMANTIC_ACTIONS = {
    "play_board": ("confirm_board", "reroll_board"),
    "suggest_rules": ("accept_trick", "change_trick"),
    "select_trick": ("play_card", "skip_trick"),
    "select_glass": ("select_glass",),
    "discard": ("discard", "confirm_discard"),
    "coin_flip": ("coin_flip",),
}
_PHASE = {name: phase for phase, names in SEMANTIC_ACTIONS.items() for name in names}
_FOCUS_TARGETS = {
    "play_board": {"confirm": "confirm_board", "confirm_board": "confirm_board",
                   "change": "reroll_board", "reroll_board": "reroll_board",
                   "change_menu": "reroll_board"},
    "suggest_rules": {"accept": "accept_trick", "accept_trick": "accept_trick",
                      "change": "change_trick", "change_trick": "change_trick"},
}
_FOCUS_GROUP = {"play_board": "play_board_buttons", "suggest_rules": "suggest_rules"}
PRICE_FIELDS = {"reroll_board": "change", "change_trick": "trick_change"}


def _choice_target(phase, option):
    if not isinstance(option, str):
        return None
    if phase == "coin_flip" and option in ("confirm", "coin_flip", "flip"):
        return "coin_flip"
    return _FOCUS_TARGETS.get(phase, {}).get(option)


def _fee_reason(quote, action, state, allow_spend, *, require_button=False):
    cost = quote.get("cost")
    if not _index(cost):
        return COST_UNKNOWN
    available = quote.get("available", quote.get("enabled"))
    if available is False or (require_button and available is not True):
        return BUTTON_DISABLED
    if cost > 0:
        max_cost = action.get("max_cost")
        if allow_spend is not True or action.get("allow_spend") is not True \
                or not _index(max_cost):
            return SPEND_NOT_ALLOWED
        if max_cost < cost:
            # Authorized, but the live quote is above the caller's ceiling.
            return COST_CHANGED
        coins = _coins(state)
        if coins is None or coins < cost:
            return INSUFFICIENT_COINS
    return None


def _card_at(state, idx):
    return next((card for card in _nav_cards(state) if card.get("idx") == idx), None)


def _discard_indices(args):
    if ("idx" in args) == ("idxs" in args):
        return None
    values = args.get("idxs", [args.get("idx")])
    if isinstance(values, list) and values and all(_index(i) for i in values) \
            and len(values) == len(set(values)):
        return values
    return None


def _reject(reason, *, status="rejected", action_id=None, detail=None):
    return ActionResult(status, "not_applied", reason, action_id, detail=detail)


class ActionExecutor:
    def check(self, action, frame):
        """Return a reason code or None when submission is allowed."""
        raise NotImplementedError

    def execute(self, action, frame):
        """Return an ActionResult carrying the effect confirmation evidence."""
        raise NotImplementedError

    def confirm(self, attempt, frame):
        """Return applied, not_applied or unknown for a new observation."""
        return _confirm_attempt(attempt, frame)

    def close(self):
        pass


class DllExecutor(ActionExecutor):
    def __init__(self, client, *, allow_spend=False):
        self.client = client
        self.allow_spend = allow_spend

    def _prepare(self, action, frame):
        state = _state(frame)
        phase = state.get("phase")
        raw_name = _obj(action).get("act")
        if not isinstance(raw_name, str) or raw_name in ("key", "pointer"):
            return None, {}, UNSUPPORTED_ACTION
        if raw_name == "wait":
            reason = None if "ms" not in action else _check_fields(action)
            return raw_name, {}, TARGET_NOT_SELECTABLE if reason else None
        modal = _obj(state.get("modal"))
        if modal.get("blocking") is True and raw_name != "dismiss_modal":
            return None, {}, MODAL_BLOCKING

        name = _ALIASES.get(raw_name, raw_name)
        args = {}
        option = None
        if name == "skip":
            name = _SKIP.get(phase)
            if name is None:
                return None, {}, WRONG_PHASE
        if name == "choose":
            options = modal.get("options") if modal else _obj(state.get("prompt")).get("options")
            option = _choice(action, options)
            option_id = _option_id(option)
            if modal and (isinstance(option_id, str) or _index(option_id)):
                name, args = "dismiss_modal", {"option": option_id}
            else:
                name = _choice_target(phase, option_id)
            if name is None:
                return None, {}, TARGET_NOT_SELECTABLE

        if name not in _PHASE and name != "dismiss_modal":
            return None, {}, UNSUPPORTED_ACTION
        if name != "dismiss_modal":
            if state.get("in_game") is False or phase != _PHASE[name]:
                return name, args, WRONG_PHASE
            # ISSUE-13: an unproven lock (explicit null) must not be read as
            # "unlocked"; refuse instead of submitting into an unknown UI.
            if state.get("input_locked") is None or (
                    "menu_locked" in state and state.get("menu_locked") is None):
                return name, args, FOCUS_UNKNOWN
            if state.get("input_locked") is True or state.get("menu_locked") is True:
                return name, args, INPUT_LOCKED

        # ISSUE-07: a partial modal scan cannot prove that no blocking dialog exists, so an empty
        # modal (or a requested close) fails closed, exactly like the native gate. This runs before
        # any submission so nothing reaches the bridge.
        context = frame.context if isinstance(frame, SnapshotFrame) else {}
        if context.get("modal_scan_complete") is False and (not modal or name == "dismiss_modal"):
            return name, args, FOCUS_UNKNOWN

        quote = None
        if name in PRICE_FIELDS:
            quote = _obj(state.get(PRICE_FIELDS[name]))
        elif name == "play_card":
            # ISSUE-11: the DLL protocol is an explicit two-phase commit. A play_card carrying a
            # target would have it silently dropped here (the glass is re-decided later), so such a
            # request is refused up front, before any validation, with zero submission to the DLL.
            if "target" in action and action.get("target") is not None:
                return name, {}, UNSUPPORTED_ACTION
            idx = action.get("idx")
            card = _card_at(state, idx) if _index(idx) else None
            if card is None:
                return name, args, TARGET_NOT_SELECTABLE
            if not card_usable(card, state):
                return name, args, CARD_UNUSABLE
            args["idx"] = idx
            quote = card
        elif name == "select_glass":
            slot = action.get("slot")
            if not _selectable_glass(state, slot, require_allowed=True):
                return name, args, TARGET_NOT_SELECTABLE
            args["slot"] = slot
        elif name in ("discard", "confirm_discard"):
            reason = _prepare_discard(name, action, state, args)
            if reason is not None:
                return name, args, reason
        elif name == "dismiss_modal":
            args, quote, reason = _prepare_modal(action, modal, args)
            if reason is not None:
                return name, args, reason

        if quote is not None:
            reason = _fee_reason(quote, action, state, self.allow_spend,
                                 require_button=name in PRICE_FIELDS)
            if reason is not None:
                return name, args, reason
        if isinstance(option, dict) and name != "dismiss_modal":
            reason = _fee_reason(option, action, state, self.allow_spend)
            if reason is not None:
                return name, args, reason
        epoch = getattr(self.client, "bridge_epoch", None)
        if not context.get("match_id") or not _index(context.get("decision_revision")) \
                or (epoch is not None and context.get("bridge_epoch") != epoch):
            return name, args, STALE_SNAPSHOT
        return name, args, None

    def check(self, action, frame):
        return self._prepare(action, frame)[2]

    def execute(self, action, frame):
        name, args, reason = self._prepare(action, frame)
        if reason is not None:
            return _reject(reason)
        if name == "wait":
            sleep(action.get("ms", 0) / 1000.0)
            return ActionResult("done", "applied")
        context = frame.context
        action_id = action.get("action_id") or uuid4().hex
        if not isinstance(action_id, str):
            return _reject(TARGET_NOT_SELECTABLE)
        authorized = self.allow_spend is True and action.get("allow_spend") is True
        max_cost = action.get("max_cost")
        authorized = authorized and _index(max_cost)
        try:
            reply = self.client.execute(
                name, args, action_id=action_id, allow_spend=authorized,
                max_cost=max_cost if authorized else None,
                expect_match_id=context["match_id"], expect_revision=context["decision_revision"],
            )
        except BridgeError as error:
            reason = _bridge_reason(error.code)
            if reason == OUTCOME_UNKNOWN:
                # The task may already be running: ask once before giving up.
                recorded = self._status(action_id)
                if recorded is not None:
                    return self._result(recorded, name, args, frame, action_id)
            if reason in (OUTCOME_UNKNOWN, BRIDGE_DISCONNECTED, PHASE_TIMEOUT):
                return ActionResult("done", "unknown", OUTCOME_UNKNOWN, action_id,
                                    detail=sanitize_public(error.detail))
            return _reject(reason, action_id=action_id, detail=sanitize_public(error.detail))
        if not isinstance(reply, dict) or reply.get("action_id", action_id) != action_id:
            return ActionResult("done", "unknown", OUTCOME_UNKNOWN, action_id)
        return self._result(reply, name, args, frame, action_id)

    def _result(self, reply, name, args, frame, action_id):
        result = ActionResult(
            reply.get("status", "done"), reply.get("confirm", "unknown"),
            _bridge_reason(reply.get("reason")), action_id,
            _spent(reply.get("spent")), sanitize_public(reply.get("detail")),
        )
        _attach_attempt(result, {"act": name, **args}, frame)
        if _in_flight(result):
            result.reason = PENDING
        # These effects must be checked against the actual public transition.
        if result.status == "done" and result.confirm == "applied" \
                and _needs_observation(name) and not _has_submitted_target(result):
            result.confirm = "unknown"
        return result

    def _status(self, action_id):
        """Recorded action_status reply for `action_id`, or None."""
        query = getattr(self.client, "action_status", None)
        if query is None:
            return None
        try:
            reply = query(action_id)
        except BridgeError:
            return None
        if not isinstance(reply, dict) or reply.get("action_id", action_id) != action_id:
            return None
        if reply.get("confirm") in ("applied", "not_applied", "unknown") \
                or reply.get("status") == "rejected":
            return reply
        return None

    def confirm(self, attempt, frame):
        # ISSUE-09: a native terminal outcome (outcome_unknown / cost_changed) is final. Local phase
        # or coin heuristics must never upgrade it to "applied", so it is returned untouched.
        if isinstance(attempt, ActionResult) and (
                attempt.reason in (OUTCOME_UNKNOWN, COST_CHANGED)
                or (attempt._settled and attempt.confirm != "applied")):
            return attempt.confirm
        if (isinstance(attempt, ActionResult) and attempt._settled
                and attempt.confirm == "applied" and attempt.action_id
                and _obj(attempt.detail).get("next_ready") is False):
            # ISSUE-09: the business effect is confirmed but the bridge still holds the interaction
            # latch. Keep refreshing the recorded detail until the old UI is really gone.
            reply = self._status(attempt.action_id)
            if reply is not None:
                attempt.spent = max(attempt.spent or 0, _spent(reply.get("spent")))
                if reply.get("detail") is not None:
                    attempt.detail = sanitize_public(reply.get("detail"))
            if _obj(attempt.detail).get("next_ready") is False:
                return "applied"
        if (isinstance(attempt, ActionResult) and attempt.status == "done"
                and attempt.action_id and attempt.confirm == "unknown"
                and not attempt._settled and attempt._action is not None):
            reply = self._status(attempt.action_id)
            if reply is not None and reply.get("confirm") in ("applied", "not_applied", "unknown"):
                attempt.spent = max(attempt.spent or 0, _spent(reply.get("spent")))
                attempt.reason = _bridge_reason(reply.get("reason"))
                if reply.get("detail") is not None:
                    attempt.detail = sanitize_public(reply.get("detail"))
                if reply["confirm"] == "unknown":
                    # ISSUE-09: a terminal "unknown" never falls back to _confirm_attempt; a merely
                    # pending reply still leaves the local evidence path open.
                    if reply.get("reason") in ("outcome_unknown", "cost_changed") \
                            or _obj(reply.get("detail")).get("terminal") is True:
                        attempt._settled = True
                        attempt.confirm = "unknown"
                        attempt.reason = _bridge_reason(reply.get("reason")) or OUTCOME_UNKNOWN
                        return "unknown"
                else:
                    if reply["confirm"] == "applied" and attempt._action["act"] == "select_glass" \
                            and (not _has_submitted_target(attempt)
                                 or _obj(reply.get("detail")).get("business_applied") is False):
                        # The native "applied" for a glass pick is only trusted when the submitted
                        # slot is the one the request named; otherwise verify the real event.
                        return _confirm_attempt(attempt, frame)
                    attempt._settled = True
                    outcome = reply["confirm"]
                    if outcome == "applied" and attempt._action["act"] == "accept_trick":
                        # Accepting never costs coins: a charge means 更改 was pressed.
                        outcome = _confirm_accept(attempt._before.state, _state(frame), attempt.spent)
                        if outcome == "unknown":
                            outcome = "applied"
                    if outcome == "applied":
                        _sync_spent(attempt, frame)
                    attempt.confirm = outcome
                    return outcome
        if isinstance(attempt, ActionResult) and attempt._settled:
            return attempt.confirm
        outcome = _confirm_attempt(attempt, frame)
        if outcome == "applied" and isinstance(attempt, ActionResult):
            _sync_spent(attempt, frame)
        return outcome

    def close(self):
        self.client.close()


def _spent(value):
    return value if _index(value) else 0


def _in_flight(result):
    """The DLL accepted the action but its GameThread task has not settled yet."""
    if result.status != "done" or result.confirm != "unknown":
        return False
    if result.reason in (None, PENDING):
        return True
    return result.reason == OUTCOME_UNKNOWN and bool(_obj(result.detail).get("calls_started"))


_PAID = frozenset(("reroll_board", "change_trick", "dismiss_modal", "play_card"))


def _sync_spent(attempt, frame):
    """Fill a missing charge from the confirmed coin drop of a paid action."""
    if attempt.spent or attempt._before is None or _obj(attempt._action).get("act") not in _PAID:
        return
    old, new = _coins(attempt._before.state), _coins(_state(frame))
    if None not in (old, new) and new < old:
        attempt.spent = old - new


def _bridge_reason(code):
    if not isinstance(code, str):
        return None
    reason = code.lower().removeprefix("err_")
    return {
        "timeout": PHASE_TIMEOUT, "disconnected": BRIDGE_DISCONNECTED,
        "closed": BRIDGE_DISCONNECTED, "proto": "proto_error",
    }.get(reason, reason)


def _selectable_glass(state, slot, *, require_allowed):
    if not _index(slot):
        return False
    allowed = state.get("allowed")
    if isinstance(allowed, list):
        if slot not in allowed:
            return False
    elif require_allowed:
        return False
    glasses = state.get("glasses")
    return not isinstance(glasses, list) or any(
        _obj(glass).get("slot") == slot and glass.get("destroyed") is not True
        for glass in glasses
    )


def _prepare_discard(name, action, state, args):
    discard = _obj(state.get("discard"))
    if discard.get("selection_known") is False:
        return FOCUS_UNKNOWN
    eligible, selected = discard.get("eligible"), discard.get("selected")
    need = discard.get("required")
    if name == "confirm_discard":
        # ISSUE-06: a definite CanConfirm()==false is final; an undecidable verdict waits instead
        # of being guessed from the selected count.
        if discard.get("can_confirm") is False:
            return TARGET_NOT_SELECTABLE
        if discard.get("can_confirm") is not True:
            return FOCUS_UNKNOWN
        if (_index(need) and need > 0 and isinstance(selected, list) and len(selected) == need):
            return None
        return TARGET_NOT_SELECTABLE
    requested = _discard_indices(action)
    if eligible is None:
        # ISSUE-06: the candidate list is unreadable, so no card can be proven selectable.
        return FOCUS_UNKNOWN
    if (requested is None or not isinstance(eligible, list) or not isinstance(selected, list)
            or not _index(need) or len(selected) + len(requested) > need
            or any(idx not in eligible or idx in selected for idx in requested)):
        return TARGET_NOT_SELECTABLE
    key = "idxs" if "idxs" in action else "idx"
    args[key] = requested if key == "idxs" else requested[0]
    return None


def _modal_id(modal):
    return modal.get("id") or modal.get("modal_id")


def _prepare_modal(action, modal, args):
    if not modal:
        return args, None, WRONG_PHASE
    modal_id = _modal_id(modal)
    if action.get("modal_id", modal_id) != modal_id:
        return args, None, STALE_SNAPSHOT
    if modal_id is not None:
        args["modal_id"] = modal_id
    # Reject inconsistent flags before any RPC is sent.
    if not can_dismiss_modal(modal):
        return args, None, TARGET_NOT_SELECTABLE
    options = modal.get("options")
    option_id = args.get("option", action.get("option"))
    if option_id is None and isinstance(options, list) and len(options) == 1:
        only = _option_id(options[0])
        if only in ("close", "dismiss"):
            option_id = only
    if option_id is None:
        # Native close-only modals (e.g. WB_TutorialDialog_C::Confirm) use a no-argument binding and
        # must be explicitly marked dismissable; the kind alone never overrides the capability flag.
        if options or modal.get("dismissable") is not True:
            return args, None, TARGET_NOT_SELECTABLE
        return args, None, None
    if not isinstance(option_id, str) and not _index(option_id):
        return args, None, TARGET_NOT_SELECTABLE
    for option in options or []:
        if _option_id(option) == option_id:
            args["option"] = option_id
            # An unpriced option ID does not establish a free dismissal.
            return args, _obj(option), None
    return args, None, TARGET_NOT_SELECTABLE


def _attach_attempt(result, action, frame):
    result._action = deepcopy(action)
    result._before = deepcopy(frame if isinstance(frame, SnapshotFrame)
                              else SnapshotFrame(_state(frame), {}))
    return result


def _needs_observation(name):
    return name in ("confirm_board", "accept_trick", "discard", "confirm_discard", "select_glass")


def _has_submitted_target(attempt):
    action = attempt._action
    if action["act"] != "select_glass":
        return False
    slot = action.get("slot")
    submitted = _obj(attempt.detail).get("submitted_slot")
    return _index(slot) and _index(submitted) and submitted == slot


def _confirm_attempt(attempt, frame):
    if not isinstance(attempt, ActionResult):
        return "unknown"
    # ISSUE-09: a native terminal outcome is never re-derived from the picture.
    if attempt.reason in (OUTCOME_UNKNOWN, COST_CHANGED):
        return "unknown"
    if attempt.status != "done" or attempt._before is None:
        return attempt.confirm
    before, after = attempt._before.state, _state(frame)
    if not after or after.get("input_locked") is True:
        return "unknown"
    context = frame.context if isinstance(frame, SnapshotFrame) else {}
    old_context = attempt._before.context
    if any(old_context.get(key) is not None and old_context[key] != context.get(key)
           for key in ("bridge_epoch", "match_id")):
        return "unknown"
    # An uncertain write must remain uncertain without action-specific evidence.
    action = attempt._action
    name = action["act"]
    if name == "accept_trick":
        return _confirm_accept(before, after, attempt.spent)
    if name in ("discard", "confirm_discard"):
        return _confirm_discard(action, before, after)
    if old_context and name == "select_glass":
        return _confirm_target(attempt, context, after)
    if attempt.confirm != "unknown":
        return attempt.confirm
    # ISSUE-09: these three only complete by entering a documented successor phase of the phase they
    # were submitted in. "other" (or an unreadable phase) is never treated as success.
    if name == "confirm_board":
        return _entered(before, after, "play_board", _BOARD_SUCCESSORS)
    if name == "skip_trick":
        return _entered(before, after, "select_trick", _SKIP_SUCCESSORS)
    if name == "coin_flip":
        return _entered(before, after, "coin_flip", _COIN_SUCCESSORS)
    if old_context and name == "dismiss_modal":
        return ("applied" if _modal_id(_obj(before.get("modal"))) !=
                _modal_id(_obj(after.get("modal"))) else "not_applied")
    legacy = {"reroll_board": "change_menu", "play_card": "card", "select_glass": "glass"}
    return confirm({"act": legacy.get(name, name)}, before, after)


def _confirm_accept(before, after, spent):
    old_coins, new_coins = _coins(before), _coins(after)
    if spent > 0 or (None not in (old_coins, new_coins) and new_coins < old_coins):
        return "not_applied"
    offered = _prompt_trick(before)
    next_offer = _prompt_trick(after)
    if offered is not None and next_offer is not None and next_offer != offered:
        return "not_applied"
    if offered is not None and _fam_trick(after) == offered and _fam_trick(before) != offered:
        return "applied"
    return _left_phase(before, after, "suggest_rules")


def _confirm_discard(action, before, after):
    old_len, new_len = _hand_len(before), _hand_len(after)
    if (before.get("phase") == "discard" and after.get("phase") not in (None, "discard")
            and after.get("discard") is None and None not in (old_len, new_len)
            and new_len < old_len):
        return "applied"
    if action["act"] == "discard":
        requested = _discard_indices(action)
        previous = _obj(before.get("discard")).get("selected")
        current = _obj(after.get("discard")).get("selected")
        if requested and isinstance(previous, list) and isinstance(current, list):
            if set(requested) <= set(current) and set(current) != set(previous):
                return "applied"
    return "unknown" if after.get("phase") is None else "not_applied"


def _confirm_target(attempt, context, after):
    action, old_context = attempt._action, attempt._before.context
    slot = action.get("slot")
    if attempt.confirm == "applied" and _has_submitted_target(attempt):
        return "applied"
    for event in after.get("drink_events") or []:
        event_action = event.get("action_id")
        if (event.get("slot") != slot or event.get("deal_id") != old_context.get("deal_id")
                or event.get("match_id", old_context.get("match_id")) != old_context.get("match_id")):
            continue
        if event_action is not None and event_action == attempt.action_id \
                and event.get("actor") in (None, "me", "player"):
            return "applied"
        # Some bridge builds publish consumption without an action ID.
        event_id, cursor = event.get("event_id"), old_context.get("last_event_id")
        if (event_action is None and event.get("actor") in ("me", "player")
                and _index(event_id) and _index(cursor) and event_id > cursor):
            return "applied"
    return "unknown" if context.get("event_gap") or after.get("phase") is None else "not_applied"


_NAV_KEYS = frozenset(("left", "right", "up", "down", "a", "d", "w", "s", "tab"))
_EXTERNAL_NAMES = {
    "reroll_board": "change_menu", "play_card": "card", "select_glass": "glass",
    "confirm_board": "skip", "accept_trick": "skip", "skip_trick": "skip",
}
_EXTERNAL_REASON = {
    "bad_action": UNSUPPORTED_ACTION, "bad_field": TARGET_NOT_SELECTABLE,
    "not_in_game": WRONG_PHASE, "illegal_phase": WRONG_PHASE,
    "no_snapshot": STALE_SNAPSHOT, "not_foreground": FOCUS_UNKNOWN,
    "focus_not_reached": FOCUS_UNKNOWN, "menu_locked": INPUT_LOCKED,
    "target_not_reached": TARGET_NOT_SELECTABLE, "unknown_button": UNBOUND_ACTION,
    "not_implemented": UNSUPPORTED_ACTION, "recheck": NO_UI_CHANGE,
}


def _external_target(action, state):
    name = action["act"]
    phase = state.get("phase")
    if name == "skip":
        return _SKIP.get(phase)
    if name == "pointer":
        return _choice_target(phase, action.get("name"))
    if name == "choose":
        option = _choice(action, _obj(state.get("prompt")).get("options"))
        return _choice_target(phase, _option_id(option))
    return _ALIASES.get(name, name)


def _focused_target(state):
    phase = state.get("phase")
    focus = _obj(state.get("focus"))
    if focus.get("group") != _FOCUS_GROUP.get(phase):
        return None
    option = focus.get("target")
    if _index(option):
        option = _option_id(_choice({"idx": option}, _obj(state.get("prompt")).get("options")))
    return _choice_target(phase, option)


def _external_fee(action, state, allow_spend):
    phase = state.get("phase")
    name = action["act"]
    target = _external_target(action, state)
    quote = None
    if target in PRICE_FIELDS:
        quote = _obj(state.get(PRICE_FIELDS[target]))
    elif name == "card":
        card = _card_at(state, action["idx"])
        if card is not None and "cost" in card:
            quote = card
    elif name == "choose":
        option = _choice(action, _obj(state.get("prompt")).get("options"))
        if target is None and phase in _FOCUS_GROUP:
            return None, TARGET_NOT_SELECTABLE
        if target is None and _option_id(option) in ("change", "change_trick", "change_menu",
                                                     "reroll_board"):
            return None, WRONG_PHASE
        if isinstance(option, dict):
            quote = option
    elif name == "pointer" and target is None:
        if phase in _FOCUS_GROUP or action["name"] in ("change", "accept"):
            return None, TARGET_NOT_SELECTABLE
    elif name == "key" and phase in _FOCUS_GROUP:
        keys = action.get("keys") or [action.get("key")]
        if len(keys) == 1 and keys[0] not in _NAV_KEYS:
            focused = _focused_target(state)
            if focused is None:
                return None, FOCUS_UNKNOWN
            if focused in PRICE_FIELDS:
                quote = _obj(state.get(PRICE_FIELDS[focused]))
                target = focused
    if quote is None:
        return None, None
    reason = _fee_reason(quote, action, state, allow_spend, require_button=target in PRICE_FIELDS)
    if name == "choose" and target in PRICE_FIELDS:
        option = _choice(action, _obj(state.get("prompt")).get("options"))
        if isinstance(option, dict):
            if option.get("enabled") is False:
                reason = BUTTON_DISABLED
            elif option.get("cost", quote.get("cost")) != quote.get("cost"):
                reason = COST_CHANGED
    return quote.get("cost"), reason


class _ExternalReader:
    def __init__(self, read, before, allow_spend, *, live=True):
        self.read = read
        self.before = before
        self.allow_spend = allow_spend
        self.live = live
        self.reason = None

    def __call__(self):
        return self.read()

    def guard(self, action, state, key):
        name = action["act"]
        if name == "wait":
            return None
        phase = state.get("phase")
        old_phase = self.before.get("phase")
        if old_phase != phase:
            return WRONG_PHASE
        old_target = _external_target(action, self.before)
        target = _external_target(action, state)
        if target != old_target:
            return STALE_SNAPSHOT
        if name == "choose":
            previous = _choice(action, _obj(self.before.get("prompt")).get("options"))
            current = _choice(action, _obj(state.get("prompt")).get("options"))
            if _option_id(previous) != _option_id(current):
                return STALE_SNAPSHOT
        old_cost, _ = _external_fee(action, self.before, self.allow_spend)
        cost, _ = _external_fee(action, state, self.allow_spend)
        if old_cost != cost:
            return COST_CHANGED
        if key is None or key in _NAV_KEYS or phase not in _FOCUS_GROUP:
            return None
        focused = _focused_target(state)
        if name == "key":
            if focused is None:
                return FOCUS_UNKNOWN
            if focused in PRICE_FIELDS:
                # Raw navigation has no explicit paid target. A named
                # action can be authorized against its current quote.
                return SPEND_NOT_ALLOWED
            return None
        return None if focused is not None and focused == target else FOCUS_UNKNOWN


class ExternalExecutor(ActionExecutor):
    def __init__(self, layout=None, *, allow_spend=False):
        self.layout = layout
        self.allow_spend = allow_spend

    def _legacy_action(self, action, frame):
        name = _obj(action).get("act")
        if not isinstance(name, str):
            return None, UNSUPPORTED_ACTION
        if name in _EXTERNAL_NAMES:
            if _state(frame).get("phase") != _PHASE[name]:
                return None, WRONG_PHASE
            return {**action, "act": _EXTERNAL_NAMES[name]}, None
        if name not in LEGAL:
            return None, UNSUPPORTED_ACTION
        return action, None

    def check(self, action, frame):
        frame = frame() if callable(frame) else frame
        action, reason = self._legacy_action(action, frame)
        if reason is None:
            reason = _check_external(action, _state(frame), allow_spend=self.allow_spend)
        return _EXTERNAL_REASON.get(reason, reason)

    def execute(self, action, frame):
        # A live reader can supply fresh frames for each keyboard or mouse step.
        read = frame if callable(frame) else lambda: frame
        before = deepcopy(read())
        legacy, reason = self._legacy_action(action, before)
        if reason is not None:
            return _reject(reason)
        status, reason = _run_external(legacy, lambda: _state(read()), self.layout,
                                       allow_spend=self.allow_spend, before=_state(before),
                                       live=callable(frame))
        if status != "done":
            return _reject(_EXTERNAL_REASON.get(reason, reason) or UNSUPPORTED_ACTION,
                           status=status)
        if legacy["act"] == "wait":
            return ActionResult("done", "applied")
        name = _external_target(legacy, _state(before)) or legacy["act"]
        return _attach_attempt(ActionResult("done", "unknown"), {**legacy, "act": name}, before)

    def close(self):
        input_mod.Keyboard.release_all()
