# -*- coding: utf-8 -*-
"""Keyboard injection and foreground checks.

`backend` is module level and replaceable (the default talks to Win32; a
FakeBackend records calls). Nothing here sleeps on its own except the short
hold time in Keyboard.tap.
"""
import ctypes
import ctypes.wintypes as wt
from time import sleep

# key name -> virtual-key code
VK = {
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "enter": 0x0D, "space": 0x20, "esc": 0x1B, "tab": 0x09, "backspace": 0x08,
    "a": 0x41, "d": 0x44, "e": 0x45, "q": 0x51, "s": 0x53, "w": 0x57,
}
GAME_KEYS = frozenset(VK)

# pid of the game process; None means "attach and find out" (see
# foreground_is_game). GameSession sets this on attach.
GAME_PID = None

_auto = {"mem": None, "ts": 0.0}


def _vk(key):
    return VK[key] if isinstance(key, str) else int(key)


class Win32Backend(object):
    """SendInput / SetCursorPos / GetForegroundWindow / GetAsyncKeyState."""

    INPUT_MOUSE = 0
    KEYEVENTF_KEYUP = 0x0002
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004

    def __init__(self):
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        try:
            # physical pixels everywhere, independent of the process DPI setting
            self._u32.SetProcessDPIAware()
        except AttributeError:
            pass

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

        class _UNION(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", wt.DWORD), ("u", _UNION)]

        self._INPUT = INPUT
        self._send = self._u32.SendInput
        self._send.argtypes = (wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
        self._send.restype = wt.UINT
        self.keys_down = set()

    def _event(self, item):
        ev = self._INPUT()
        if "wVk" in item:
            ev.type = 1
            for k, v in item.items():
                setattr(ev.ki, k, v)
        else:
            ev.type = self.INPUT_MOUSE
            for k, v in item.items():
                setattr(ev.mi, k, v)
        n = self._send(1, ctypes.byref(ev), ctypes.sizeof(self._INPUT))
        if n != 1:
            raise OSError(ctypes.get_last_error(), "SendInput failed")

    def key_down(self, vk):
        self._event({"wVk": vk, "wScan": 0, "dwFlags": 0, "time": 0, "dwExtraInfo": None})
        self.keys_down.add(vk)

    def key_up(self, vk):
        self._event({"wVk": vk, "wScan": 0, "dwFlags": self.KEYEVENTF_KEYUP, "time": 0,
                     "dwExtraInfo": None})
        self.keys_down.discard(vk)

    def screen_size(self):
        u = self._u32
        return (u.GetSystemMetrics(0), u.GetSystemMetrics(1))

    def virtual_rect(self):
        """(left, top, right, bottom) of the whole virtual desktop."""
        u = self._u32
        return (u.GetSystemMetrics(76), u.GetSystemMetrics(77),
                u.GetSystemMetrics(76) + u.GetSystemMetrics(78),
                u.GetSystemMetrics(77) + u.GetSystemMetrics(79))

    def mouse_left(self):
        """Left click at the current cursor position."""
        self._event({"dx": 0, "dy": 0, "mouseData": 0, "dwFlags": self.MOUSEEVENTF_LEFTDOWN,
                     "time": 0, "dwExtraInfo": None})
        self._event({"dx": 0, "dy": 0, "mouseData": 0, "dwFlags": self.MOUSEEVENTF_LEFTUP,
                     "time": 0, "dwExtraInfo": None})

    def set_cursor(self, x, y):
        if not self._u32.SetCursorPos(int(x), int(y)):
            raise OSError(ctypes.get_last_error(), "SetCursorPos failed")

    def get_cursor(self):
        p = wt.POINT()
        if not self._u32.GetCursorPos(ctypes.byref(p)):
            raise OSError(ctypes.get_last_error(), "GetCursorPos failed")
        return (p.x, p.y)

    def foreground_pid(self):
        hwnd = self._u32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wt.DWORD()
        self._u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def window_of(self, pid):
        """Largest visible top-level window owned by `pid`, or None."""
        u = self._u32
        best = [None, 0]
        proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def visit(hwnd, lparam):
            owner = wt.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and u.IsWindowVisible(hwnd):
                r = wt.RECT()
                if u.GetWindowRect(hwnd, ctypes.byref(r)):
                    area = (r.right - r.left) * (r.bottom - r.top)
                    if area > best[1]:
                        best[0] = hwnd
                        best[1] = area
            return True

        u.EnumWindows(proc(visit), 0)
        return best[0]

    def focus(self, pid):
        """Bring the pid's window to the foreground; the HWND or None."""
        hwnd = self.window_of(pid)
        if not hwnd:
            return None
        u = self._u32
        if u.GetForegroundWindow() == hwnd:
            return hwnd
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = u.GetForegroundWindow()
        cur = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = u.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = False
        if fg_tid and fg_tid != cur:
            attached = bool(u.AttachThreadInput(cur, fg_tid, True))
        try:
            u.SetForegroundWindow(hwnd)
            u.BringWindowToTop(hwnd)
            u.SetFocus(hwnd)
        finally:
            if attached:
                u.AttachThreadInput(cur, fg_tid, False)
        return hwnd

    def client_rect(self):
        """Foreground window's client area in screen pixels, or None."""
        u = self._u32
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return None
        r = wt.RECT()
        if not u.GetClientRect(hwnd, ctypes.byref(r)):
            return None
        pt = wt.POINT(0, 0)
        if not u.ClientToScreen(hwnd, ctypes.byref(pt)):
            return None
        return ((pt.x, pt.y),
                (pt.x + r.right - r.left, pt.y + r.bottom - r.top))


class FakeBackend(object):
    """In-memory backend: records every call in `events` as (name, args...)."""

    def __init__(self, screen=(1920, 1080)):
        self.events = []
        self.keys_down = set()   # keys we injected and have not released
        self.cursor = (0, 0)
        self.screen = screen
        self.fg_pid = None
        self.fg_rect = None

    def key_down(self, vk):
        self.events.append(("key_down", vk))
        self.keys_down.add(vk)

    def key_up(self, vk):
        self.events.append(("key_up", vk))
        self.keys_down.discard(vk)

    def screen_size(self):
        return self.screen

    def set_cursor(self, x, y):
        self.events.append(("set_cursor", int(x), int(y)))
        self.cursor = (int(x), int(y))

    def get_cursor(self):
        return self.cursor

    def mouse_left(self):
        self.events.append(("mouse_left",))

    def virtual_rect(self):
        return (0, 0, self.screen[0], self.screen[1])

    def foreground_pid(self):
        return self.fg_pid

    def client_rect(self):
        return self.fg_rect



backend = Win32Backend()


def _now():
    from time import monotonic
    return monotonic()


class _Keyboard(object):
    """tap = press + short hold + release; press/release for held keys."""

    def tap(self, key, ms=30):
        vk = _vk(key)
        backend.key_down(vk)
        try:
            if ms > 0:
                sleep(ms / 1000.0)
        finally:
            backend.key_up(vk)

    def press(self, key):
        backend.key_down(_vk(key))

    def release(self, key):
        backend.key_up(_vk(key))

    def release_all(self):
        for vk in list(getattr(backend, "keys_down", ()) or ()):
            backend.key_up(vk)


# Seconds between moving the cursor and pressing: the game reads the cursor
# position once per frame, so a click in the same millisecond as the move is
# dropped (live 2026-12-11: a target cup ignored it, a 0.3 s hover worked).
def _clamp(v):
    return 0.0 if v < 0 else 1.0 if v > 1 else float(v)


Keyboard = _Keyboard()


def cursor_pos():
    """Cursor position in pixels."""
    return backend.get_cursor()


def cursor_over_game():
    """True when the cursor sits inside the game's client area.

    The game points its 3D card and glass focus at whatever the cursor
    hovers, so arrow-key navigation is only meaningful while the cursor is
    parked outside the window (DESIGN section 5).  Only meaningful while the
    game owns the foreground window: another window's rect says nothing.
    """
    pid = game_pid()
    if pid is None:
        return False
    try:
        if backend.foreground_pid() != pid:
            return False
    except Exception:
        return False
    rect = backend.client_rect()
    if not rect:
        return False
    try:
        x, y = backend.get_cursor()
    except OSError:
        return False
    (left, top), (right, bottom) = rect
    return left <= x < right and top <= y < bottom


# The game reads the cursor once per frame, so a click in the same frame as
# the move lands on the old position (live: a 0.3 s hover works).
HOVER_GAP = 0.30


def click_norm(nx, ny):
    """Move the cursor to a normalized screen point, hover, left-click.

    Only the modal buttons use this (the suggest_rules screen ignores the
    keyboard when 更改 is unaffordable); card/glass pacing stays keyboard.
    """
    w, h = backend.screen_size()
    backend.set_cursor(int(round(_clamp(nx) * (w - 1))),
                       int(round(_clamp(ny) * (h - 1))))
    sleep(HOVER_GAP)
    backend.mouse_left()


def park_cursor():
    """Move the cursor out of the game's client area (a second monitor).

    The game points its card/glass focus at whatever the cursor hovers, so a
    cursor left on the window re-selects a card after the keyboard moved the
    highlight.  Returns True when a point outside the window was used.
    """
    rect = backend.client_rect()
    if not rect:
        return False
    (left, top), (right, bottom) = rect
    mid_y = (top + bottom) // 2
    mid_x = (left + right) // 2
    try:
        v_left = backend.virtual_rect()[0]
        v_top = backend.virtual_rect()[1]
    except Exception:
        v_left, v_top = 0, 0
    candidates = []
    if left - 40 >= v_left:
        candidates.append((left - 40, mid_y))
    if right + 40 < backend.virtual_rect()[2]:
        candidates.append((right + 40, mid_y))
    if bottom + 40 < backend.virtual_rect()[3]:
        candidates.append((mid_x, bottom + 40))
    for x, y in candidates:
        try:
            backend.set_cursor(x, y)
        except Exception:
            continue
        return not cursor_over_game()
    return False


def cursor_norm():
    """Cursor position normalized to 0..1 on the primary screen."""
    x, y = backend.get_cursor()
    w, h = backend.screen_size()
    return (x / float(max(w - 1, 1)), y / float(max(h - 1, 1)))


def game_pid():
    """pid of the game process, attaching once when GAME_PID is unset.

    Re-attaches every 5 s while the game is not running; returns None when
    there is no game to talk to.
    """
    global GAME_PID
    if GAME_PID is not None:
        return GAME_PID
    mem = _auto["mem"]
    if mem is None and _now() - _auto["ts"] > 5.0:
        _auto["ts"] = _now()
        try:
            from .mem import GameMemory
            mem = GameMemory().attach()
        except Exception:
            mem = None
        _auto["mem"] = mem
    return None if mem is None else mem.pid


def focus_game(wait=2.0):
    """Foreground the game window when needed; True when it is focused.

    """
    if foreground_is_game():
        return True
    pid = game_pid()
    if pid is None:
        return False
    try:
        if backend.focus(pid) is None and backend.foreground_pid() != pid:
            return False
    except Exception:
        return False
    deadline = _now() + max(0.0, float(wait))
    while _now() < deadline:
        if foreground_is_game():
            return True
        sleep(0.05)
    return foreground_is_game()


def foreground_is_game():
    """True when the foreground window belongs to the game process."""
    pid = game_pid()
    if pid is None:
        return False
    try:
        return backend.foreground_pid() == pid
    except Exception:
        return False
