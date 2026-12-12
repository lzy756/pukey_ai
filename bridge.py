# -*- coding: utf-8 -*-
"""Named Pipe JSON-Lines RPC client for ``pukey_bridge.dll``.

The DLL listens on ``\\\\.\\pipe\\pukey_bridge_<pid>`` and speaks one UTF-8
JSON object per ``\\n`` terminated line, as documented in ``docs/BRIDGE.md``.

Only the Python standard library and ``ctypes`` are used.  The transport is
behind :class:`PipeTransport` so every protocol edge case can be unit-tested
without a game process or a DLL:

* partial lines and several frames coalesced into one read;
* UTF-8 multi-byte sequences split across reads;
* a hard 4 MiB frame limit;
* response id / protocol version validation;
* one finite request deadline;
* exactly one reconnect for read-only requests;
* **no blind replay of mutating requests** -- after a lost ``execute`` the
  client asks ``action_status`` once and otherwise reports
  ``outcome_unknown``.
"""

import ctypes
import itertools
import json
import os
import threading
import time
import uuid
from ctypes import wintypes

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 4 * 1024 * 1024
PIPE_NAME_TEMPLATE = r"\\.\pipe\pukey_bridge_%d"

# Client-side reason codes (the DLL uses the ERR_* codes from docs/BRIDGE.md).
ERR_PROTO_ERROR = "proto_error"
ERR_TIMEOUT = "timeout"
ERR_BRIDGE_DISCONNECTED = "bridge_disconnected"
ERR_OUTCOME_UNKNOWN = "outcome_unknown"
ERR_PID_MISMATCH = "pid_mismatch"
ERR_CLOSED = "closed"
ERR_NOT_FOUND = "ERR_NOT_FOUND"

_DEFAULT_TIMEOUT = 5.0
_PIPE_BUFFER = 1 << 16

_ERROR_FILE_NOT_FOUND = 2
_ERROR_ACCESS_DENIED = 5
_ERROR_BROKEN_PIPE = 109
_ERROR_PIPE_NOT_CONNECTED = 233
_ERROR_NO_DATA = 232
_ERROR_PIPE_BUSY = 231
_ERROR_IO_PENDING = 997
_ERROR_OPERATION_ABORTED = 995
_ERROR_BAD_LENGTH = 24
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_WAIT_FAILED = 0xFFFFFFFF
_INFINITE = 0xFFFFFFFF

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class BridgeError(Exception):
    """Protocol level failure carrying a stable ``code`` from docs/BRIDGE.md."""

    def __init__(self, code, msg="", detail=None):
        self.code = code
        self.msg = msg or code
        self.detail = {} if detail is None else detail
        super(BridgeError, self).__init__("%s: %s" % (self.code, self.msg))


class TransportError(Exception):
    """Base class for failures reported by a :class:`PipeTransport`."""


class PipeTimeout(TransportError):
    """No complete response arrived before the transport deadline."""


class ConnectionClosed(TransportError):
    """The pipe was closed (or the server disconnected) mid-request."""


class PipeOpenError(TransportError):
    """The named pipe could not be opened or failed validation."""


class PipeTransport(object):
    """Minimal transport contract used by :class:`BridgeClient`.

    Implementations must be safe to ``close()`` and re-``open()`` on the same
    object: the client reuses one transport instance across a reconnect.
    """

    def open(self, pid, timeout=_DEFAULT_TIMEOUT):
        raise NotImplementedError

    def send(self, data, timeout=_DEFAULT_TIMEOUT):
        raise NotImplementedError

    def recv(self, timeout=_DEFAULT_TIMEOUT):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


def encode_frame(message):
    """Serialize one protocol message as UTF-8 JSON plus a trailing newline."""
    try:
        text = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise BridgeError(ERR_PROTO_ERROR, "cannot serialize request: %s" % exc)
    payload = text.encode("utf-8") + b"\n"
    if len(payload) > MAX_FRAME_BYTES:
        raise BridgeError(ERR_PROTO_ERROR, "request frame exceeds %d bytes" % MAX_FRAME_BYTES)
    return payload


def decode_frame(line):
    """Decode one line (without its newline) into a protocol message dict."""
    if len(line) > MAX_FRAME_BYTES:
        raise BridgeError(ERR_PROTO_ERROR, "response frame exceeds %d bytes" % MAX_FRAME_BYTES)
    try:
        message = json.loads(line.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise BridgeError(ERR_PROTO_ERROR, "response is not valid UTF-8: %s" % exc)
    except ValueError as exc:
        raise BridgeError(ERR_PROTO_ERROR, "response is not valid JSON: %s" % exc)
    if not isinstance(message, dict):
        raise BridgeError(ERR_PROTO_ERROR, "response is not a JSON object")
    return message


class FrameDecoder(object):
    """Incremental UTF-8 JSON-Lines decoder.

    Frames are split on the single byte ``0x0A``.  UTF-8 continuation bytes
    never contain ``0x0A``, so splitting before decoding is safe even when a
    read ends in the middle of a multi-byte character.
    """

    def __init__(self, max_frame=MAX_FRAME_BYTES):
        self.max_frame = int(max_frame)
        self._buf = bytearray()

    def reset(self):
        del self._buf[:]

    def feed(self, data):
        if not data:
            return
        self._buf.extend(data)
        if len(self._buf) > self.max_frame and self._buf.find(b"\n") < 0:
            raise BridgeError(
                ERR_PROTO_ERROR,
                "frame exceeds %d bytes without a line terminator" % self.max_frame,
            )

    def lines(self):
        """Return every complete line currently buffered (without newlines)."""
        out = []
        while True:
            index = self._buf.find(b"\n")
            if index < 0:
                break
            line = bytes(self._buf[:index])
            del self._buf[: index + 1]
            if len(line) > self.max_frame:
                raise BridgeError(
                    ERR_PROTO_ERROR,
                    "frame of %d bytes exceeds the %d byte limit"
                    % (len(line), self.max_frame),
                )
            if line.endswith(b"\r"):
                line = line[:-1]
            out.append(line)
        return out

    def pending(self):
        return len(self._buf)


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


if os.name == "nt":
    _k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPDWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _k32.ReadFile.restype = wintypes.BOOL
    _k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.LPDWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _k32.WriteFile.restype = wintypes.BOOL
    _k32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_OVERLAPPED),
        wintypes.LPDWORD,
        wintypes.BOOL,
    ]
    _k32.GetOverlappedResult.restype = wintypes.BOOL
    _k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
    _k32.CancelIoEx.restype = wintypes.BOOL
    _k32.CreateEventW.argtypes = [
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    _k32.CreateEventW.restype = wintypes.HANDLE
    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.WaitForSingleObject.restype = wintypes.DWORD
    _k32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _k32.WaitNamedPipeW.restype = wintypes.BOOL
    _k32.GetNamedPipeServerProcessId.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.ULONG),
    ]
    _k32.GetNamedPipeServerProcessId.restype = wintypes.BOOL


def _timeout_ms(timeout):
    if timeout is None:
        return _INFINITE
    milliseconds = int(float(timeout) * 1000.0)
    if milliseconds < 0:
        milliseconds = 0
    if milliseconds > 0xFFFFFFFE:
        milliseconds = 0xFFFFFFFE
    return milliseconds


def pipe_path(pid):
    """Named pipe path used by the DLL for ``pid``."""
    return PIPE_NAME_TEMPLATE % int(pid)


def verify_server_pid(actual_pid, expected_pid):
    """Raise when a pipe handle is not served by the expected process.

    This is a pure helper so the PID check is testable offline; the real
    transport calls it right after ``GetNamedPipeServerProcessId``.
    """
    if expected_pid is None:
        return
    if int(actual_pid) != int(expected_pid):
        raise PipeOpenError(
            "pipe server pid %d does not match expected pid %d"
            % (int(actual_pid), int(expected_pid))
        )


class Win32PipeTransport(PipeTransport):
    """Real Win32 named-pipe transport using cancellable overlapped I/O.

    Every read/write waits on an overlapped event with a finite timeout.  On
    timeout the pending I/O is cancelled with ``CancelIoEx`` and *drained*
    before the buffers and event are released, so no dangling pointer is left
    in the kernel.
    """

    def __init__(self):
        self.handle = None
        self.pid = None
        self.server_pid = None
        self._path = None

    # -- lifecycle -------------------------------------------------------
    def open(self, pid, timeout=_DEFAULT_TIMEOUT):
        if os.name != "nt":
            raise PipeOpenError("Win32 named pipes are only available on Windows")
        self.close()
        pid = int(pid)
        path = pipe_path(pid)
        deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
        while True:
            handle = _k32.CreateFileW(
                path,
                _GENERIC_READ | _GENERIC_WRITE,
                0,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_OVERLAPPED,
                None,
            )
            if handle not in (None, 0, _INVALID_HANDLE_VALUE):
                break
            error = ctypes.get_last_error()
            remaining = deadline - time.monotonic()
            if error == _ERROR_PIPE_BUSY:
                _k32.WaitNamedPipeW(path, _timeout_ms(max(0.0, remaining)))
            elif error in (_ERROR_FILE_NOT_FOUND, _ERROR_PIPE_NOT_CONNECTED, _ERROR_NO_DATA):
                if remaining <= 0:
                    raise PipeOpenError("pipe %s is not ready (error %d)" % (path, error))
                time.sleep(min(0.02, remaining))
            elif error == _ERROR_ACCESS_DENIED:
                raise PipeOpenError("access denied opening %s" % path)
            else:
                raise PipeOpenError("CreateFileW(%s) failed: %d" % (path, error))
            if remaining <= 0:
                raise PipeOpenError("timed out opening pipe %s" % path)
        self.handle = handle
        self.pid = pid
        self._path = path
        server_pid = wintypes.ULONG(0)
        if not _k32.GetNamedPipeServerProcessId(handle, ctypes.byref(server_pid)):
            error = ctypes.get_last_error()
            self.close()
            raise PipeOpenError("GetNamedPipeServerProcessId failed: %d" % error)
        self.server_pid = int(server_pid.value)
        try:
            verify_server_pid(self.server_pid, pid)
        except PipeOpenError:
            self.close()
            raise
        return self

    def close(self):
        handle, self.handle = self.handle, None
        self.server_pid = None
        if handle not in (None, 0, _INVALID_HANDLE_VALUE):
            try:
                _k32.CloseHandle(handle)
            except (OSError, ValueError):
                pass

    # -- overlapped primitives ------------------------------------------
    def _io(self, writer, data, size, timeout, what):
        event = _k32.CreateEventW(None, True, False, None)
        if not event:
            raise PipeOpenError("CreateEventW failed: %d" % ctypes.get_last_error())
        overlapped = _OVERLAPPED()
        overlapped.hEvent = event
        transferred = wintypes.DWORD(0)
        try:
            if writer:
                buffer = ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p)
                ok = _k32.WriteFile(
                    self.handle,
                    buffer,
                    wintypes.DWORD(size),
                    ctypes.byref(transferred),
                    ctypes.byref(overlapped),
                )
            else:
                buffer = ctypes.cast(data, ctypes.c_void_p)
                ok = _k32.ReadFile(
                    self.handle,
                    buffer,
                    wintypes.DWORD(size),
                    ctypes.byref(transferred),
                    ctypes.byref(overlapped),
                )
            if not ok:
                error = ctypes.get_last_error()
                if error == _ERROR_OPERATION_ABORTED:
                    raise ConnectionClosed("%s was cancelled" % what)
                if error == _ERROR_BROKEN_PIPE:
                    raise ConnectionClosed("pipe closed during %s" % what)
                if error != _ERROR_IO_PENDING:
                    raise ConnectionClosed("%s failed: %d" % (what, error))
                result = _k32.WaitForSingleObject(event, _timeout_ms(timeout))
                if result != _WAIT_OBJECT_0:
                    _k32.CancelIoEx(self.handle, ctypes.byref(overlapped))
                    drained = wintypes.DWORD(0)
                    # Wait for the cancellation so buffer/OVERLAPPED lifetime
                    # is safe before returning to Python.
                    _k32.GetOverlappedResult(
                        self.handle, ctypes.byref(overlapped), ctypes.byref(drained), True
                    )
                    if result == _WAIT_TIMEOUT:
                        raise PipeTimeout("%s timed out after %.3fs" % (what, float(timeout or 0.0)))
                    raise ConnectionClosed("%s wait failed: %d" % (what, result))
            ok = _k32.GetOverlappedResult(
                self.handle, ctypes.byref(overlapped), ctypes.byref(transferred), False
            )
            if not ok:
                error = ctypes.get_last_error()
                if error == _ERROR_BROKEN_PIPE:
                    raise ConnectionClosed("pipe closed during %s" % what)
                if error == _ERROR_OPERATION_ABORTED:
                    raise ConnectionClosed("%s was cancelled" % what)
                raise ConnectionClosed("%s completion failed: %d" % (what, error))
            return int(transferred.value)
        finally:
            _k32.CloseHandle(event)

    # -- transport contract ---------------------------------------------
    def send(self, data, timeout=_DEFAULT_TIMEOUT):
        if not self.handle:
            raise ConnectionClosed("pipe is not open")
        deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
        total = 0
        while total < len(data):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PipeTimeout("write timed out after %d/%d bytes" % (total, len(data)))
            chunk = data[total:]
            written = self._io(True, chunk, len(chunk), remaining, "WriteFile")
            if written <= 0:
                raise ConnectionClosed("WriteFile wrote no data")
            total += written
        return total

    def recv(self, timeout=_DEFAULT_TIMEOUT):
        if not self.handle:
            raise ConnectionClosed("pipe is not open")
        buffer = ctypes.create_string_buffer(_PIPE_BUFFER)
        count = self._io(False, buffer, _PIPE_BUFFER, timeout, "ReadFile")
        if count <= 0:
            raise ConnectionClosed("server closed the pipe")
        return buffer.raw[:count]


class BridgeClient(object):
    """JSON-Lines RPC client bound to one game process.

    ``connect()`` opens the pipe and performs the ``hello`` handshake.  A
    client can also be built around an injected :class:`PipeTransport` for
    tests; ``hello()`` is then called explicitly.
    """

    def __init__(
        self,
        pid=None,
        *,
        transport=None,
        transport_factory=None,
        clock=None,
        default_timeout=_DEFAULT_TIMEOUT
    ):
        self.pid = pid
        self.bridge_epoch = None
        self.build_id = None
        self.capabilities = []
        self.level = None
        self.snapshot_schema = None
        self.mode = None
        self.allow_spend = False
        self.selftest = []
        self.default_timeout = float(default_timeout)
        # ISSUE-12: one re-entrant lock serialises every request, reconnect,
        # decoder access and close on this client.  ``execute`` recovers by
        # reconnecting and querying ``action_status`` from inside its own
        # critical section, which RLock permits without deadlocking.
        self._lock = threading.RLock()
        self._transport = transport
        self._factory = transport_factory or (lambda pid, timeout: Win32PipeTransport())
        self._clock = clock or time.monotonic
        self._ids = itertools.count(1)
        self._decoder = FrameDecoder()
        self._connected = False
        self._closed = False
        self._needs_hello = False

    # -- construction ----------------------------------------------------
    @classmethod
    def connect(
        cls,
        pid,
        *,
        mode="play",
        allow_spend=False,
        timeout=_DEFAULT_TIMEOUT,
        transport=None,
        transport_factory=None
    ):
        """Connect to ``\\\\.\\pipe\\pukey_bridge_<pid>`` and run ``hello``.

        The returned client has ``pid``, ``bridge_epoch``, ``build_id``,
        ``capabilities`` and ``level`` populated.  The whole operation shares
        one deadline.
        """
        client = cls(pid, transport=transport, transport_factory=transport_factory)
        with client._lock:
            deadline = client._deadline(timeout)
            try:
                client._ensure_open(deadline)
                client.hello(mode=mode, allow_spend=allow_spend, timeout=client._remaining(deadline))
            except Exception:
                client.close()
                raise
        return client

    @classmethod
    def open(cls, pid, *, timeout=_DEFAULT_TIMEOUT, transport=None, transport_factory=None):
        """Open the pipe without handshaking (used by the injector)."""
        client = cls(pid, transport=transport, transport_factory=transport_factory)
        with client._lock:
            deadline = client._deadline(timeout)
            try:
                client._ensure_open(deadline)
            except Exception:
                client.close()
                raise
        return client

    # -- deadline helpers ------------------------------------------------
    def _deadline(self, timeout=None):
        value = self.default_timeout if timeout is None else float(timeout)
        if value < 0:
            value = 0.0
        return self._clock() + value

    def _remaining(self, deadline):
        return max(0.0, deadline - self._clock())

    def _next_id(self):
        return "py-%d-%d" % (os.getpid(), next(self._ids))

    # -- connection management -------------------------------------------
    def _ensure_open(self, deadline):
        with self._lock:
            if self._closed:
                raise BridgeError(ERR_CLOSED, "client is closed")
            if self._connected:
                return
            if self._transport is None:
                try:
                    self._transport = self._factory(self.pid, self._remaining(deadline))
                except TransportError as exc:
                    raise BridgeError(ERR_BRIDGE_DISCONNECTED, str(exc))
            try:
                self._transport.open(self.pid, self._remaining(deadline))
            except PipeTimeout as exc:
                raise BridgeError(ERR_BRIDGE_DISCONNECTED, "pipe open timed out: %s" % exc)
            except TransportError as exc:
                raise BridgeError(ERR_BRIDGE_DISCONNECTED, "cannot open bridge pipe: %s" % exc)
            self._decoder = FrameDecoder()
            self._connected = True
            if self._needs_hello:
                # ISSUE-12: a connection released by the idle REPL was torn
                # down server-side, so the fresh pipe needs a new hello
                # before any RPC.  Do it here so the caller stays unaware.
                self._needs_hello = False
                mode = self.mode or "play"
                try:
                    result, _request_id = self._exchange(
                        self._hello_message(mode, self.allow_spend), deadline
                    )
                    self._apply_hello(result, mode)
                except ConnectionClosed as exc:
                    self._needs_hello = True
                    self._reset_stream()
                    raise BridgeError(
                        ERR_BRIDGE_DISCONNECTED, "reconnect hello failed: %s" % exc
                    )
                except PipeTimeout:
                    self._needs_hello = True
                    self._reset_stream()
                    raise BridgeError(ERR_BRIDGE_DISCONNECTED, "reconnect hello timed out")
                except Exception:
                    self._needs_hello = True
                    self._reset_stream()
                    raise

    def _hello_message(self, mode, allow_spend):
        params = {"mode": mode}
        if allow_spend:
            params["allow_spend"] = True
        return {
            "v": PROTOCOL_VERSION,
            "id": self._next_id(),
            "method": "hello",
            "params": params,
        }

    def _reset_stream(self):
        with self._lock:
            self._connected = False
            self._decoder = FrameDecoder()

    def _close_transport(self):
        with self._lock:
            transport, self._transport = self._transport, None
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            self._reset_stream()

    def _reconnect(self, deadline):
        """Drop the pipe, reopen it and repeat the ``hello`` handshake once."""
        with self._lock:
            self._needs_hello = False
            if self._transport is not None:
                try:
                    self._transport.close()
                except Exception:
                    pass
            self._reset_stream()
            self._ensure_open(deadline)
            mode = self.mode or "play"
            message = self._hello_message(mode, self.allow_spend)
            try:
                result, _request_id = self._exchange(message, deadline)
            except ConnectionClosed as exc:
                self._reset_stream()
                raise BridgeError(ERR_BRIDGE_DISCONNECTED, "reconnect hello failed: %s" % exc)
            except PipeTimeout:
                self._reset_stream()
                raise BridgeError(ERR_BRIDGE_DISCONNECTED, "reconnect hello timed out")
            self._apply_hello(result, mode)

    # -- wire primitives -------------------------------------------------
    def _send(self, payload, deadline):
        with self._lock:
            total = 0
            length = len(payload)
            while total < length:
                remaining = self._remaining(deadline)
                if remaining <= 0:
                    raise PipeTimeout("write deadline expired after %d/%d bytes" % (total, length))
                chunk = payload[total:]
                written = self._transport.send(chunk, remaining)
                if written is None:
                    written = len(chunk)
                if written <= 0:
                    raise ConnectionClosed("transport wrote no data")
                total += written
            return total

    def _await(self, request_id, deadline):
        with self._lock:
            while True:
                for line in self._decoder.lines():
                    message = decode_frame(line)
                    self._check_envelope(message)
                    response_id = message.get("id")
                    if response_id != request_id:
                        self._reset_stream()
                        raise BridgeError(
                            ERR_PROTO_ERROR,
                            "response id %r does not match request id %r"
                            % (response_id, request_id),
                            {"expected": request_id, "actual": response_id},
                        )
                    return message
                remaining = self._remaining(deadline)
                if remaining <= 0:
                    raise PipeTimeout("request %s timed out" % request_id)
                chunk = self._transport.recv(remaining)
                if not chunk:
                    raise ConnectionClosed("pipe returned no data")
                self._decoder.feed(chunk)

    @staticmethod
    def _check_envelope(message):
        if not isinstance(message, dict):
            raise BridgeError(ERR_PROTO_ERROR, "response is not an object")
        version = message.get("v")
        if version != PROTOCOL_VERSION:
            raise BridgeError(
                ERR_PROTO_ERROR,
                "unsupported protocol version %r (expected %d)"
                % (version, PROTOCOL_VERSION),
            )
        if "id" not in message:
            raise BridgeError(ERR_PROTO_ERROR, "response has no id")
        if "ok" not in message:
            raise BridgeError(ERR_PROTO_ERROR, "response has no ok flag")

    @staticmethod
    def _unwrap(message):
        if message.get("ok") is True:
            result = message.get("result")
            return {} if result is None else result
        error = message.get("error")
        if not isinstance(error, dict):
            raise BridgeError(ERR_PROTO_ERROR, "error response without an error object")
        code = error.get("code") or ERR_PROTO_ERROR
        msg = error.get("msg") or ""
        detail = error.get("detail")
        if detail is None:
            detail = {}
        elif not isinstance(detail, dict):
            detail = {"value": detail}
        raise BridgeError(code, msg, detail)

    def _exchange(self, message, deadline):
        with self._lock:
            request_id = message.get("id")
            payload = encode_frame(message)
            self._send(payload, deadline)
            response = self._await(request_id, deadline)
            return self._unwrap(response), request_id

    def _request(self, method, params=None, *, timeout=None, kind="read", recover=None):
        """Send one request inside a single deadline.

        ``kind`` is ``"read"`` for replay-safe requests (one reconnect and
        retry) or ``"write"`` for mutating requests (never replayed).  A
        ``recover`` callback may translate a lost write into a query of the
        original result (``execute`` -> ``action_status``).

        ISSUE-12: the whole send / await / reconnect / recover sequence runs
        under ``self._lock`` so another thread on the same client can never
        steal this request's response frame or corrupt the decoder.
        """
        with self._lock:
            deadline = self._deadline(timeout)
            retried = False
            while True:
                try:
                    self._ensure_open(deadline)
                except BridgeError:
                    raise
                message = {
                    "v": PROTOCOL_VERSION,
                    "id": self._next_id(),
                    "method": method,
                    "params": {} if params is None else params,
                }
                try:
                    result, _request_id = self._exchange(message, deadline)
                    return result
                except ConnectionClosed:
                    if kind == "read" and not retried:
                        retried = True
                        self._reconnect(deadline)
                        continue
                    if recover is not None:
                        return recover(deadline)
                    raise BridgeError(
                        ERR_OUTCOME_UNKNOWN,
                        "%s lost its connection after being sent; outcome unknown" % method,
                        {"method": method},
                    )
                except PipeTimeout:
                    self._reset_stream()
                    if recover is not None and self._remaining(deadline) > 0:
                        return recover(deadline)
                    if kind == "write":
                        raise BridgeError(
                            ERR_OUTCOME_UNKNOWN,
                            "%s timed out after being sent; outcome unknown" % method,
                            {"method": method},
                        )
                    raise BridgeError(
                        ERR_TIMEOUT,
                        "%s timed out within the request deadline" % method,
                        {"method": method},
                    )

    # -- handshake -------------------------------------------------------
    def hello(self, mode="play", allow_spend=None, timeout=None):
        """Perform (or repeat) the ``hello`` handshake and cache its result."""
        with self._lock:
            self._needs_hello = False
            deadline = self._deadline(timeout)
            self._ensure_open(deadline)
            spend = self.allow_spend if allow_spend is None else bool(allow_spend)
            message = self._hello_message(mode, spend)
            try:
                result, _request_id = self._exchange(message, deadline)
            except ConnectionClosed as exc:
                self._reset_stream()
                raise BridgeError(ERR_BRIDGE_DISCONNECTED, "hello connection lost: %s" % exc)
            except PipeTimeout:
                self._reset_stream()
                raise BridgeError(ERR_TIMEOUT, "hello timed out")
            self.allow_spend = spend
            self._apply_hello(result, mode)
            return result

    def _apply_hello(self, result, mode):
        if not isinstance(result, dict):
            raise BridgeError(ERR_PROTO_ERROR, "hello result is not an object")
        hello_pid = result.get("pid")
        if hello_pid is None:
            raise BridgeError(ERR_PROTO_ERROR, "hello result has no pid")
        if self.pid is not None and int(hello_pid) != int(self.pid):
            raise BridgeError(
                ERR_PID_MISMATCH,
                "bridge pid %s does not match requested pid %s" % (hello_pid, self.pid),
                {"expected": int(self.pid), "actual": hello_pid},
            )
        self.pid = int(hello_pid)
        self.bridge_epoch = result.get("bridge_epoch")
        self.build_id = result.get("build_id")
        capabilities = result.get("capabilities")
        self.capabilities = list(capabilities) if isinstance(capabilities, list) else []
        self.level = result.get("level")
        self.snapshot_schema = result.get("snapshot_schema")
        self.mode = result.get("mode") or mode
        selftest = result.get("selftest")
        self.selftest = list(selftest) if isinstance(selftest, list) else []
        return result

    # -- read-only RPC ---------------------------------------------------
    def ping(self, timeout=None):
        with self._lock:
            return self._request("ping", {}, timeout=timeout, kind="read")

    def status(self, timeout=None):
        with self._lock:
            return self._request("status", {}, timeout=timeout, kind="read")

    def snapshot(self, *, after_event_id=None, timeout=None):
        with self._lock:
            return self._request(
                "snapshot",
                {"after_event_id": after_event_id},
                timeout=timeout,
                kind="read",
            )

    def action_status(self, action_id, timeout=None):
        with self._lock:
            return self._request(
                "action_status", {"action_id": action_id}, timeout=timeout, kind="read"
            )

    def inspect(self, what="widgets", **kwargs):
        with self._lock:
            params = {"what": what}
            params.update(kwargs)
            return self._request("inspect", params, kind="read")

    def trace_poll(self, since=0, max_events=500):
        with self._lock:
            return self._request(
                "trace_poll", {"since": since, "max": max_events}, kind="read"
            )

    # -- mutating RPC ----------------------------------------------------
    def execute(
        self,
        action,
        args=None,
        *,
        action_id=None,
        allow_spend=False,
        max_cost=None,
        expect_match_id=None,
        expect_revision=None,
        timeout=None
    ):
        """Submit one semantic action exactly once.

        If the connection drops after submission, the request is *never*
        replayed.  The client reconnects, queries ``action_status`` once and
        either returns that recorded outcome or raises
        :class:`BridgeError` with code ``outcome_unknown``.
        """
        action_id = action_id or "act-%s" % uuid.uuid4().hex
        params = {
            "action_id": action_id,
            "action": action,
            "args": {} if args is None else args,
            "allow_spend": bool(allow_spend),
            "max_cost": max_cost,
            "expect_match_id": expect_match_id,
            "expect_revision": expect_revision,
        }

        def recover(deadline):
            return self._recover_action(action_id, deadline)

        # ISSUE-12: submission plus the lost-reply recovery (reconnect and a
        # query of the *original* action_id) stay in one critical section, so
        # a concurrent snapshot/status cannot capture the recovery reply.
        with self._lock:
            result = self._request(
                "execute", params, timeout=timeout, kind="write", recover=recover
            )
            if isinstance(result, dict):
                result.setdefault("action_id", action_id)
            return result

    def _recover_action(self, action_id, deadline):
        with self._lock:
            try:
                self._reconnect(deadline)
                result, _request_id = self._exchange(
                    {
                        "v": PROTOCOL_VERSION,
                        "id": self._next_id(),
                        "method": "action_status",
                        "params": {"action_id": action_id},
                    },
                    deadline,
                )
                return result
            except Exception as exc:
                detail = {"action_id": action_id}
                if isinstance(exc, BridgeError):
                    detail["reason"] = exc.code
                    detail["message"] = exc.msg
                else:
                    detail["reason"] = str(exc)
                raise BridgeError(
                    ERR_OUTCOME_UNKNOWN,
                    "action %s was sent but its outcome could not be confirmed" % action_id,
                    detail,
                )

    def invoke(self, obj, func, params=None, allow_side_effects=False, timeout=None):
        with self._lock:
            return self._request(
                "invoke",
                {
                    "obj": obj,
                    "func": func,
                    "params": {} if params is None else params,
                    "allow_side_effects": bool(allow_side_effects),
                },
                timeout=timeout,
                kind="write",
            )

    def trace_start(self, **kwargs):
        with self._lock:
            return self._request("trace_start", kwargs, kind="write")

    def trace_stop(self):
        with self._lock:
            return self._request("trace_stop", {}, kind="write")

    def load_bindings(self, path=None, bindings=None, timeout=None):
        with self._lock:
            if path is None and bindings is None:
                raise BridgeError(ERR_PROTO_ERROR, "load_bindings needs path or bindings")
            params = {"path": path} if path is not None else {"bindings": bindings}
            return self._request("load_bindings", params, timeout=timeout, kind="write")

    def shutdown(self, timeout=None):
        """Ask the DLL to disable hooks and exit.

        The DLL normally closes the pipe before replying, so a closed pipe
        after the request has been written is treated as success.
        """
        deadline = self._deadline(timeout)
        with self._lock:
            try:
                self._ensure_open(deadline)
                self._exchange(
                    {
                        "v": PROTOCOL_VERSION,
                        "id": self._next_id(),
                        "method": "shutdown",
                        "params": {},
                    },
                    deadline,
                )
            except (ConnectionClosed, PipeTimeout):
                pass
            finally:
                self.close()
        return {"shutting_down": True}

    # -- lifecycle -------------------------------------------------------
    def release_connection(self):
        """Close the pipe transport but keep this client reusable.

        ISSUE-12: an idle long-lived client (REPL) must not monopolise the
        single-instance pipe.  Unlike :meth:`close`, this does not mark the
        client closed, so the next request reopens the pipe and replays the
        ``hello`` handshake through :meth:`_ensure_open`.  It never touches
        the injected DLL.
        """
        with self._lock:
            if self._closed:
                return False
            if self._transport is not None:
                try:
                    self._transport.close()
                except Exception:
                    pass
            self._reset_stream()
            self._needs_hello = True
            return True

    def close(self):
        with self._lock:
            self._closed = True
            self._close_transport()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
