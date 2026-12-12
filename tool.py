# -*- coding: utf-8 -*-
"""Observe and control PUKEY through the DLL bridge or external keyboard backend."""

import argparse
import json
import sys
import time

from . import actions, injector, input as input_mod
from .bridge import BridgeClient, BridgeError
from .locate import locate, refresh_instances
from .mem import GameMemory, MemError, PROCESS_NAME, find_pid
from .policy_rules import RulesPolicy, modal_dismissal
from .state import (DllSnapshotBuilder, FORBIDDEN_KEYS, Ledger, SnapshotBuilder,
                    SnapshotFrame, sanitize_public)

CONTROLS_HINT = {
    "move": ["left", "right", "up", "down", "a", "d", "w", "s"],
    "confirm": ["enter", "space"],
    "tab_or_page": ["q", "e", "tab"],
    "back_or_menu": ["esc"],
    "notes": (
        "Glass select uses left/right (wrap-around) + enter; "
        "UMG menus use UINavigation (arrows/WASD + enter/space + q/e + esc)."
    ),
}

MAX_SETTLE_WAIT = 20.0
DEFAULT_CONFIRM_WAIT = 5.0
# The board confirm and glass pick animate for several seconds before settling.
SLOW_CONFIRM_WAIT = 15.0
SLOW_CONFIRM_ACTIONS = frozenset(("confirm_board", "select_glass"))


def confirm_wait(attempt, timeout):
    """Soft confirmation timeout for `attempt`, widened for slow DLL actions."""
    name = (getattr(attempt, "_action", None) or {}).get("act")
    return max(timeout, SLOW_CONFIRM_WAIT) if name in SLOW_CONFIRM_ACTIONS else timeout


def state_diff(before, after):
    """Compact {field: {before, after}} diff between two STATE snapshots."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {}
    diff = {}
    keys = sorted(set(before) | set(after))
    for k in keys:
        bv, av = before.get(k), after.get(k)
        if bv != av:
            if isinstance(bv, dict) and isinstance(av, dict):
                sub = {}
                for sk in sorted(set(bv) | set(av)):
                    if bv.get(sk) != av.get(sk):
                        sub[sk] = {"before": bv.get(sk), "after": av.get(sk)}
                if sub:
                    diff[k] = sub
            else:
                diff[k] = {"before": bv, "after": av}
    return diff


def legal_actions_for(snap):
    """List of ACTION names currently permitted in `snap`'s phase."""
    if not isinstance(snap, dict):
        return []
    phase = snap.get("phase")
    out = []
    for act, phases in sorted(actions.LEGAL.items()):
        if phases is None:
            out.append(act)
        elif act == "choose" and isinstance(snap.get("prompt"), dict):
            out.append(act)
        elif phase in phases:
            out.append(act)
    if phase == "discard":
        out.extend(actions.SEMANTIC_ACTIONS["discard"])
    return out


ACTION_INDEX = {"play_card": "idx", "card": "idx", "discard": "idx",
                "select_glass": "slot", "glass": "slot", "choose": "idx"}


def _candidate(name, quote, allow_spend, **args):
    action = {"act": name, **args}
    cost = quote.get("cost")
    if allow_spend and type(cost) is int and cost > 0:
        action.update(allow_spend=True, max_cost=cost)
    return action


def _dll_candidates(state, allow_spend):
    modal = state.get("modal") or {}
    if modal.get("blocking") is True:
        close = {"act": "dismiss_modal"}
        yield close
        for option in modal.get("options") or []:
            if isinstance(option, dict):
                yield _candidate("dismiss_modal", option, allow_spend, option=option.get("id"))
        return
    if state.get("in_game") is not True:
        return
    for name in actions.SEMANTIC_ACTIONS.get(state.get("phase"), ()):
        if name == "play_card":
            for card in state.get("hand") or []:
                yield _candidate(name, card, allow_spend, idx=card.get("idx"))
        elif name == "discard":
            for idx in (state.get("discard") or {}).get("eligible") or []:
                yield {"act": name, "idx": idx}
        elif name == "select_glass":
            for slot in state.get("allowed") or []:
                yield {"act": name, "slot": slot}
        else:
            quote = state.get(actions.PRICE_FIELDS.get(name)) or {}
            yield _candidate(name, quote, allow_spend)


def connect_bridge(pid, *, mode, allow_spend, auto_inject, dll_path, timeout):
    try:
        target = injector.resolve_target(pid)
    except injector.InjectorError as exc:
        code, _, detail = str(exc).partition(":")
        raise BridgeError(code, detail.strip()) from exc
    deadline = time.monotonic() + max(0.0, timeout)
    if auto_inject:
        status = injector.ensure_loaded(target, dll_path, mode=mode, timeout=timeout)
        if not status.handshake_ok:
            code, _, detail = (status.error or "handshake_failed").partition(":")
            raise BridgeError(code, detail.strip())
    return BridgeClient.connect(target.pid, mode=mode, allow_spend=allow_spend,
                                timeout=max(0.0, deadline - time.monotonic()))


def input_locked(state):
    return state.get("input_locked") is True or state.get("menu_locked") is True


def _redact_rng(value):
    """Remove RNG fields that some dev builds add to diagnostic payloads."""
    if isinstance(value, list):
        return [_redact_rng(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_rng(item) for key, item in value.items()
                if key.casefold().replace("_", "") not in ("rng", "rngstate")}
    return value


_DEV_KEEP = frozenset(("ptr",))
_FAIR_ONLY = frozenset(key.casefold() for key in FORBIDDEN_KEYS) - _DEV_KEEP


def _dev_public(value):
    """Drop fair-play secrets (DrinkDeck, PendingNextFamSkill, ...) but keep handles."""
    if isinstance(value, list):
        return [_dev_public(item) for item in value]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                continue
            folded = key.casefold()
            if folded in _FAIR_ONLY or folded.startswith(("pendingnextfamskill", "fixresult")):
                continue
            out[key] = _dev_public(item)
        return out
    return value


def confirmation_frame(frame, events):
    """Keep settlement evidence even when it first arrives during a lock."""
    if not isinstance(frame, SnapshotFrame):
        return frame
    for event in frame.state.get("drink_events") or []:
        events[event["event_id"]] = event
    return SnapshotFrame({**frame.state, "drink_events": list(events.values())},
                         frame.context, frame.meta)


class GameSession(object):
    """One connection, public ledger and action executor."""

    def __init__(self, mem=None, offsets=None, layout=None, policy=None,
                 clock=time.monotonic, sleep_fn=time.sleep, *, backend=None,
                 client=None, executor=None, builder=None, allow_spend=False, mode="play"):
        self.mem = mem
        self.offsets = offsets or {}
        self.layout = actions.load_keymap_file() if layout is None else layout
        self._default_policy = policy is None
        self.policy = policy if policy is not None else RulesPolicy(allow_spend=allow_spend)
        self.clock = clock
        self.sleep = sleep_fn
        self.ledger = Ledger()
        self._backend = backend
        self.mode = mode
        self.allow_spend = allow_spend
        self.client = client
        self.builder = builder
        self.executor = executor
        if self.builder is None:
            if self.backend == "dll" and client is not None:
                self.builder = DllSnapshotBuilder(client)
            elif self.backend == "external" and mem is not None:
                self.builder = SnapshotBuilder(mem, self.offsets)
        if self.executor is None and self.backend == "dll" and client is not None:
            self.executor = actions.DllExecutor(client, allow_spend=allow_spend)
        self._prev_snap = None
        self._owns_mem = False
        self._last_refresh = 0.0
        # ISSUE-12: a dev trace owns server-side session state, so the REPL must
        # keep the pipe open while one is running; ordinary play mode releases
        # the connection after every command.
        self._trace_active = False

    @property
    def backend(self):
        if self._backend is not None:
            return self._backend
        if self.mem is not None or (self.client is None and self.builder is not None
                                    and not hasattr(self.builder, "snapshot_frame")):
            return "external"
        return "dll"

    def _external_executor(self):
        if self.executor is None:
            self.executor = actions.ExternalExecutor(self.layout, allow_spend=self.allow_spend)
        return self.executor

    def _decide(self, state):
        if isinstance(self.policy, RulesPolicy):
            return self.policy.decide(state, semantic=self.backend == "dll", allow_spend=self.allow_spend)
        return self.policy.decide(state)

    def refresh(self):
        """Re-scan live level instances (e.g. after entering a match or new round)."""
        if self.backend != "external" or self.mem is None or not self.offsets.get("classes"):
            return False
        self.offsets = refresh_instances(self.mem, self.offsets)
        self.builder = SnapshotBuilder(self.mem, self.offsets)
        self._last_refresh = self.clock()
        return True

    def attach(self, pid=None, *, backend=None, mode=None, allow_spend=None,
               auto_inject=True, dll_path=None, timeout=10.0):
        """Attach the requested backend. Bridge startup errors retain their codes."""
        backend = self.backend if backend is None else backend
        mode = self.mode if mode is None else mode
        allow_spend = self.allow_spend if allow_spend is None else allow_spend
        if backend not in ("dll", "external"):
            raise ValueError("unknown backend: %s" % backend)
        if mode not in ("play", "dev"):
            raise ValueError("unknown bridge mode: %s" % mode)
        self.close()
        if backend == "dll":
            self.client = connect_bridge(pid, mode=mode, allow_spend=allow_spend,
                                         auto_inject=auto_inject, dll_path=dll_path, timeout=timeout)
            self.builder = DllSnapshotBuilder(self.client)
            self.executor = actions.DllExecutor(self.client, allow_spend=allow_spend)
        else:
            if pid is None and find_pid() is None:
                raise MemError("game process %s is not running" % PROCESS_NAME)
            mem = GameMemory().attach(pid)
            try:
                offsets = locate(mem)
                if not offsets.get("classes"):
                    raise MemError("locate failed: name pool or classes not found")
                self.builder = SnapshotBuilder(mem, offsets)
            except Exception:
                mem.detach()
                raise
            self.mem, self.offsets = mem, offsets
            self._owns_mem = True
            input_mod.GAME_PID = mem.pid
            self.executor = actions.ExternalExecutor(self.layout, allow_spend=allow_spend)
        self._backend, self.mode, self.allow_spend = backend, mode, allow_spend
        if self._default_policy and isinstance(self.policy, RulesPolicy):
            self.policy.allow_spend = allow_spend
        self.ledger = Ledger()
        self._prev_snap = None
        self._last_refresh = self.clock()
        return self

    def close(self):
        executor, client = self.executor, self.client
        self.executor = self.client = None
        self._trace_active = False
        try:
            close_executor = getattr(executor, "close", None)
            if close_executor is not None:
                close_executor()
        finally:
            if client is not None and not isinstance(executor, actions.DllExecutor):
                client.close()
            if self._owns_mem:
                self.mem.detach()
                self.mem = None
                self._owns_mem = False

    def release_connection(self):
        """Drop an idle DLL pipe but keep the injected module loaded.

        ISSUE-12: the REPL calls this before blocking on stdin so an idle
        session cannot hold the single pipe instance and stall a second
        ``status`` / ``observe`` / ``act`` client.  This only closes the
        transport (``BridgeClient.release_connection``); it never calls
        ``shutdown`` / ``unload_owned``.  The next command reopens the pipe and
        replays the ``hello`` handshake automatically.  A live dev trace owns
        server-side state and is deliberately kept connected.
        """
        if self.backend != "dll" or self.client is None or self._trace_active:
            return False
        return self.client.release_connection()

    def _frame(self):
        return self.builder.snapshot_frame(self.ledger)

    def _raw_snapshot(self):
        if self.backend == "dll":
            return self._frame().state
        snap = self.builder.snapshot(self.ledger)
        changed = self._update_ledger(snap)
        if changed:
            if hasattr(self.builder, "refresh_glasses"):
                self.builder.refresh_glasses(snap, self.ledger)
            elif isinstance(snap, dict) and isinstance(snap.get("glasses"), list):
                for g in snap["glasses"]:
                    if isinstance(g, dict) and isinstance(g.get("slot"), int):
                        k = self.ledger.get(g["slot"])
                        g["deg"] = None if k is None else k["deg"]
                        g["deg_source"] = None if k is None else k["source"]
        return snap

    def _update_ledger(self, snap):
        """Sync ledger with shuffles and newly revealed/updated glasses.
        Returns True if the ledger changed (so snap['glasses'] should refresh)."""
        prev = self._prev_snap
        self._prev_snap = snap
        shuffled = False
        if prev is not None:
            pt, ct = prev.get("turn"), snap.get("turn")
            pr, cr = prev.get("round"), snap.get("round")
            pp, cp = prev.get("phase"), snap.get("phase")
            if pt is not None and ct is not None and pt != ct:
                shuffled = True
            elif pr is not None and cr is not None and pr != cr:
                shuffled = True
            elif pp == "play_board" and cp in ("select_trick", "select_glass"):
                shuffled = True
            elif pt is None and ct is None and prev.get("menu") != snap.get("menu"):
                # Fallback only when turn counter is unavailable (e.g. unit mocks)
                shuffled = True
        if shuffled:
            self.ledger.on_shuffle(snap.get("menu"))
            return True
        if snap.get("menu") is not None and snap.get("menu") != self.ledger.menu:
            self.ledger.set_menu(snap.get("menu"))
        revealed = self.builder.revealed_degrees() if hasattr(self.builder, "revealed_degrees") else None
        changed = False
        if revealed:
            for slot, deg in revealed:
                cur = self.ledger.get(slot)
                if cur is None or cur.get("deg") != deg:
                    self.ledger.on_check(slot, deg)
                    changed = True
        return changed

    def _observe_frame(self, frame):
        state = frame.state
        legal = sorted({action["act"] for action in _dll_candidates(state, self.allow_spend)
                        if self.executor.check(action, frame) is None})
        suggested = self._decide(state)
        if suggested is not None and self.executor.check(suggested, frame) is not None:
            suggested = None
        return {"state": state, "context": frame.context, "meta": {
            **(frame.meta or {}), "legal_actions": legal, "suggested_action": suggested,
        }}

    def _observe_external(self, snap):
        """Build state+meta from exactly this external snapshot.

        ISSUE-13: ``observe`` and ``wait_ready`` share this so a returned
        ``meta`` always describes the returned ``state``; no second
        ``_raw_snapshot()`` may be read after the wait completes.
        """
        tags = self.builder.active_tags() if hasattr(self.builder, "active_tags") else None
        cam = self.builder.camera_mode() if hasattr(self.builder, "camera_mode") else None
        return {
            "state": snap,
            "meta": {
                "foreground": input_mod.foreground_is_game(),
                "camera_mode": cam,
                "active_tags": tags,
                "available_keys": sorted(input_mod.GAME_KEYS),
                "legal_actions": legal_actions_for(snap),
                "suggested_action": self._decide(snap),
                "controls": CONTROLS_HINT,
            },
        }

    def observe(self):
        """Return fair-play state snapshot plus exploration metadata."""
        if self.backend == "dll":
            return self._observe_frame(self._frame())
        snap = self._raw_snapshot()
        # If match-scoped instances are missing or stale (e.g. started in lobby,
        # stale empty board after reload, or missing roles), throttle-refresh.
        needs_refresh = (
            snap.get("in_game") is None
            or snap.get("in_game") is False
            or (snap.get("in_game") is True and snap.get("me", {}).get("alcohol") is None)
        )
        if (self.mem is not None and self.offsets.get("classes")
                and needs_refresh
                and self.clock() - self._last_refresh >= 5.0):
            self.refresh()
            snap = self._raw_snapshot()
        return self._observe_external(snap)

    def _wait_foreground(self, wait_fg_sec):
        if input_mod.foreground_is_game():
            return True
        if wait_fg_sec <= 0:
            return False
        # SendInput lands on the focused window: take the focus back rather
        # than waiting for the player to give it.
        input_mod.focus_game()
        deadline = self.clock() + wait_fg_sec
        while self.clock() < deadline:
            if input_mod.foreground_is_game():
                self.sleep(0.25)
                return input_mod.foreground_is_game()
            self.sleep(0.1)
        return input_mod.foreground_is_game()

    def _wait_settle(self, wait_ms, wait_actionable=False, timeout=MAX_SETTLE_WAIT):
        if wait_ms > 0:
            self.sleep(wait_ms / 1000.0)
        deadline = self.clock() + timeout
        snap = self._raw_snapshot()
        while self.clock() < deadline:
            locked = input_locked(snap)
            animating = wait_actionable and snap.get("in_game") is True and snap.get("phase") == "other"
            if not locked and not animating:
                break
            self.sleep(0.15)
            snap = self._raw_snapshot()
        return snap

    def wait_ready(self, timeout=10.0):
        """Wait for a provably interactive frame, reporting the last blocker.

        ISSUE-13: both backends use ``actions.interactivity_reason`` (one shared
        fail-closed predicate) and return ``state``/``meta`` built from the very
        same frame that decided readiness. Running out of time is never success.
        """
        deadline = self.clock() + max(0.0, timeout)
        if self.backend == "dll":
            frame = self._frame()
            while True:
                reason = actions.interactivity_reason(frame.state, frame.context, backend="dll")
                if reason is None:
                    return {"ok": True, **self._observe_frame(frame)}
                remaining = deadline - self.clock()
                if remaining <= 0:
                    return {"ok": False, "reason": reason, **self._observe_frame(frame)}
                self.sleep(min(0.1, remaining))
                frame = self._frame()
        snap = self._raw_snapshot()
        while True:
            reason = actions.interactivity_reason(snap, backend="external")
            if reason is None:
                return {"ok": True, **self._observe_external(snap)}
            remaining = deadline - self.clock()
            if remaining <= 0:
                return {"ok": False, "reason": reason, **self._observe_external(snap)}
            self.sleep(min(0.1, remaining))
            snap = self._raw_snapshot()

    def wait_phase(self, phases, timeout=10.0, *, poll=0.1):
        """Wait for any requested phase using a single polling deadline."""
        targets = {phases} if isinstance(phases, str) else set(phases)
        if poll <= 0:
            raise ValueError("poll must be positive")
        start = self.clock()
        deadline = start + max(0.0, timeout)
        while True:
            state = self._raw_snapshot()
            phase = state.get("phase")
            now = self.clock()
            reached = phase in targets
            if reached or now >= deadline:
                return {"reached": reached, "phase": phase, "state": state, "elapsed": now - start}
            self.sleep(min(poll, deadline - now))

    def _diagnostic(self, method, *args, **kwargs):
        if self.backend != "dll" or self.client is None:
            return {"ok": False, "reason": actions.UNSUPPORTED_ACTION}
        return _redact_rng(sanitize_public(getattr(self.client, method)(*args, **kwargs)))

    def bridge_status(self):
        return self._diagnostic("status")

    def inspect(self, what="widgets", **kwargs):
        if self.mode == "dev" and self.backend == "dll" and self.client is not None:
            # Dev calibration feeds handles back to `inspect read`: keep ptr,
            # but still drop the fair-play blacklist.
            return _redact_rng(_dev_public(self.client.inspect(what, **kwargs)))
        return self._diagnostic("inspect", what, **kwargs)

    def trace_start(self, **kwargs):
        result = self._diagnostic("trace_start", **kwargs)
        if isinstance(result, dict) and result.get("ok", True) is not False:
            self._trace_active = True
        return result

    def trace_stop(self):
        result = self._diagnostic("trace_stop")
        if isinstance(result, dict) and result.get("ok", True) is not False:
            self._trace_active = False
        return result

    def trace_poll(self, since=0, max_events=200):
        return self._diagnostic("trace_poll", since=since, max_events=max(1, min(500, max_events)))

    def press(self, keys, wait_ms=400, wait_fg_sec=0.0, allow_out_of_game=False,
              step_ms=150):
        """Send 1..8 validated keyboard keys and return before/after diff."""
        if self.backend != "external":
            return {"ok": False, "reason": actions.UNSUPPORTED_ACTION, "sent": []}
        if isinstance(keys, str):
            keys = [keys]
        if not isinstance(keys, (list, tuple)) or not 1 <= len(keys) <= 8:
            return {"ok": False, "reason": "bad_keys", "sent": []}
        norm = [k.strip().lower() for k in keys if isinstance(k, str)]
        if len(norm) != len(keys) or any(k not in input_mod.GAME_KEYS for k in norm):
            return {"ok": False, "reason": "unknown_key", "sent": [],
                    "allowed": sorted(input_mod.GAME_KEYS)}
        if not self._wait_foreground(wait_fg_sec):
            return {"ok": False, "reason": "not_foreground", "sent": []}
        before = self._raw_snapshot()
        if not allow_out_of_game and before.get("in_game") is False:
            return {"ok": False, "reason": "not_in_game", "sent": [], "before": before}
        sent = []
        for idx, key in enumerate(norm):
            cur = self._raw_snapshot()
            if not input_mod.foreground_is_game():
                return {"ok": False, "reason": "lost_foreground", "sent": sent,
                        "before": before, "after": cur, "diff": state_diff(before, cur)}
            def read_key_state():
                state = self._raw_snapshot()
                return {**state, "in_game": True} if allow_out_of_game else state

            attempt = self._external_executor().execute({"act": "key", "keys": [key]}, read_key_state)
            if attempt.status != "done":
                return {"ok": False, "reason": attempt.reason, "sent": sent,
                        "before": before, "after": cur, "diff": state_diff(before, cur)}
            sent.append(key)
            if idx + 1 < len(norm) and step_ms > 0:
                self.sleep(step_ms / 1000.0)
        after = self._wait_settle(wait_ms)
        return {
            "ok": True,
            "reason": None,
            "sent": sent,
            "before": before,
            "after": after,
            "diff": state_diff(before, after),
        }

    def act(self, action, wait_ms=500, wait_fg_sec=0.0, confirm_timeout=DEFAULT_CONFIRM_WAIT):
        """Submit once, then observe the requested effect."""
        if not isinstance(action, dict):
            return self._action_report(actions.ActionResult("unknown_action", "not_applied", "bad_action"),
                                       action, None, None)
        if self.backend == "dll":
            return self._act_dll(action, self._frame(), wait_ms, confirm_timeout)
        if action.get("act") != "wait" and not self._wait_foreground(wait_fg_sec):
            return self._action_report(actions.ActionResult("rejected", "not_applied", "not_foreground"),
                                       action, None, None)
        return self._execute(action, self._raw_snapshot(), wait_ms, confirm_timeout, self._external_executor())

    def _act_dll(self, action, frame, wait_ms, confirm_timeout):
        return self._execute(action, frame, wait_ms, confirm_timeout, self.executor)

    @staticmethod
    def _action_report(attempt, action, before, after):
        # ISSUE-09: only a business-confirmed action is a success. `confirm` of "unknown" (the native
        # terminal outcome_unknown/cost_changed) or "not_applied" is strictly not ok.
        return {**attempt.to_dict(),
                "ok": attempt.status == "done" and attempt.confirm == "applied",
                "action": action, "before": before, "after": after,
                "diff": state_diff(before, after)}

    def _execute(self, action, before_frame, wait_ms, confirm_timeout, executor):
        dll = self.backend == "dll"
        before = before_frame.state if dll else before_frame
        reason = executor.check(action, before_frame)
        if dll and reason is None and action.get("act") not in ("wait", "dismiss_modal"):
            if before.get("in_game") is not True:
                reason = actions.WRONG_PHASE
        if reason is not None:
            attempt = actions.ActionResult("rejected", "not_applied", reason, action.get("action_id"))
            return self._action_report(attempt, action, before, before)

        attempt = executor.execute(action, before_frame if dll else self._raw_snapshot)
        if attempt.reason == actions.OUTCOME_UNKNOWN:
            return self._action_report(attempt, action, before, before)
        if attempt.status != "done":
            after = before if dll else self._raw_snapshot()
            return self._action_report(attempt, action, before, after)
        if wait_ms > 0:
            self.sleep(wait_ms / 1000.0)
        read = self._frame if dll else self._raw_snapshot
        start = last = self.clock()
        unlocked = 0.0
        events = {}
        after = before
        soft_timeout = confirm_wait(attempt, max(confirm_timeout, 0.0)) if dll \
            else max(confirm_timeout, 0.0)
        try:
            while True:
                current = read()
                after = current.state if dll else current
                if dll and any(current.context.get(key) != before_frame.context.get(key)
                               for key in ("bridge_epoch", "match_id")):
                    attempt.confirm, attempt.reason = "unknown", actions.OUTCOME_UNKNOWN
                    break
                evidence = confirmation_frame(current, events)
                locked = input_locked(after)
                # DLL: action_status may settle the attempt even while animating.
                conf = "unknown" if locked and not dll else executor.confirm(attempt, evidence)
                if locked and conf != "applied":
                    conf = "unknown" if not getattr(attempt, "_settled", False) else conf
                now = self.clock()
                if not locked:
                    unlocked += now - last
                last = now
                settled = getattr(attempt, "_settled", False)
                if conf == "applied":
                    # ISSUE-09: "applied" only means the business effect landed. While the bridge
                    # still holds the old interaction latch (next_ready False) keep polling so the
                    # next action is not submitted into a UI that has not left yet.
                    detail = attempt.detail if isinstance(attempt.detail, dict) else {}
                    if dll and detail.get("next_ready") is False and now - start < MAX_SETTLE_WAIT:
                        self.sleep(min(0.15, MAX_SETTLE_WAIT - (now - start)))
                        continue
                    break
                if settled and conf == "unknown":
                    # ISSUE-09: a native terminal unknown keeps the bridge's reason; it is never
                    # overwritten with phase_timeout.
                    break
                if now - start >= MAX_SETTLE_WAIT:
                    break
                if conf == "not_applied" and settled:
                    break
                if not locked and unlocked >= soft_timeout:
                    break
                self.sleep(min(0.15, MAX_SETTLE_WAIT - (now - start)))
            if attempt.reason != actions.OUTCOME_UNKNOWN:
                if not dll and action.get("act") in ("glass", "select_glass") and (
                    "skill_target" not in (before.get("effects") or []) and conf in ("applied", "unknown")
                ):
                    after = self._wait_settle(0, wait_actionable=True)
                    conf = executor.confirm(attempt, after)
                attempt.confirm = conf
                if attempt.reason == actions.PENDING:
                    attempt.reason = None
                if conf != "applied":
                    attempt.reason = attempt.reason or (actions.NO_UI_CHANGE if conf == "not_applied"
                                                        else actions.PHASE_TIMEOUT)
        except BridgeError:
            attempt.confirm = "unknown"
            attempt.reason = actions.OUTCOME_UNKNOWN
        return self._action_report(attempt, action, before, after)

    def auto_step(self, wait_ms=500, wait_fg_sec=0.0):
        """Decide from the same DLL frame used to authorize submission."""
        frame = self._frame() if self.backend == "dll" else None
        snap = frame.state if frame is not None else self._raw_snapshot()
        action = self._decide(snap)
        if action is None:
            return {"ok": False, "status": "no_action", "reason": "policy_waited", "state": snap}
        if frame is not None:
            return self._act_dll(action, frame, wait_ms, DEFAULT_CONFIRM_WAIT)
        return self.act(action, wait_ms=wait_ms, wait_fg_sec=wait_fg_sec)

    def _trace_command(self, op, params):
        if op == "start":
            return self.trace_start(**params)
        if op == "stop":
            return self.trace_stop()
        if op == "poll":
            return self.trace_poll(**params)
        return {"ok": False, "reason": "unknown_trace_operation"}

    def handle_command(self, line, default_wait_fg=0.0):
        try:
            return self._handle_command(line, default_wait_fg)
        except (BridgeError, injector.InjectorError, MemError) as exc:
            return {"ok": False, "reason": getattr(exc, "code", "mem_error")}, False
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc)}, False

    def _handle_command(self, line, default_wait_fg=0.0):
        """Parse and execute one REPL line (JSON command or human shorthand).

        Returns (response_dict, should_quit).
        """
        text = (line or "").strip()
        if not text:
            return None, False
        if text.startswith("{"):
            try:
                cmd_obj = json.loads(text)
            except ValueError as exc:
                return {"ok": False, "error": "invalid_json: %s" % exc}, False
            if not isinstance(cmd_obj, dict):
                return {"ok": False, "error": "command must be a JSON object"}, False
            cmd = cmd_obj.get("cmd")
            wait_fg = float(cmd_obj.get("wait_fg", default_wait_fg))
            wait_ms = int(cmd_obj.get("wait_ms", 400))
            if cmd == "status":
                return self.bridge_status(), False
            if cmd == "inspect":
                params = {key: val for key, val in cmd_obj.items()
                          if key not in ("cmd", "wait_fg", "wait_ms")}
                return self.inspect(**params), False
            if cmd == "trace":
                return self._trace_command(cmd_obj.get("op", "poll"), cmd_obj.get("params", {})), False
            if cmd in ("wait_phase", "wait-phase"):
                return self.wait_phase(cmd_obj.get("phases", cmd_obj.get("phase", [])),
                                       timeout=float(cmd_obj.get("timeout", 10.0)),
                                       poll=float(cmd_obj.get("poll", 0.1))), False
            if cmd == "observe":
                return self.observe(), False
            if cmd in ("key", "press"):
                keys = cmd_obj.get("keys") or ([cmd_obj["key"]] if "key" in cmd_obj else [])
                return self.press(
                    keys, wait_ms=wait_ms, wait_fg_sec=wait_fg,
                    allow_out_of_game=bool(cmd_obj.get("allow_out_of_game", False)),
                ), False
            if cmd == "act":
                return self.act(cmd_obj.get("action"), wait_ms=wait_ms, wait_fg_sec=wait_fg), False
            if cmd == "auto_step":
                return self.auto_step(wait_ms=wait_ms, wait_fg_sec=wait_fg), False
            if cmd == "wait_ready":
                return self.wait_ready(timeout=float(cmd_obj.get("timeout", 10.0))), False
            if cmd == "refresh":
                self.refresh()
                return self.observe(), False
            if cmd in ("quit", "exit"):
                return {"ok": True, "bye": True}, True
            return {"ok": False, "error": "unknown cmd %r" % (cmd,)}, False

        # Human shorthand commands
        parts = text.split()
        op = parts[0].lower()
        if op in ("q", "quit", "exit"):
            return {"ok": True, "bye": True}, True
        if op in ("o", "obs", "observe", "s", "state"):
            return self.observe(), False
        if op in ("r", "refresh"):
            self.refresh()
            return self.observe(), False
        if op in ("w", "wait"):
            return self.wait_ready(), False
        if op in ("wait_phase", "wait-phase") and len(parts) > 1:
            return self.wait_phase(parts[1:]), False
        if op == "status" and len(parts) == 1:
            return self.bridge_status(), False
        if op == "inspect" and len(parts) <= 2:
            return self.inspect(*parts[1:]), False
        if op == "trace":
            fields = text.split(maxsplit=2)
            return self._trace_command(fields[1] if len(fields) >= 2 else "poll",
                                       json.loads(fields[2]) if len(fields) == 3 else {}), False
        if op in ("k", "key", "press") and len(parts) >= 2:
            return self.press(parts[1:], wait_fg_sec=default_wait_fg, allow_out_of_game=True), False
        op = "glass" if op == "g" else op
        if op in ACTION_INDEX and len(parts) == 2:
            return self.act({"act": op, ACTION_INDEX[op]: int(parts[1])},
                            wait_fg_sec=default_wait_fg), False
        if op == "dismiss_modal" and len(parts) <= 3:
            action = {"act": op, **dict(zip(("modal_id", "option"), parts[1:]))}
            if len(parts) == 1 and self.backend == "dll":
                frame = self._frame()
                action = modal_dismissal(frame.state.get("modal") or {}) or action
                return self._act_dll(action, frame, 500, DEFAULT_CONFIRM_WAIT), False
            return self.act(action, wait_fg_sec=default_wait_fg), False
        if (op in {"skip", "change_menu",
                   *(name for names in actions.SEMANTIC_ACTIONS.values() for name in names)}
                and op not in ACTION_INDEX and len(parts) == 1):
            return self.act({"act": op}, wait_fg_sec=default_wait_fg), False
        if op == "step":
            return self.auto_step(wait_fg_sec=default_wait_fg), False
        if op in ("h", "help", "?"):
            return {
                "commands": {
                    "o / observe": "print current state, tags, legal actions & rule hint",
                    "w / wait": "wait for animations/input_locked to finish & print ready state",
                    "r / refresh": "refresh live level instances (e.g. after entering a match)",
                    "k <keys...>": "wait for game foreground & press keyboard key(s), show diff",
                    "glass <slot> / card <idx>": "select a glass or play a card",
                    "discard <idx> / confirm_discard": "select or confirm discards",
                    "confirm_board / reroll_board / accept_trick / change_trick": "submit a board or rule action",
                    "skip_trick / coin_flip / dismiss_modal [id] [option]": "submit a phase or modal action",
                    "wait_phase <phase...>": "wait for one of the named phases",
                    "status / inspect [what] / trace [start|stop|poll] [JSON]": "bridge diagnostics",
                    "step": "execute one RulesPolicy suggested action",
                    "{...}": "JSON API: {cmd: observe|wait_ready|refresh|key|act|auto_step|quit}",
                    "q / quit": "exit",
                },
                "available_keys": sorted(input_mod.GAME_KEYS),
            }, False
        return {"ok": False, "error": "unrecognized command %r (type 'help')" % (text,)}, False


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False, default=str), flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pukey_ai.tool", description=__doc__)
    ap.add_argument("--backend", choices=("dll", "external"), default="dll")
    ap.add_argument("--mode", choices=("play", "dev"), default="play")
    ap.add_argument("--allow-spend", action="store_true")
    ap.add_argument("--pid", type=int, default=None)
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("observe", help="print current fair-play state and exploration metadata")

    sub.add_parser("status", help="show bridge connectivity and capabilities")
    p_inspect = sub.add_parser("inspect", help="inspect public bridge data")
    p_inspect.add_argument("what", nargs="?", default="widgets")
    p_inspect.add_argument("--params", default="{}", help="additional JSON arguments")
    p_trace = sub.add_parser("trace", help="control a bounded dev-mode trace")
    p_trace.add_argument("op", nargs="?", choices=("start", "stop", "poll"), default="poll")
    p_trace.add_argument("--params", default="{}", help="JSON arguments")
    p_wait = sub.add_parser("wait-phase", help="wait for one of the given phases")
    p_wait.add_argument("phases", nargs="+")
    p_wait.add_argument("--timeout", type=float, default=10.0)
    p_wait.add_argument("--poll", type=float, default=0.1)

    p_key = sub.add_parser("key", help="send keyboard key(s) and print before/after diff")
    p_key.add_argument("keys", nargs="+", help="one or more key names (left, right, up, down, enter, ...)")
    p_key.add_argument("--wait-fg", type=float, default=15.0,
                       help="seconds to wait for game window to become foreground (default 15)")
    p_key.add_argument("--wait-ms", type=int, default=400)
    p_key.add_argument("--any-screen", action="store_true",
                       help="allow sending keys even when in_game is False")

    p_act = sub.add_parser("act", help="execute one ACTION JSON and print confirmation + diff")
    p_act.add_argument("action_json", help='ACTION JSON, e.g. \'{"act":"glass","slot":1}\'')
    p_act.add_argument("--wait-fg", type=float, default=15.0)
    p_act.add_argument("--wait-ms", type=int, default=500)

    p_watch = sub.add_parser("watch", help="stream live state diffs as the game changes")
    p_watch.add_argument("--interval", type=float, default=0.4)

    p_repl = sub.add_parser("repl", help="persistent interactive / JSON-lines exploration session")
    p_repl.add_argument("--wait-fg", type=float, default=15.0)

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2

    session = GameSession(backend=args.backend, mode=args.mode, allow_spend=args.allow_spend)
    try:
        t0 = time.monotonic()
        session.attach(args.pid)
        if args.cmd in ("repl", "watch"):
            print("attached pid=%d in %.2fs (type 'help' or JSON cmd)" % (
                (session.client or session.mem).pid, time.monotonic() - t0), file=sys.stderr, flush=True)
    except (MemError, BridgeError, injector.InjectorError) as exc:
        print("attach failed: %s" % exc, file=sys.stderr)
        return 1

    try:
        if args.cmd in ("status", "inspect", "trace", "wait-phase"):
            if args.cmd == "status":
                out = session.bridge_status()
            elif args.cmd == "inspect":
                out = session.inspect(args.what, **json.loads(args.params))
            elif args.cmd == "trace":
                out = session._trace_command(args.op, json.loads(args.params))
            else:
                out = session.wait_phase(args.phases, args.timeout, poll=args.poll)
            _print_json(out)
            return 0 if out.get("ok", out.get("reached", True)) else 3
        if args.cmd == "observe":
            _print_json(session.observe())
            return 0
        if args.cmd == "key":
            if args.backend == "external" and not input_mod.foreground_is_game() and args.wait_fg > 0:
                print("switch to game window (waiting up to %.0fs)..." % args.wait_fg,
                      file=sys.stderr, flush=True)
            res = session.press(args.keys, wait_ms=args.wait_ms,
                                wait_fg_sec=args.wait_fg,
                                allow_out_of_game=args.any_screen)
            _print_json(res)
            return 0 if res.get("ok") else 3
        if args.cmd == "act":
            try:
                action = json.loads(args.action_json)
            except ValueError as exc:
                print("bad action JSON: %s" % exc, file=sys.stderr)
                return 2
            if args.backend == "external" and not input_mod.foreground_is_game() and args.wait_fg > 0:
                print("switch to game window (waiting up to %.0fs)..." % args.wait_fg,
                      file=sys.stderr, flush=True)
            res = session.act(action, wait_ms=args.wait_ms, wait_fg_sec=args.wait_fg)
            _print_json(res)
            # ISSUE-09: a confirmed business effect is required for success; confirm=unknown (the
            # native outcome_unknown/cost_changed) must never exit 0.
            return 0 if (res.get("ok") and res.get("confirm") == "applied") else 3
        if args.cmd == "watch":
            prev = None
            try:
                while True:
                    obs = session.observe()
                    cur = obs["state"]
                    if prev is None:
                        _print_json(obs)
                    else:
                        d = state_diff(prev, cur)
                        if d:
                            _print_json({"ts": round(time.time(), 2), "diff": d,
                                         "phase": cur.get("phase"),
                                         "suggested": obs["meta"]["suggested_action"]})
                    prev = cur
                    time.sleep(args.interval)
            except KeyboardInterrupt:
                return 0
        if args.cmd == "repl":
            # ISSUE-12: the attach-time handshake pipe is released before the
            # first stdin read as well, so even an idle prompt holds no slot.
            session.release_connection()
            for raw in sys.stdin:
                resp, quit_now = session.handle_command(raw, default_wait_fg=args.wait_fg)
                if resp is not None:
                    _print_json(resp)
                if quit_now:
                    break
                if (raw or "").strip():
                    # ISSUE-12: release the pipe before blocking on the next
                    # stdin line.  Only the transport is closed (never the
                    # DLL); the next command reconnects with a hello.
                    session.release_connection()
            return 0
    except (BridgeError, injector.InjectorError, MemError) as exc:
        _print_json({"ok": False, "reason": getattr(exc, "code", "mem_error")})
        return 3
    except (ValueError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
