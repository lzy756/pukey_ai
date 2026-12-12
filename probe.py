# -*- coding: utf-8 -*-
"""Exploration tool: run locate() and print what was found.

Usage:
    python -m pukey_ai.probe [--pid N] [--class NAME] [--addr 0x.. --size 0x..]
"""
import argparse
import json
import sys
import time

from .locate import locate
from .mem import GameMemory, MemError, PROCESS_NAME, find_pid

DUMP_BYTES = 0x200
HEX_WIDTH = 16


def hexdump(data, base):
    for i in range(0, len(data), HEX_WIDTH):
        chunk = data[i:i + HEX_WIDTH]
        hexpart = " ".join("%02x" % b for b in chunk)
        asciipart = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        print("  %012x  %s  |%s|" % (base + i, hexpart, asciipart))


def _x(v):
    return int(v, 0)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pukey_ai.probe", description=__doc__)
    ap.add_argument("--pid", type=int, default=None)
    ap.add_argument("--class", dest="klass", default=None,
                    help="dump this class's property table and instances")
    ap.add_argument("--state", action="store_true",
                    help="print the current state snapshot as JSON and exit")
    ap.add_argument("--watch", type=float, default=0.0, metavar="SEC",
                    help="with --state: re-print the snapshot every SEC seconds")
    ap.add_argument("--key", default=None, metavar="KEY",
                    help="tap one key (left, right, a, d, ...) and report how "
                         "focus_glass / phase changed; waits --delay seconds first")
    ap.add_argument("--delay", type=float, default=5.0, metavar="SEC",
                    help="seconds to wait before tapping, to focus the game window")
    ap.add_argument("--addr", type=_x, default=None)
    ap.add_argument("--size", type=_x, default=hex(DUMP_BYTES))
    args = ap.parse_args(argv)

    if args.pid is None and find_pid() is None:
        print("game is not running: start %s first" % PROCESS_NAME)
        return 2
    mem = GameMemory()
    try:
        mem.attach(args.pid)
    except MemError as exc:
        print("attach failed: %s" % exc)
        return 1
    try:
        if args.addr is not None:
            try:
                data = mem.read(args.addr, args.size)
            except MemError as exc:
                print("read failed: %s" % exc)
                return 1
            hexdump(data, args.addr)
            return 0
        if args.state:
            return _state(mem, args.watch)
        if args.key is not None:
            return _tap(mem, args.key, args.delay)
        return _report(mem, args.klass)
    finally:
        mem.detach()


def _state(mem, watch):
    """Print the state snapshot; repeat every `watch` seconds when > 0."""
    from .state import Ledger, SnapshotBuilder

    offsets = locate(mem)
    if not offsets.get("classes"):
        print("locate failed: name pool or classes not found")
        return 3
    builder = SnapshotBuilder(mem, offsets)
    ledger = Ledger()
    while True:
        try:
            snap = builder.snapshot(ledger)
        except MemError as exc:
            print("read failed: %s" % exc)
            return 1
        print(json.dumps(snap, ensure_ascii=False, default=str), flush=True)
        if watch <= 0:
            return 0
        time.sleep(watch)


def _tap(mem, key, delay):
    """Tap one key and report the focus and phase before and after."""
    from . import input as input_mod
    from .state import Ledger, SnapshotBuilder

    if key not in input_mod.VK:
        print("unknown key %r; known: %s" % (key, ", ".join(sorted(input_mod.VK))))
        return 2
    input_mod.GAME_PID = mem.pid
    offsets = locate(mem)
    builder = SnapshotBuilder(mem, offsets or {})
    fields = ("phase", "in_game", "input_locked", "focus_glass")

    def read():
        snap = builder.snapshot(Ledger())
        return {name: snap[name] for name in fields}

    before = read()
    print("before: %s" % before, flush=True)
    print("focus the game window; will tap %r once foreground (timeout %.0fs)" % (key, max(delay, 30.0)), flush=True)
    deadline = time.monotonic() + max(delay, 30.0)
    while time.monotonic() < deadline:
        if input_mod.foreground_is_game():
            break
        time.sleep(0.2)
    if not input_mod.foreground_is_game():
        print("game window is not in the foreground: no key sent")
        return 4
    time.sleep(0.4)
    input_mod.Keyboard.tap(key)
    time.sleep(0.5)                 # let the game apply the key before reading
    print("after:  %s" % read(), flush=True)
    return 0


def _report(mem, klass):
    try:
        result = locate(mem)
    except MemError as exc:
        print("locate failed: %s" % exc)
        return 1
    fp = result["fingerprint"]
    print("pid=%d base=%s fingerprint=%s" % (
        mem.pid, hex(mem.base or 0),
        "size=%d mtime=%d" % (fp["size"], fp["mtime"]) if fp else "unknown"))
    blocks = result["name_blocks"]
    print("name blocks: %d" % len(blocks))
    for i, (addr, size) in enumerate(blocks):
        print("  [%d] 0x%x size=0x%x" % (i, addr, size))
    if not blocks:
        print("locate failed: name pool not found (level L0)")
        return 0
    classes = result["classes"]
    print("classes: %d" % len(classes))
    for name, info in sorted(classes.items()):
        print("  %s @ 0x%x  (%d props, %d instances)" % (
            name, info["addr"], len(info["props"]),
            len(result["instances"].get(name, []))))
    # Dump the first instance of the requested (or every) class.
    wanted = [klass] if klass else sorted(classes)
    for name in wanted:
        if name not in classes:
            print("class %s not found; known: %s" % (name, ", ".join(sorted(classes)) or "-"))
            continue
        info = classes[name]
        print("class %s @ 0x%x" % (name, info["addr"]))
        for pname, p in sorted(info["props"].items(), key=lambda kv: kv[1]["offset"]):
            print("  %-32s +0x%04x size=%d" % (pname, p["offset"], p["size"]))
        for inst in result["instances"].get(name, [])[:3]:
            print(" instance @ 0x%x" % inst)
            try:
                hexdump(mem.read(inst, DUMP_BYTES), inst)
            except MemError as exc:
                print("  (dump failed: %s)" % exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
