# -*- coding: utf-8 -*-
"""Process discovery, DLL injection and bridge lifecycle management.

The module is split in two layers:

* :class:`Backend` / :class:`Win32Backend` -- every Win32 effect (Toolhelp
  snapshots, ``OpenProcess``, ``VirtualAllocEx``, ``CreateRemoteThread``,
  pipe handshakes) lives behind a small interface.
* :class:`Injector` -- policy: PID/creation-time validation, reuse, ownership
  and shutdown.  Unit tests replace the backend with a fake and never touch a
  real game process.

Rules enforced here:

* a target is identified by ``(pid, creation_time)`` so a recycled PID is
  never mistaken for the original process;
* a loaded DLL with a working handshake is reused, never injected twice;
* only a DLL this session loaded is ever shut down;
* no forced unload/kill of a foreign instance.
"""

import argparse
import ctypes
import json
import os
import time
from ctypes import wintypes
from dataclasses import asdict, dataclass
from typing import Optional

from .bridge import (
    ERR_BRIDGE_DISCONNECTED,
    ERR_TIMEOUT,
    BridgeClient,
    BridgeError,
)

try:
    from .mem import PROCESS_NAME
except Exception:  # pragma: no cover - mem is Windows-only machinery
    PROCESS_NAME = "PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe"

DEFAULT_DLL_NAME = "pukey_bridge.dll"
DEFAULT_DLL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "native", DEFAULT_DLL_NAME
)

# Reason strings exposed through BridgeStatus.error.
ERR_TARGET_MISSING = "target_missing"
ERR_PID_REUSED = "pid_reused"
ERR_DLL_NOT_LOADED = "dll_not_loaded"
ERR_DLL_NOT_FOUND = "dll_not_found"
ERR_PIPE_TIMEOUT = "pipe_timeout"
ERR_HANDSHAKE_FAILED = "handshake_failed"
ERR_INJECT_FAILED = "inject_failed"
ERR_NOT_OWNED = "not_owned"
ERR_UNLOAD_TIMEOUT = "unload_timeout"
ERR_SHUTDOWN_FAILED = "shutdown_failed"
ERR_PROCESS_NOT_FOUND = "process_not_found"
# Lifecycle reasons exposed through BridgeStatus.error / BridgeStatus.lifecycle.
ERR_RESIDENT_UNREADY = "ERR_RESIDENT_UNREADY"
ERR_SHUTTING_DOWN = "ERR_SHUTTING_DOWN"
ERR_CLEANUP_FAILED = "ERR_CLEANUP_FAILED"

_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_VM_OPERATION = 0x0008
_PROCESS_VM_READ = 0x0010
_PROCESS_VM_WRITE = 0x0020
_PROCESS_CREATE_THREAD = 0x0002

_MEM_COMMIT = 0x1000
_MEM_RESERVE = 0x2000
_MEM_RELEASE = 0x8000
_PAGE_READWRITE = 0x04

_TH32CS_SNAPPROCESS = 0x00000002
_TH32CS_SNAPMODULE = 0x00000008
_TH32CS_SNAPMODULE32 = 0x00000010
_ERROR_BAD_LENGTH = 24
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_INFINITE = 0xFFFFFFFF


class InjectorError(Exception):
    """Any injector failure that is not already a :class:`BridgeError`."""


@dataclass
class TargetProcess:
    """Identity of one game process.

    ``creation_time`` is the Win32 process creation FILETIME.  Together with
    the pid it detects PID reuse across restarts.
    """

    pid: int
    exe_path: str = ""
    creation_time: int = 0
    is_64bit: bool = True


@dataclass
class BridgeStatus:
    """Three independent states: module loaded, pipe reachable, handshake ok."""

    pid: int
    dll_loaded: bool = False
    pipe_ready: bool = False
    handshake_ok: bool = False
    level: object = None
    bridge_epoch: object = None
    owned_by_session: bool = False
    error: object = None
    # "ready" / "shutting_down" / "cleanup_failed" from the native handshake, or
    # "resident_unready" when the module is present but the pipe cannot be used.
    lifecycle: Optional[str] = None


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", wintypes.HMODULE),
        ("szModule", wintypes.WCHAR * 256),
        ("szExePath", wintypes.WCHAR * 260),
    ]


class Backend(object):
    """Win32 surface used by :class:`Injector` (fully replaceable in tests)."""

    def list_targets(self, process_name):
        raise NotImplementedError

    def get_target(self, pid):
        raise NotImplementedError

    def is_dll_loaded(self, target, dll_name):
        raise NotImplementedError

    def inject_dll(self, target, dll_path, timeout):
        raise NotImplementedError

    def open_client(self, pid, timeout):
        """Return a connected :class:`BridgeClient` (no ``hello`` yet)."""
        raise NotImplementedError

    def wait_module_unloaded(self, target, dll_name, timeout):
        raise NotImplementedError


class Win32Backend(Backend):
    """Real Toolhelp / remote-thread / named-pipe implementation."""

    def __init__(self):
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32 = self._k32
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
        k32.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.IsWow64Process.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        k32.IsWow64Process.restype = wintypes.BOOL
        k32.VirtualAllocEx.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            ctypes.c_size_t,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        k32.VirtualAllocEx.restype = wintypes.LPVOID
        k32.VirtualFreeEx.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            ctypes.c_size_t,
            wintypes.DWORD,
        ]
        k32.VirtualFreeEx.restype = wintypes.BOOL
        k32.WriteProcessMemory.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        k32.WriteProcessMemory.restype = wintypes.BOOL
        k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k32.GetModuleHandleW.restype = wintypes.HMODULE
        k32.GetProcAddress.argtypes = [wintypes.HMODULE, wintypes.LPCSTR]
        k32.GetProcAddress.restype = ctypes.c_void_p
        k32.CreateRemoteThread.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            ctypes.c_size_t,
            wintypes.LPVOID,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.CreateRemoteThread.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.GetExitCodeThread.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeThread.restype = wintypes.BOOL
        k32.Sleep.argtypes = [wintypes.DWORD]

    # -- discovery -------------------------------------------------------
    def list_targets(self, process_name):
        wanted = (process_name or "").lower()
        snapshot = self._k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snapshot in (None, 0, _INVALID_HANDLE):
            raise InjectorError(
                "CreateToolhelp32Snapshot failed: %d" % ctypes.get_last_error()
            )
        found = []
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = self._k32.Process32FirstW(snapshot, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.lower() == wanted:
                    target = self.get_target(entry.th32ProcessID)
                    if target is not None:
                        found.append(target)
                ok = self._k32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            self._k32.CloseHandle(snapshot)
        return found

    def get_target(self, pid):
        handle = self._k32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            return None
        try:
            creation = self._creation_time(handle)
            if creation is None:
                return None
            return TargetProcess(
                pid=int(pid),
                exe_path=self._image_path(handle),
                creation_time=creation,
                is_64bit=self._is_64bit(handle),
            )
        finally:
            self._k32.CloseHandle(handle)

    def _creation_time(self, handle):
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        if not self._k32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)

    def _image_path(self, handle):
        size = wintypes.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(1024)
        if not self._k32.QueryFullProcessImageNameW(
            handle, 0, buffer, ctypes.byref(size)
        ):
            return ""
        return buffer.value

    def _is_64bit(self, handle):
        wow64 = wintypes.BOOL()
        if not self._k32.IsWow64Process(handle, ctypes.byref(wow64)):
            return ctypes.sizeof(ctypes.c_void_p) == 8
        if wow64.value:
            return False
        return ctypes.sizeof(ctypes.c_void_p) == 8

    # -- target identity -------------------------------------------------
    def _target_matches(self, target):
        current = self.get_target(target.pid)
        if current is None:
            return False
        if int(current.creation_time) != int(target.creation_time):
            return False
        if (
            target.exe_path
            and current.exe_path
            and os.path.basename(target.exe_path).lower()
            != os.path.basename(current.exe_path).lower()
        ):
            return False
        return True

    # -- modules ---------------------------------------------------------
    def is_dll_loaded(self, target, dll_name=DEFAULT_DLL_NAME):
        if not self._target_matches(target):
            return False
        snapshot = 0
        for _attempt in range(10):
            snapshot = self._k32.CreateToolhelp32Snapshot(
                _TH32CS_SNAPMODULE | _TH32CS_SNAPMODULE32, int(target.pid)
            )
            if snapshot not in (None, 0, _INVALID_HANDLE):
                break
            if ctypes.get_last_error() != _ERROR_BAD_LENGTH:
                raise InjectorError(
                    "CreateToolhelp32Snapshot(modules) failed: %d"
                    % ctypes.get_last_error()
                )
            self._k32.Sleep(10)
        if snapshot in (None, 0, _INVALID_HANDLE):
            raise InjectorError("module snapshot kept returning ERROR_BAD_LENGTH")
        wanted = (dll_name or DEFAULT_DLL_NAME).lower()
        try:
            entry = _MODULEENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = self._k32.Module32FirstW(snapshot, ctypes.byref(entry))
            while ok:
                if entry.szModule.lower() == wanted:
                    return True
                ok = self._k32.Module32NextW(snapshot, ctypes.byref(entry))
            return False
        finally:
            self._k32.CloseHandle(snapshot)

    def wait_module_unloaded(self, target, dll_name=DEFAULT_DLL_NAME, timeout=5.0):
        deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
        while True:
            if not self.is_dll_loaded(target, dll_name):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.05, remaining))

    # -- pipe ------------------------------------------------------------
    def open_client(self, pid, timeout):
        return BridgeClient.open(pid, timeout=timeout)

    # -- injection -------------------------------------------------------
    def inject_dll(self, target, dll_path, timeout=10.0):
        if not os.path.isfile(dll_path):
            raise InjectorError("DLL not found: %s" % dll_path)
        if not self._target_matches(target):
            raise InjectorError("target changed before injection")
        path = os.path.abspath(dll_path)
        path_bytes = (path + "\x00").encode("utf-16-le")
        access = (
            _PROCESS_CREATE_THREAD
            | _PROCESS_QUERY_INFORMATION
            | _PROCESS_VM_OPERATION
            | _PROCESS_VM_WRITE
            | _PROCESS_VM_READ
        )
        process = self._k32.OpenProcess(access, False, int(target.pid))
        if not process:
            raise InjectorError(
                "OpenProcess(%d) failed: %d"
                % (target.pid, ctypes.get_last_error())
            )
        remote_memory = None
        thread = None
        completed = False
        try:
            remote_memory = self._k32.VirtualAllocEx(
                process,
                None,
                len(path_bytes),
                _MEM_COMMIT | _MEM_RESERVE,
                _PAGE_READWRITE,
            )
            if not remote_memory:
                raise InjectorError(
                    "VirtualAllocEx failed: %d" % ctypes.get_last_error()
                )
            buffer = ctypes.create_string_buffer(path_bytes, len(path_bytes))
            written = ctypes.c_size_t(0)
            if not self._k32.WriteProcessMemory(
                process,
                remote_memory,
                ctypes.cast(buffer, ctypes.c_void_p),
                len(path_bytes),
                ctypes.byref(written),
            ):
                raise InjectorError(
                    "WriteProcessMemory failed: %d" % ctypes.get_last_error()
                )
            if written.value != len(path_bytes):
                raise InjectorError(
                    "WriteProcessMemory wrote %d/%d bytes"
                    % (written.value, len(path_bytes))
                )
            kernel32 = self._k32.GetModuleHandleW("kernel32.dll")
            if not kernel32:
                raise InjectorError("GetModuleHandleW(kernel32) failed")
            load_library = self._k32.GetProcAddress(kernel32, b"LoadLibraryW")
            if not load_library:
                raise InjectorError("GetProcAddress(LoadLibraryW) failed")
            thread = self._k32.CreateRemoteThread(
                process,
                None,
                0,
                ctypes.c_void_p(load_library),
                remote_memory,
                0,
                None,
            )
            if not thread:
                raise InjectorError(
                    "CreateRemoteThread failed: %d" % ctypes.get_last_error()
                )
            milliseconds = (
                _INFINITE
                if timeout is None
                else min(0xFFFFFFFE, max(0, int(float(timeout) * 1000.0)))
            )
            waited = self._k32.WaitForSingleObject(thread, milliseconds)
            if waited == _WAIT_TIMEOUT:
                raise InjectorError("remote LoadLibraryW thread timed out")
            if waited != _WAIT_OBJECT_0:
                raise InjectorError("remote thread wait failed: %d" % waited)
            completed = True
            exit_code = wintypes.DWORD(0)
            if not self._k32.GetExitCodeThread(thread, ctypes.byref(exit_code)):
                raise InjectorError(
                    "GetExitCodeThread failed: %d" % ctypes.get_last_error()
                )
            if exit_code.value == 0:
                raise InjectorError(
                    "LoadLibraryW returned NULL (error %d)"
                    % ctypes.get_last_error()
                )
        finally:
            if thread:
                self._k32.CloseHandle(thread)
            if remote_memory and (completed or thread is None):
                self._k32.VirtualFreeEx(process, remote_memory, 0, _MEM_RELEASE)
            self._k32.CloseHandle(process)
        return True


class Injector(object):
    """Lifecycle policy around one :class:`Backend`."""

    def __init__(
        self,
        backend=None,
        *,
        dll_name=DEFAULT_DLL_NAME,
        dll_path=None,
        clock=None,
        sleep=None,
        poll_interval=0.1
    ):
        self.backend = backend if backend is not None else Win32Backend()
        self.dll_name = dll_name
        self.dll_path = dll_path or DEFAULT_DLL_PATH
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self.poll_interval = max(0.0, float(poll_interval))
        self._owned = set()

    # -- target ----------------------------------------------------------
    def resolve_target(self, pid=None, process_name=PROCESS_NAME):
        """Resolve one game process; ``pid`` wins over the newest instance."""
        if pid is None:
            targets = self.backend.list_targets(process_name)
            if not targets:
                raise InjectorError("process %s is not running" % process_name)
            targets = sorted(targets, key=lambda item: (item.creation_time, item.pid))
            return targets[-1]
        target = self.backend.get_target(int(pid))
        if target is None:
            raise InjectorError("process %d not found" % int(pid))
        if process_name:
            actual = os.path.basename(target.exe_path or "")
            if actual.lower() != process_name.lower():
                raise InjectorError(
                    "process %d is %s, not %s" % (int(pid), actual or "?", process_name)
                )
        return target

    def _validate_target(self, target):
        current = self.backend.get_target(target.pid)
        if current is None:
            return ERR_TARGET_MISSING
        if int(current.creation_time) != int(target.creation_time):
            return ERR_PID_REUSED
        if (
            target.exe_path
            and current.exe_path
            and os.path.basename(target.exe_path).lower()
            != os.path.basename(current.exe_path).lower()
        ):
            return ERR_PID_REUSED
        return None

    # -- ownership -------------------------------------------------------
    def _key(self, target):
        return (int(target.pid), int(target.creation_time), self.dll_name)

    def _is_owned(self, target):
        return self._key(target) in self._owned

    def _mark_owned(self, target):
        self._owned.add(self._key(target))

    def _forget(self, target):
        self._owned.discard(self._key(target))

    # -- handshake -------------------------------------------------------
    def _remaining(self, deadline):
        return max(0.0, deadline - self._clock())

    def _try_connect(self, target, mode, deadline):
        """Return ``(client, pipe_ready, error)``; caller closes the client."""
        remaining = self._remaining(deadline)
        try:
            client = self.backend.open_client(target.pid, remaining)
        except BridgeError as exc:
            if exc.code in (ERR_TIMEOUT, ERR_BRIDGE_DISCONNECTED):
                return None, False, "%s: %s" % (ERR_PIPE_TIMEOUT, exc.msg)
            return None, False, "%s: %s" % (ERR_PIPE_TIMEOUT, exc.code)
        except Exception as exc:  # defensive: backend transports fail oddly
            return None, False, "%s: %s" % (ERR_PIPE_TIMEOUT, exc)
        try:
            hello_result = client.hello(mode=mode, timeout=self._remaining(deadline))
        except BridgeError as exc:
            try:
                client.close()
            except Exception:
                pass
            return None, True, "%s: %s" % (ERR_HANDSHAKE_FAILED, exc.code)
        except Exception as exc:
            try:
                client.close()
            except Exception:
                pass
            return None, True, "%s: %s" % (ERR_HANDSHAKE_FAILED, exc)
        # ISSUE-10: keep the raw handshake so _fill_handshake can read the native lifecycle even
        # though BridgeClient itself only caches a few convenience fields. A client that already
        # exposes its own hello_result (tests, future clients) is left untouched.
        try:
            cached = getattr(client, "hello_result", None)
            if hello_result is not None and not (isinstance(cached, dict) and cached):
                client.hello_result = hello_result
        except Exception:  # pragma: no cover - a slotted transport may refuse extra attributes
            pass
        return client, True, None

    @staticmethod
    def _fill_handshake(status, client):
        status.pipe_ready = True
        status.handshake_ok = True
        status.level = getattr(client, "level", None)
        status.bridge_epoch = getattr(client, "bridge_epoch", None)
        hello_result = getattr(client, "hello_result", None)
        lifecycle_state = None
        if isinstance(hello_result, dict):
            lifecycle_state = hello_result.get("lifecycle")
        if lifecycle_state is None:
            lifecycle_state = "ready"
        status.lifecycle = lifecycle_state
        # The native side keeps the pipe open in these states; surface them as explicit errors so
        # callers do not mistake a shutting-down/cleanup-failed bridge for a usable one.
        if lifecycle_state == "shutting_down":
            status.error = ERR_SHUTTING_DOWN
        elif lifecycle_state == "cleanup_failed":
            status.error = ERR_CLEANUP_FAILED

    def _inspect_loaded(self, target, mode, deadline):
        """Validate once and report the handshake state of a resident bridge."""
        status = BridgeStatus(
            pid=int(target.pid), owned_by_session=self._is_owned(target)
        )
        error = self._validate_target(target)
        if error:
            status.error = error
            return status
        try:
            loaded = bool(self.backend.is_dll_loaded(target, self.dll_name))
        except InjectorError as exc:
            status.error = str(exc)
            return status
        status.dll_loaded = loaded
        if not loaded:
            # Only ensure_loaded should act on a missing DLL.
            return status
        client, pipe_ready, error = self._try_connect(target, mode, deadline)
        status.pipe_ready = pipe_ready
        if client is None:
            status.error = error or ERR_HANDSHAKE_FAILED
            # ISSUE-10: the image is resident but unusable; keep the pipe error prefix for existing
            # callers while making the distinction from "not loaded" explicit.
            status.lifecycle = "resident_unready"
            return status
        try:
            self._fill_handshake(status, client)
        finally:
            try:
                client.close()
            except Exception:
                pass
        return status

    def status(self, target, *, mode="play", timeout=2.0):
        deadline = self._clock() + max(0.0, float(timeout or 0.0))
        status = self._inspect_loaded(target, mode, deadline)
        if not status.dll_loaded and not status.error:
            status.error = ERR_DLL_NOT_LOADED
        return status

    # -- load ------------------------------------------------------------
    def ensure_loaded(self, target, dll_path=None, *, mode="play", timeout=10.0):
        deadline = self._clock() + max(0.0, float(timeout or 0.0))
        status = self._inspect_loaded(target, mode, deadline)
        if status.error or status.dll_loaded:
            return status

        path = os.path.abspath(dll_path or self.dll_path)
        if not os.path.isfile(path):
            status.error = ERR_DLL_NOT_FOUND
            return status
        try:
            self.backend.inject_dll(target, path, self._remaining(deadline))
        except InjectorError as exc:
            status.error = "%s: %s" % (ERR_INJECT_FAILED, exc)
            return status
        except Exception as exc:  # pragma: no cover - backend guard
            status.error = "%s: %s" % (ERR_INJECT_FAILED, exc)
            return status

        # ISSUE-10: LoadLibraryW already returned, so the module is resident now. Record ownership
        # immediately; a later pipe/handshake timeout must not lose the only handle to unload it.
        self._mark_owned(target)

        last_error = ERR_PIPE_TIMEOUT
        while True:
            if self._remaining(deadline) <= 0:
                break
            client, pipe_ready, error = self._try_connect(target, mode, deadline)
            status.pipe_ready = pipe_ready
            if client is not None:
                try:
                    self._fill_handshake(status, client)
                finally:
                    try:
                        client.close()
                    except Exception:
                        pass
                status.dll_loaded = True
                status.owned_by_session = self._is_owned(target)
                return status
            last_error = error or last_error
            remaining = self._remaining(deadline)
            if remaining <= 0:
                break
            self._sleep(min(self.poll_interval, remaining))
        status.dll_loaded = bool(self.backend.is_dll_loaded(target, self.dll_name))
        status.owned_by_session = self._is_owned(target)
        status.error = (
            last_error
            if last_error and last_error.startswith(ERR_HANDSHAKE_FAILED)
            else ERR_PIPE_TIMEOUT
        )
        if status.dll_loaded:
            status.lifecycle = "resident_unready"
        return status

    # -- unload ----------------------------------------------------------
    def unload_owned(self, target, *, timeout=5.0):
        deadline = self._clock() + max(0.0, float(timeout or 0.0))
        status = BridgeStatus(
            pid=int(target.pid), owned_by_session=self._is_owned(target)
        )
        try:
            status.dll_loaded = bool(self.backend.is_dll_loaded(target, self.dll_name))
        except InjectorError as exc:
            status.error = str(exc)
            return status
        if not status.owned_by_session:
            status.error = ERR_NOT_OWNED
            return status

        error = self._validate_target(target)
        if error:
            self._forget(target)
            status.owned_by_session = False
            status.error = error
            return status

        client, pipe_ready, error = self._try_connect(target, "play", deadline)
        status.pipe_ready = pipe_ready
        if client is None:
            status.error = error or ERR_BRIDGE_DISCONNECTED
        else:
            try:
                self._fill_handshake(status, client)
                # A lifecycle failure from hello only matters if this retry also fails; a
                # successful shutdown+unload supersedes it.
                status.error = None
                try:
                    client.shutdown(timeout=self._remaining(deadline))
                except BridgeError as exc:
                    status.error = "%s: %s" % (ERR_SHUTDOWN_FAILED, exc.code)
            finally:
                try:
                    client.close()
                except Exception:
                    pass

        try:
            self.backend.wait_module_unloaded(
                target, self.dll_name, self._remaining(deadline)
            )
            status.dll_loaded = bool(self.backend.is_dll_loaded(target, self.dll_name))
        except InjectorError as exc:
            status.error = status.error or str(exc)
        if not status.dll_loaded:
            # ISSUE-10: ownership is only released after the module is confirmed gone (or the
            # target disappeared / the PID was reused, handled above).
            self._forget(target)
            status.owned_by_session = False
        else:
            # Still resident (unload or cleanup failed): keep ownership so unload_owned can retry.
            status.owned_by_session = True
            if not status.error:
                status.error = ERR_UNLOAD_TIMEOUT
        return status


# ---------------------------------------------------------------------------
# Module level convenience API (a single process-wide injector).
# ---------------------------------------------------------------------------
_INJECTOR = None


def get_injector():
    global _INJECTOR
    if _INJECTOR is None:
        _INJECTOR = Injector()
    return _INJECTOR


def set_backend(backend):
    """Install a backend (or a fully built :class:`Injector`) for tests/CLI."""
    global _INJECTOR
    if isinstance(backend, Injector):
        _INJECTOR = backend
    else:
        _INJECTOR = Injector(backend)
    return _INJECTOR


def reset_backend():
    global _INJECTOR
    _INJECTOR = None


def resolve_target(pid=None, process_name=PROCESS_NAME):
    return get_injector().resolve_target(pid, process_name)


def is_dll_loaded(target, dll_name=DEFAULT_DLL_NAME):
    return get_injector().backend.is_dll_loaded(target, dll_name)


def status(target, *, mode="play", timeout=2.0):
    return get_injector().status(target, mode=mode, timeout=timeout)


def ensure_loaded(target, dll_path=None, *, mode="play", timeout=10.0):
    return get_injector().ensure_loaded(target, dll_path, mode=mode, timeout=timeout)


def unload_owned(target, *, timeout=5.0):
    return get_injector().unload_owned(target, timeout=timeout)


def _status_dict(status):
    return {key: value for key, value in asdict(status).items()}


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m pukey_ai.injector",
        description="Inspect and control the pukey_bridge.dll instance.",
    )
    parser.add_argument("command", choices=("status", "load", "unload"))
    parser.add_argument("--pid", type=int, default=None)
    parser.add_argument("--dll", default=None, help="absolute path to pukey_bridge.dll")
    parser.add_argument("--mode", choices=("play", "dev"), default="play")
    parser.add_argument("--timeout", type=float, default=None)
    args = parser.parse_args(argv)

    injector = get_injector()
    try:
        target = injector.resolve_target(args.pid)
    except InjectorError as exc:
        print("error: %s" % exc)
        return 2

    if args.command == "status":
        result = injector.status(
            target, mode=args.mode, timeout=2.0 if args.timeout is None else args.timeout
        )
        ok = result.handshake_ok
    elif args.command == "load":
        result = injector.ensure_loaded(
            target,
            args.dll,
            mode=args.mode,
            timeout=10.0 if args.timeout is None else args.timeout,
        )
        ok = result.handshake_ok
    else:
        result = injector.unload_owned(
            target, timeout=5.0 if args.timeout is None else args.timeout
        )
        ok = not result.dll_loaded
    print(json.dumps(_status_dict(result), ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
