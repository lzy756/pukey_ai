# -*- coding: utf-8 -*-
"""Fully offline lifecycle tests for :mod:`pukey_ai.injector`.

Every Win32 call is replaced by :class:`FakeBackend`; nothing is opened,
allocated or injected into a real process.
"""

import os
import tempfile
import unittest

from pukey_ai.bridge import BridgeError
from pukey_ai import injector
from pukey_ai.injector import (
    ERR_CLEANUP_FAILED,
    ERR_DLL_NOT_FOUND,
    ERR_HANDSHAKE_FAILED,
    ERR_NOT_OWNED,
    ERR_PID_REUSED,
    ERR_PIPE_TIMEOUT,
    ERR_SHUTTING_DOWN,
    ERR_TARGET_MISSING,
    ERR_UNLOAD_TIMEOUT,
    Backend,
    BridgeStatus,
    Injector,
    InjectorError,
    TargetProcess,
)

GAME = injector.PROCESS_NAME
GAME_PATH = r"C:\Games\PUKEY\%s" % GAME


class FakeClock(object):
    def __init__(self, start=100.0):
        self.value = float(start)

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += max(0.0, float(seconds))


class FakeClient(object):
    def __init__(
        self,
        pid,
        level="L2",
        epoch="500-1",
        hello_error=None,
        shutdown_error=None,
        hello_lifecycle=None,
    ):
        self.pid = pid
        self.level = level
        self.bridge_epoch = epoch
        self.hello_error = hello_error
        self.shutdown_error = shutdown_error
        self.hello_lifecycle = hello_lifecycle
        self.hello_result = None
        self.hello_calls = 0
        self.shutdown_calls = 0
        self.closed = False
        self.last_mode = None

    def hello(self, mode="play", timeout=None):
        self.hello_calls += 1
        self.last_mode = mode
        if self.hello_error is not None:
            raise self.hello_error
        result = {
            "pid": self.pid,
            "bridge_epoch": self.bridge_epoch,
            "level": self.level,
            "capabilities": ["snapshot_v2"],
        }
        if self.hello_lifecycle is not None:
            result["lifecycle"] = self.hello_lifecycle
        self.hello_result = result
        return result

    def shutdown(self, timeout=None):
        self.shutdown_calls += 1
        if self.shutdown_error is not None:
            raise self.shutdown_error
        return {"shutting_down": True}

    def close(self):
        self.closed = True


class FakeBackend(Backend):
    def __init__(self):
        self.targets = {}
        self.modules = set()
        self.clients = []
        self.injected = []
        self.open_calls = 0
        self.wait_calls = 0
        self.open_error = None
        self.hello_error = None
        self.hello_lifecycle = None
        self.shutdown_error = None
        self.inject_error = None
        self.module_on_inject = True
        self.unload_result = True

    # -- fixture helpers -------------------------------------------------
    def add(self, target):
        self.targets[target.pid] = target
        return target

    def key(self, target, dll_name=injector.DEFAULT_DLL_NAME):
        return (target.pid, target.creation_time, dll_name)

    def mark_loaded(self, target, dll_name=injector.DEFAULT_DLL_NAME):
        self.modules.add(self.key(target, dll_name))

    # -- Backend ---------------------------------------------------------
    def list_targets(self, process_name):
        wanted = (process_name or "").lower()
        return [
            target
            for target in self.targets.values()
            if os.path.basename(target.exe_path).lower() == wanted
        ]

    def get_target(self, pid):
        return self.targets.get(int(pid))

    def is_dll_loaded(self, target, dll_name=injector.DEFAULT_DLL_NAME):
        return self.key(target, dll_name) in self.modules

    def inject_dll(self, target, dll_path, timeout=10.0):
        self.injected.append((target, dll_path, timeout))
        if self.inject_error is not None:
            raise self.inject_error
        if self.module_on_inject:
            self.mark_loaded(target)
        return True

    def open_client(self, pid, timeout):
        self.open_calls += 1
        if self.open_error is not None:
            raise self.open_error
        client = FakeClient(
            pid,
            hello_error=self.hello_error,
            shutdown_error=self.shutdown_error,
            hello_lifecycle=self.hello_lifecycle,
        )
        self.clients.append(client)
        return client

    def wait_module_unloaded(self, target, dll_name=injector.DEFAULT_DLL_NAME, timeout=5.0):
        self.wait_calls += 1
        if self.unload_result:
            self.modules.discard(self.key(target, dll_name))
            return True
        return False


class InjectorTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.backend = FakeBackend()
        descriptor, self.dll_path = tempfile.mkstemp(suffix=".dll")
        os.close(descriptor)
        with open(self.dll_path, "wb") as handle:
            handle.write(b"MZ fake dll for tests")
        self.injector = Injector(
            self.backend,
            dll_path=self.dll_path,
            clock=self.clock.now,
            sleep=self.clock.sleep,
            poll_interval=1.0,
        )
        self.target = self.backend.add(
            TargetProcess(pid=1234, exe_path=GAME_PATH, creation_time=100, is_64bit=True)
        )

    def tearDown(self):
        injector.reset_backend()
        try:
            os.unlink(self.dll_path)
        except OSError:
            pass

    # -- discovery -------------------------------------------------------
    def test_resolve_target_by_pid(self):
        self.assertEqual(self.injector.resolve_target(1234), self.target)

    def test_resolve_target_unknown_pid_raises(self):
        with self.assertRaises(InjectorError):
            self.injector.resolve_target(9999)

    def test_resolve_target_rejects_other_process_name(self):
        self.backend.add(
            TargetProcess(pid=7, exe_path=r"C:\Windows\notepad.exe", creation_time=5)
        )
        with self.assertRaises(InjectorError):
            self.injector.resolve_target(7)

    def test_resolve_target_without_pid_picks_newest_instance(self):
        second = self.backend.add(
            TargetProcess(pid=4321, exe_path=GAME_PATH, creation_time=200)
        )
        self.assertEqual(self.injector.resolve_target(), second)
        self.assertEqual(self.injector.resolve_target(1234), self.target)

    def test_resolve_target_without_game_raises(self):
        self.backend.targets.clear()
        with self.assertRaises(InjectorError):
            self.injector.resolve_target()

    def test_default_dll_path_is_inside_package(self):
        self.assertTrue(
            injector.DEFAULT_DLL_PATH.replace("\\", "/").endswith(
                "pukey_ai/native/pukey_bridge.dll"
            )
        )

    # -- status ----------------------------------------------------------
    def test_status_not_loaded_reports_module_state_without_opening_pipe(self):
        status = self.injector.status(self.target)
        self.assertFalse(status.dll_loaded)
        self.assertFalse(status.pipe_ready)
        self.assertFalse(status.handshake_ok)
        self.assertEqual(status.error, injector.ERR_DLL_NOT_LOADED)
        self.assertEqual(self.backend.open_calls, 0)
        self.assertFalse(status.owned_by_session)

    def test_status_loaded_and_handshake_ok(self):
        self.backend.mark_loaded(self.target)
        status = self.injector.status(self.target, mode="dev")
        self.assertTrue(status.dll_loaded)
        self.assertTrue(status.pipe_ready)
        self.assertTrue(status.handshake_ok)
        self.assertEqual(status.level, "L2")
        self.assertEqual(status.bridge_epoch, "500-1")
        self.assertIsNone(status.error)
        self.assertEqual(len(self.backend.clients), 1)
        self.assertEqual(self.backend.clients[0].last_mode, "dev")
        self.assertTrue(self.backend.clients[0].closed)

    def test_status_loaded_but_handshake_fails(self):
        self.backend.mark_loaded(self.target)
        self.backend.hello_error = BridgeError("ERR_SELFTEST_FAILED", "self test")
        status = self.injector.status(self.target)
        self.assertTrue(status.dll_loaded)
        self.assertTrue(status.pipe_ready)
        self.assertFalse(status.handshake_ok)
        self.assertTrue(status.error.startswith(ERR_HANDSHAKE_FAILED))
        self.assertFalse(status.owned_by_session)

    def test_status_pipe_unreachable(self):
        self.backend.mark_loaded(self.target)
        self.backend.open_error = BridgeError(
            "bridge_disconnected", "no pipe"
        )
        status = self.injector.status(self.target)
        self.assertTrue(status.dll_loaded)
        self.assertFalse(status.pipe_ready)
        self.assertFalse(status.handshake_ok)
        self.assertTrue(status.error.startswith(ERR_PIPE_TIMEOUT))

    def test_status_pid_reuse_is_rejected(self):
        self.backend.add(
            TargetProcess(pid=1234, exe_path=GAME_PATH, creation_time=999, is_64bit=True)
        )
        status = self.injector.status(self.target)
        self.assertEqual(status.error, ERR_PID_REUSED)
        self.assertEqual(self.backend.open_calls, 0)

    def test_status_missing_process(self):
        self.backend.targets.clear()
        status = self.injector.status(self.target)
        self.assertEqual(status.error, ERR_TARGET_MISSING)
        self.assertEqual(self.backend.open_calls, 0)

    # -- ensure_loaded ---------------------------------------------------
    def test_ensure_loaded_reuses_loaded_instance(self):
        self.backend.mark_loaded(self.target)
        status = self.injector.ensure_loaded(self.target)
        self.assertTrue(status.handshake_ok)
        self.assertFalse(status.owned_by_session)
        self.assertEqual(self.backend.injected, [])

    def test_ensure_loaded_injects_once_then_reuses(self):
        status = self.injector.ensure_loaded(self.target)
        self.assertTrue(status.dll_loaded)
        self.assertTrue(status.pipe_ready)
        self.assertTrue(status.handshake_ok)
        self.assertTrue(status.owned_by_session)
        self.assertIsNone(status.error)
        self.assertEqual(len(self.backend.injected), 1)
        injected_target, injected_path, _timeout = self.backend.injected[0]
        self.assertEqual(injected_target.pid, 1234)
        self.assertEqual(injected_path, os.path.abspath(self.dll_path))

        again = self.injector.ensure_loaded(self.target)
        self.assertTrue(again.handshake_ok)
        self.assertTrue(again.owned_by_session)
        self.assertEqual(len(self.backend.injected), 1)

    def test_ensure_loaded_pipe_wait_timeout(self):
        self.backend.open_error = BridgeError("bridge_disconnected", "pipe absent")
        status = self.injector.ensure_loaded(self.target, timeout=3.0)
        self.assertTrue(status.dll_loaded)
        self.assertTrue(status.owned_by_session)
        self.assertEqual(status.lifecycle, "resident_unready")
        self.assertFalse(status.handshake_ok)
        self.assertEqual(status.error, ERR_PIPE_TIMEOUT)
        self.assertEqual(len(self.backend.injected), 1)
        self.assertGreaterEqual(self.backend.open_calls, 2)
        self.assertGreater(self.clock.now(), 100.0)

    def test_ensure_loaded_handshake_never_succeeds_times_out(self):
        self.backend.hello_error = BridgeError("ERR_SELFTEST_FAILED", "not ready")
        status = self.injector.ensure_loaded(self.target, timeout=2.0)
        self.assertTrue(status.owned_by_session)
        self.assertEqual(status.lifecycle, "resident_unready")
        self.assertFalse(status.handshake_ok)
        self.assertTrue(status.error.startswith(ERR_HANDSHAKE_FAILED))
        self.assertEqual(len(self.backend.injected), 1)

    def test_ensure_loaded_refuses_pid_reuse(self):
        self.backend.add(
            TargetProcess(pid=1234, exe_path=GAME_PATH, creation_time=999, is_64bit=True)
        )
        status = self.injector.ensure_loaded(self.target)
        self.assertEqual(status.error, ERR_PID_REUSED)
        self.assertEqual(self.backend.injected, [])
        self.assertEqual(self.backend.open_calls, 0)

    def test_ensure_loaded_missing_dll_file(self):
        missing = os.path.join(os.path.dirname(self.dll_path), "does-not-exist.dll")
        status = self.injector.ensure_loaded(self.target, missing)
        self.assertEqual(status.error, ERR_DLL_NOT_FOUND)
        self.assertEqual(self.backend.injected, [])

    def test_ensure_loaded_injection_failure_is_reported(self):
        self.backend.inject_error = InjectorError("OpenProcess failed")
        status = self.injector.ensure_loaded(self.target)
        self.assertTrue(status.error.startswith(injector.ERR_INJECT_FAILED))
        self.assertFalse(status.owned_by_session)

    def test_two_instances_are_kept_apart(self):
        other = self.backend.add(
            TargetProcess(pid=5678, exe_path=GAME_PATH, creation_time=150, is_64bit=True)
        )
        first_status = self.injector.ensure_loaded(self.target)
        other_status = self.injector.ensure_loaded(other)
        self.assertTrue(first_status.owned_by_session)
        self.assertTrue(other_status.owned_by_session)
        self.assertEqual(len(self.backend.injected), 2)
        self.assertIn(
            self.backend.key(self.target, injector.DEFAULT_DLL_NAME),
            self.backend.modules,
        )
        self.assertIn(
            self.backend.key(other, injector.DEFAULT_DLL_NAME),
            self.backend.modules,
        )

    # -- unload ----------------------------------------------------------
    def test_unload_refuses_foreign_instance(self):
        self.backend.mark_loaded(self.target)
        status = self.injector.unload_owned(self.target)
        self.assertEqual(status.error, ERR_NOT_OWNED)
        self.assertEqual(self.backend.open_calls, 0)
        self.assertEqual(self.backend.wait_calls, 0)
        self.assertTrue(self.backend.is_dll_loaded(self.target))

    def test_unload_only_touches_owned_instance(self):
        loaded = self.injector.ensure_loaded(self.target)
        self.assertTrue(loaded.owned_by_session)
        client_count = len(self.backend.clients)
        status = self.injector.unload_owned(self.target)
        self.assertTrue(status.handshake_ok)
        self.assertFalse(status.dll_loaded)
        self.assertFalse(status.owned_by_session)
        self.assertIsNone(status.error)
        new_clients = self.backend.clients[client_count:]
        self.assertEqual(len(new_clients), 1)
        self.assertEqual(new_clients[0].shutdown_calls, 1)
        self.assertTrue(new_clients[0].closed)
        self.assertFalse(self.backend.is_dll_loaded(self.target))
        self.assertEqual(self.backend.wait_calls, 1)

    def test_unload_after_pid_reuse_sends_no_shutdown(self):
        self.injector.ensure_loaded(self.target)
        self.backend.add(
            TargetProcess(pid=1234, exe_path=GAME_PATH, creation_time=999, is_64bit=True)
        )
        before = len(self.backend.clients)
        status = self.injector.unload_owned(self.target)
        self.assertEqual(status.error, ERR_PID_REUSED)
        self.assertEqual(len(self.backend.clients), before)
        self.assertFalse(status.owned_by_session)

    def test_unload_reports_module_wait_timeout(self):
        self.injector.ensure_loaded(self.target)
        self.backend.unload_result = False
        status = self.injector.unload_owned(self.target)
        self.assertTrue(status.dll_loaded)
        self.assertEqual(status.error, ERR_UNLOAD_TIMEOUT)
        # ISSUE-10: the module is still resident, so the session keeps ownership for a retry.
        self.assertTrue(status.owned_by_session)

    def test_unload_retries_after_cleanup_failure(self):
        loaded = self.injector.ensure_loaded(self.target)
        self.assertTrue(loaded.owned_by_session)

        self.backend.shutdown_error = BridgeError(
            "ERR_HOOK_RESTORE_FAILED", "hook restore failed"
        )
        self.backend.unload_result = False
        first = self.injector.unload_owned(self.target)
        self.assertTrue(first.dll_loaded)
        self.assertTrue(first.owned_by_session)
        self.assertTrue(first.error.startswith(injector.ERR_SHUTDOWN_FAILED))
        self.assertTrue(self.backend.is_dll_loaded(self.target))

        self.backend.shutdown_error = None
        self.backend.unload_result = True
        second = self.injector.unload_owned(self.target)
        self.assertFalse(second.dll_loaded)
        self.assertFalse(second.owned_by_session)
        self.assertIsNone(second.error)
        self.assertFalse(self.backend.is_dll_loaded(self.target))

        again = self.injector.ensure_loaded(self.target)
        self.assertTrue(again.dll_loaded)
        self.assertTrue(again.handshake_ok)
        self.assertTrue(again.owned_by_session)
        self.assertEqual(len(self.backend.injected), 2)

    def test_lifecycle_failure_states_are_distinguished(self):
        self.backend.mark_loaded(self.target)
        self.backend.hello_lifecycle = "shutting_down"
        shutting_down = self.injector.status(self.target)
        self.assertEqual(shutting_down.lifecycle, "shutting_down")
        self.assertEqual(shutting_down.error, ERR_SHUTTING_DOWN)

        self.backend.hello_lifecycle = "cleanup_failed"
        cleanup_failed = self.injector.status(self.target)
        self.assertEqual(cleanup_failed.lifecycle, "cleanup_failed")
        self.assertEqual(cleanup_failed.error, ERR_CLEANUP_FAILED)

    def test_unload_shutdown_error_is_reported(self):
        self.injector.ensure_loaded(self.target)
        self.backend.shutdown_error = BridgeError("ERR_PROTO_ERROR", "bad shutdown")
        status = self.injector.unload_owned(self.target)
        self.assertTrue(status.error.startswith(injector.ERR_SHUTDOWN_FAILED))

    # -- module level API ------------------------------------------------
    def test_module_level_api_uses_installed_backend(self):
        injector.set_backend(self.backend)
        self.backend.mark_loaded(self.target)
        self.assertEqual(injector.resolve_target(1234).pid, 1234)
        status = injector.get_injector().ensure_loaded(self.target)
        self.assertTrue(status.handshake_ok)
        # is_dll_loaded has no ownership logic and reports the module table.
        self.assertTrue(injector.is_dll_loaded(self.target))

    def test_set_backend_accepts_a_built_injector(self):
        installed = injector.set_backend(self.injector)
        self.assertIs(installed, self.injector)
        self.assertIs(injector.get_injector(), self.injector)

    def test_bridge_status_defaults(self):
        status = BridgeStatus(pid=1)
        self.assertEqual(status.pid, 1)
        self.assertFalse(status.dll_loaded)
        self.assertFalse(status.pipe_ready)
        self.assertFalse(status.handshake_ok)
        self.assertIsNone(status.level)
        self.assertIsNone(status.bridge_epoch)
        self.assertFalse(status.owned_by_session)
        self.assertIsNone(status.error)
        self.assertIsNone(status.lifecycle)


if __name__ == "__main__":
    unittest.main()