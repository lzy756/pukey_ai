# -*- coding: utf-8 -*-
"""Offline protocol tests for :mod:`pukey_ai.bridge`.

No real pipe and no game process is touched: the scripts below drive the
transport directly so framing, deadlines, reconnects and write recovery are
all deterministic.
"""

import json
import threading
import time
import unittest

from pukey_ai.bridge import (
    ERR_OUTCOME_UNKNOWN,
    ERR_PROTO_ERROR,
    ERR_TIMEOUT,
    BridgeClient,
    BridgeError,
    ConnectionClosed,
    FrameDecoder,
    PipeOpenError,
    PipeTimeout,
    PipeTransport,
    decode_frame,
    encode_frame,
    pipe_path,
    verify_server_pid,
)


def response(request_id, result=None, ok=True, error=None, version=1):
    message = {"v": version, "id": request_id, "ok": ok, "t_us": 123}
    if ok:
        message["result"] = {} if result is None else result
    else:
        message["error"] = error or {"code": "ERR_TEST", "msg": "boom", "detail": {}}
    return (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")


def hello_result(pid, level="L2", epoch="100-1"):
    return {
        "pid": pid,
        "build_id": "test-build",
        "bridge_epoch": epoch,
        "snapshot_schema": 2,
        "mode": "play",
        "level": level,
        "capabilities": ["snapshot_v2", "semantic_actions"],
        "selftest": [{"name": "fname_pool", "ok": True}],
    }


class FakeTransport(PipeTransport):
    """Scriptable named-pipe transport used instead of Win32.

    ``handler(request, transport)`` may return response bytes; a test may also
    push raw chunks or exceptions onto ``reads`` to emulate half lines,
    coalesced frames, dropped connections and timeouts.
    """

    def __init__(self, handler=None):
        self.handler = handler
        self.opens = []
        self.sent = []
        self.reads = []
        self.closed = 0
        self.open_error = None
        self.send_error = None
        self.pid = None

    def open(self, pid, timeout=5.0):
        if self.open_error is not None:
            error, self.open_error = self.open_error, None
            raise error
        self.opens.append((pid, timeout))
        self.pid = pid
        return self

    def send(self, data, timeout=5.0):
        if self.send_error is not None:
            error, self.send_error = self.send_error, None
            raise error
        self.sent.append(data)
        if self.handler is not None:
            request = json.loads(data.decode("utf-8"))
            produced = self.handler(request, self)
            if produced:
                self.reads.append(produced)
        return len(data)

    def recv(self, timeout=5.0):
        if not self.reads:
            raise ConnectionClosed("scripted transport has no data")
        item = self.reads.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed += 1

    # -- helpers ---------------------------------------------------------
    def requests(self):
        return [json.loads(item.decode("utf-8")) for item in self.sent]

    def methods(self):
        return [request["method"] for request in self.requests()]


class EchoHandler(object):
    """Responds to hello/ping and echoes other methods back."""

    def __init__(self, pid=42, level="L2", epoch="100-1"):
        self.pid = pid
        self.level = level
        self.epoch = epoch
        self.seen = []

    def __call__(self, request, transport):
        self.seen.append(request)
        method = request["method"]
        if method == "hello":
            result = hello_result(transport.pid or self.pid, self.level, self.epoch)
        elif method == "ping":
            result = {"pong": True, "gt_alive": True, "pe_calls": 1, "pe_rate_hz": 1}
        else:
            result = {"method": method, "params": request.get("params")}
        return response(request["id"], result)


def make_client(handler, pid=42, default_timeout=5.0):
    transport = FakeTransport(handler)
    client = BridgeClient(pid, transport=transport, default_timeout=default_timeout)
    return client, transport


class FrameDecoderTests(unittest.TestCase):
    def test_partial_line_is_waiting_for_newline(self):
        decoder = FrameDecoder()
        decoder.feed(b'{"a":1')
        self.assertEqual(decoder.lines(), [])
        self.assertEqual(decoder.pending(), 6)
        decoder.feed(b'}\n')
        self.assertEqual(decoder.lines(), [b'{"a":1}'])
        self.assertEqual(decoder.pending(), 0)

    def test_two_frames_in_one_chunk(self):
        decoder = FrameDecoder()
        decoder.feed(b'{"a":1}\n{"b":2}\n')
        self.assertEqual(decoder.lines(), [b'{"a":1}', b'{"b":2}'])
        self.assertEqual(decoder.pending(), 0)

    def test_multibyte_utf8_split_across_reads(self):
        text = "查验·呕吐之吻".encode("utf-8")
        decoder = FrameDecoder()
        decoder.feed(text[:4])
        self.assertEqual(decoder.lines(), [])
        decoder.feed(text[4:] + b"\n")
        lines = decoder.lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].decode("utf-8"), "查验·呕吐之吻")
        self.assertEqual(
            decode_frame(encode_frame({"name": "查验·呕吐之吻"})),
            {"name": "查验·呕吐之吻"},
        )

    def test_oversized_frame_without_newline_is_rejected(self):
        decoder = FrameDecoder(max_frame=32)
        with self.assertRaises(BridgeError) as ctx:
            decoder.feed(b"x" * 33)
        self.assertEqual(ctx.exception.code, ERR_PROTO_ERROR)

    def test_oversized_complete_frame_is_rejected(self):
        decoder = FrameDecoder(max_frame=32)
        decoder.feed(b"x" * 33 + b"\n")
        with self.assertRaises(BridgeError) as ctx:
            decoder.lines()
        self.assertEqual(ctx.exception.code, ERR_PROTO_ERROR)

    def test_invalid_json_and_utf8_are_proto_errors(self):
        with self.assertRaises(BridgeError) as ctx:
            decode_frame(b"{not json")
        self.assertEqual(ctx.exception.code, ERR_PROTO_ERROR)
        with self.assertRaises(BridgeError) as ctx:
            decode_frame(b"\xff\xfe")
        self.assertEqual(ctx.exception.code, ERR_PROTO_ERROR)

    def test_encode_frame_is_compact_utf8_json_lines(self):
        payload = encode_frame({"v": 1, "id": "x", "method": "ping", "params": {}})
        self.assertTrue(payload.endswith(b"\n"))
        self.assertEqual(payload.count(b"\n"), 1)
        self.assertIn("查验".encode("utf-8"), encode_frame({"name": "查验"}))

    def test_pipe_path(self):
        self.assertEqual(pipe_path(1234), r"\\.\pipe\pukey_bridge_1234")

    def test_server_pid_verification(self):
        verify_server_pid(1234, 1234)
        with self.assertRaises(PipeOpenError):
            verify_server_pid(2222, 1234)


class BridgeHandshakeTests(unittest.TestCase):
    def test_connect_completes_hello_and_caches_identity(self):
        handler = EchoHandler()
        client, transport = make_client(handler)
        connected = BridgeClient.connect(42, transport=transport)
        try:
            self.assertEqual(connected.pid, 42)
            self.assertEqual(connected.bridge_epoch, "100-1")
            self.assertEqual(connected.build_id, "test-build")
            self.assertEqual(connected.level, "L2")
            self.assertEqual(connected.capabilities, ["snapshot_v2", "semantic_actions"])
            self.assertEqual(connected.snapshot_schema, 2)
            self.assertEqual(transport.methods(), ["hello"])
        finally:
            connected.close()

    def test_hello_pid_mismatch_is_rejected(self):
        def handler(request, transport):
            return response(request["id"], hello_result(99))

        client, transport = make_client(handler)
        with self.assertRaises(BridgeError) as ctx:
            client.hello()
        self.assertEqual(ctx.exception.code, "pid_mismatch")
        client.close()

    def test_protocol_version_mismatch_is_rejected(self):
        def handler(request, transport):
            return response(request["id"], hello_result(42), version=2)

        client, transport = make_client(handler)
        with self.assertRaises(BridgeError) as ctx:
            client.hello()
        self.assertEqual(ctx.exception.code, ERR_PROTO_ERROR)
        client.close()

    def test_response_id_mismatch_is_rejected(self):
        def handler(request, transport):
            return response("wrong-id", hello_result(42))

        client, transport = make_client(handler)
        with self.assertRaises(BridgeError) as ctx:
            client.hello()
        self.assertEqual(ctx.exception.code, ERR_PROTO_ERROR)
        self.assertEqual(ctx.exception.detail["actual"], "wrong-id")
        self.assertNotEqual(ctx.exception.detail["expected"], "wrong-id")
        client.close()

    def test_error_envelope_becomes_bridge_error(self):
        def handler(request, transport):
            if request["method"] == "hello":
                return response(request["id"], hello_result(transport.pid))
            return response(
                request["id"],
                ok=False,
                error={
                    "code": "ERR_MODAL_BLOCKING",
                    "msg": "modal is open",
                    "detail": {"modal": "tutorial"},
                },
            )

        client, transport = make_client(handler)
        client.hello()
        with self.assertRaises(BridgeError) as ctx:
            client.ping()
        error = ctx.exception
        self.assertEqual(error.code, "ERR_MODAL_BLOCKING")
        self.assertEqual(error.msg, "modal is open")
        self.assertEqual(error.detail, {"modal": "tutorial"})
        self.assertIn("ERR_MODAL_BLOCKING", str(error))
        client.close()

    def test_non_dict_error_detail_is_wrapped(self):
        def handler(request, transport):
            if request["method"] == "hello":
                return response(request["id"], hello_result(transport.pid))
            return response(
                request["id"], ok=False, error={"code": "X", "msg": "m", "detail": 5}
            )

        client, transport = make_client(handler)
        client.hello()
        with self.assertRaises(BridgeError) as ctx:
            client.status()
        self.assertEqual(ctx.exception.detail, {"value": 5})
        client.close()


class BridgeRequestTests(unittest.TestCase):
    def test_snapshot_forwards_after_event_id(self):
        handler = EchoHandler()
        client, transport = make_client(handler)
        client.hello()
        result = client.snapshot(after_event_id=17)
        self.assertEqual(result["params"], {"after_event_id": 17})
        client.close()

    def test_inspect_merges_extra_arguments(self):
        handler = EchoHandler()
        client, transport = make_client(handler)
        client.hello()
        result = client.inspect("read", class_name="Actor")
        self.assertEqual(result["params"], {"what": "read", "class_name": "Actor"})
        client.close()

    def test_read_request_reconnects_once_and_resends(self):
        state = {"pings": 0}

        def handler(request, transport):
            method = request["method"]
            if method == "hello":
                return response(request["id"], hello_result(transport.pid))
            if method == "ping":
                state["pings"] += 1
                if state["pings"] == 1:
                    transport.reads.append(ConnectionClosed("dropped"))
                    return None
                return response(
                    request["id"], {"pong": True, "gt_alive": True, "pe_calls": 2}
                )
            return response(request["id"], {})

        client, transport = make_client(handler)
        client.hello()
        result = client.ping()
        self.assertTrue(result["pong"])
        self.assertEqual(state["pings"], 2)
        self.assertEqual(len(transport.opens), 2)
        self.assertEqual(transport.methods(), ["hello", "ping", "hello", "ping"])
        client.close()

    def test_read_request_timeout_is_bounded(self):
        def handler(request, transport):
            if request["method"] == "hello":
                return response(request["id"], hello_result(transport.pid))
            transport.reads.append(PipeTimeout("deadline"))
            return None

        client, transport = make_client(handler, default_timeout=0.25)
        client.hello()
        with self.assertRaises(BridgeError) as ctx:
            client.status()
        self.assertEqual(ctx.exception.code, ERR_TIMEOUT)
        client.close()

    def test_utf8_response_split_across_two_reads(self):
        def handler(request, transport):
            if request["method"] == "hello":
                return response(request["id"], hello_result(transport.pid))
            return None

        client, transport = make_client(handler)
        client.hello()

        def split_handler(request, transport):
            if request["method"] == "hello":
                return response(request["id"], hello_result(transport.pid))
            payload = response(request["id"], {"name": "查验"})
            transport.reads.append(payload[: len(payload) // 2])
            transport.reads.append(payload[len(payload) // 2 :])
            return None

        transport.handler = split_handler
        result = client.snapshot()
        self.assertEqual(result["name"], "查验")
        client.close()

    def test_execute_success_returns_result_with_action_id(self):
        recorded = {}

        def handler(request, transport):
            if request["method"] == "hello":
                return response(request["id"], hello_result(transport.pid))
            recorded["params"] = request["params"]
            return response(
                request["id"],
                {
                    "action_id": request["params"]["action_id"],
                    "status": "done",
                    "confirm": "applied",
                    "reason": None,
                    "spent": 0,
                    "detail": {},
                },
            )

        client, transport = make_client(handler)
        client.hello()
        result = client.execute(
            "play_card",
            {"idx": 1},
            action_id="act-7",
            allow_spend=True,
            max_cost=200,
            expect_match_id="m-1",
            expect_revision=9,
        )
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["action_id"], "act-7")
        self.assertEqual(recorded["params"]["action_id"], "act-7")
        self.assertTrue(recorded["params"]["allow_spend"])
        self.assertEqual(recorded["params"]["max_cost"], 200)
        self.assertEqual(recorded["params"]["expect_match_id"], "m-1")
        self.assertEqual(recorded["params"]["expect_revision"], 9)
        client.close()

    def test_execute_generates_unique_action_ids(self):
        handler = EchoHandler()
        client, transport = make_client(handler)
        client.hello()
        first = client.execute("skip", {})
        second = client.execute("skip", {})
        self.assertTrue(first["action_id"].startswith("act-"))
        self.assertNotEqual(first["action_id"], second["action_id"])
        client.close()

    def test_execute_disconnect_queries_action_status_without_replay(self):
        seen = []

        def handler(request, transport):
            method = request["method"]
            seen.append(method)
            if method == "hello":
                return response(request["id"], hello_result(transport.pid))
            if method == "execute":
                transport.reads.append(ConnectionClosed("lost reply"))
                return None
            if method == "action_status":
                return response(
                    request["id"],
                    {
                        "action_id": request["params"]["action_id"],
                        "status": "done",
                        "confirm": "applied",
                        "reason": None,
                        "spent": 0,
                        "detail": {"recovered": True},
                    },
                )
            return response(request["id"], {})

        client, transport = make_client(handler)
        client.hello()
        result = client.execute("confirm_board", {}, action_id="act-9")
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["action_id"], "act-9")
        self.assertEqual(seen, ["hello", "execute", "hello", "action_status"])
        self.assertEqual(transport.methods().count("execute"), 1)
        client.close()

    def test_execute_disconnect_without_recorded_result_is_outcome_unknown(self):
        seen = []

        def handler(request, transport):
            method = request["method"]
            seen.append(method)
            if method == "hello":
                return response(request["id"], hello_result(transport.pid))
            if method == "execute":
                transport.reads.append(ConnectionClosed("lost reply"))
                return None
            if method == "action_status":
                return response(
                    request["id"],
                    ok=False,
                    error={"code": "ERR_NOT_FOUND", "msg": "unknown", "detail": {}},
                )
            return response(request["id"], {})

        client, transport = make_client(handler)
        client.hello()
        with self.assertRaises(BridgeError) as ctx:
            client.execute("confirm_board", {}, action_id="act-10")
        self.assertEqual(ctx.exception.code, ERR_OUTCOME_UNKNOWN)
        self.assertEqual(ctx.exception.detail["action_id"], "act-10")
        self.assertEqual(seen, ["hello", "execute", "hello", "action_status"])
        client.close()

    def test_execute_disconnect_with_failed_reconnect_is_outcome_unknown(self):
        calls = {"execute": 0}

        def handler(request, transport):
            method = request["method"]
            if method == "hello":
                return response(request["id"], hello_result(transport.pid))
            if method == "execute":
                calls["execute"] += 1
                transport.reads.append(ConnectionClosed("lost reply"))
                return None
            return response(request["id"], {})

        client, transport = make_client(handler)
        client.hello()
        transport.open_error = ConnectionClosed("server gone")
        with self.assertRaises(BridgeError) as ctx:
            client.execute("confirm_board", {}, action_id="act-11")
        self.assertEqual(ctx.exception.code, ERR_OUTCOME_UNKNOWN)
        self.assertEqual(calls["execute"], 1)
        client.close()

    def test_invoke_is_never_replayed_after_disconnect(self):
        calls = {"invoke": 0}

        def handler(request, transport):
            method = request["method"]
            if method == "hello":
                return response(request["id"], hello_result(transport.pid))
            if method == "invoke":
                calls["invoke"] += 1
                transport.reads.append(ConnectionClosed("lost reply"))
                return None
            return response(request["id"], {})

        client, transport = make_client(handler)
        client.hello()
        with self.assertRaises(BridgeError) as ctx:
            client.invoke({"class": "Actor", "pick": "first_live"}, "K2_Gather")
        self.assertEqual(ctx.exception.code, ERR_OUTCOME_UNKNOWN)
        self.assertEqual(calls["invoke"], 1)
        self.assertEqual(transport.methods().count("invoke"), 1)
        client.close()

    def test_shutdown_tolerates_pipe_closing_before_reply(self):
        def handler(request, transport):
            if request["method"] == "hello":
                return response(request["id"], hello_result(transport.pid))
            transport.reads.append(ConnectionClosed("dll exited"))
            return None

        client, transport = make_client(handler)
        client.hello()
        result = client.shutdown()
        self.assertTrue(result["shutting_down"])
        self.assertGreaterEqual(transport.closed, 1)
        with self.assertRaises(BridgeError) as ctx:
            client.ping()
        self.assertEqual(ctx.exception.code, "closed")

    def test_close_is_idempotent_and_disables_requests(self):
        handler = EchoHandler()
        client, transport = make_client(handler)
        client.hello()
        client.close()
        client.close()
        self.assertGreaterEqual(transport.closed, 1)
        with self.assertRaises(BridgeError):
            client.status()

    def test_context_manager_closes_transport(self):
        handler = EchoHandler()
        transport = FakeTransport(handler)
        with BridgeClient(42, transport=transport) as client:
            client.hello()
        self.assertGreaterEqual(transport.closed, 1)

    def test_released_connection_replays_hello_on_next_request(self):
        handler = EchoHandler()
        transport = FakeTransport(handler)
        client = BridgeClient(42, transport=transport)
        client.hello()
        self.assertTrue(client.release_connection())
        self.assertGreaterEqual(transport.closed, 1)
        # The next RPC transparently reopens the pipe and re-handshakes.
        self.assertEqual(client.status()["method"], "status")
        self.assertEqual(transport.methods(), ["hello", "hello", "status"])
        self.assertEqual(len(transport.opens), 2)
        # A released client is still usable; close() is what makes it terminal.
        client.close()
        with self.assertRaises(BridgeError) as ctx:
            client.ping()
        self.assertEqual(ctx.exception.code, "closed")

    def test_load_bindings_requires_an_argument(self):
        handler = EchoHandler()
        client, transport = make_client(handler)
        client.hello()
        with self.assertRaises(BridgeError) as ctx:
            client.load_bindings()
        self.assertEqual(ctx.exception.code, ERR_PROTO_ERROR)
        client.close()


class ConcurrentEchoTransport(PipeTransport):
    """Replies out of order whenever two requests are in flight together.

    With a serialised ``BridgeClient`` only one request can be pending, so
    every reply matches its request id.  Without the client lock the second
    request overtakes the first reply and the old code raised
    ``ERR_PROTO_ERROR`` (and reset the decoder).
    """

    def __init__(self, pid=42, overlap_window=0.3):
        self.pid = pid
        self.overlap_window = overlap_window
        self.sent = []
        self.reads = []
        self.closed = 0
        self.opens = []
        self.max_in_flight = 0
        self._mu = threading.Lock()
        self._pending = []

    def open(self, pid, timeout=5.0):
        self.opens.append(pid)
        return self

    def close(self):
        self.closed += 1

    def send(self, data, timeout=5.0):
        request = json.loads(data.decode("utf-8"))
        with self._mu:
            self.sent.append(request)
            if request["method"] == "hello":
                self.reads.append(response(request["id"], hello_result(self.pid)))
                return len(data)
            self._pending.append(request)
            overlapped = len(self._pending) > 1
        if overlapped:
            self._flush()
            return len(data)
        # Give a concurrent caller a chance to overlap; serialised clients
        # simply wait out the window and receive their own reply.
        deadline = time.monotonic() + self.overlap_window
        while time.monotonic() < deadline:
            with self._mu:
                if len(self._pending) > 1:
                    break
                if not self._pending:
                    return len(data)  # the peer flushed our reply
            time.sleep(0.001)
        self._flush()
        return len(data)

    def _flush(self):
        with self._mu:
            pending, self._pending = self._pending, []
            if not pending:
                return
            self.max_in_flight = max(self.max_in_flight, len(pending))
            for request in reversed(pending):
                self.reads.append(
                    response(request["id"], {"method": request["method"]})
                )

    def recv(self, timeout=5.0):
        with self._mu:
            if not self.reads:
                raise ConnectionClosed("no scripted response")
            item = self.reads.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def methods(self):
        return [request["method"] for request in self.sent]


class LostWriteTransport(PipeTransport):
    """Loses the ``execute`` reply, then records the recovery traffic."""

    def __init__(self, pid=42, recovery_delay=0.2):
        self.pid = pid
        self.recovery_delay = recovery_delay
        self.sent = []
        self.reads = []
        self.closed = 0
        self.opens = 0
        self.execute_sent = threading.Event()
        self.recovery_started = threading.Event()
        self.status_sent = threading.Event()
        self._mu = threading.Lock()

    def open(self, pid, timeout=5.0):
        self.opens += 1
        return self

    def close(self):
        self.closed += 1

    def _queue(self, payload):
        with self._mu:
            self.reads.append(payload)

    def send(self, data, timeout=5.0):
        request = json.loads(data.decode("utf-8"))
        method = request["method"]
        with self._mu:
            self.sent.append(request)
        if method == "hello":
            self._queue(response(request["id"], hello_result(self.pid)))
        elif method == "execute":
            self.execute_sent.set()
            self._queue(ConnectionClosed("write reply lost"))
        elif method == "action_status":
            self.recovery_started.set()
            # Without the client lock the concurrent status() reply would be
            # queued ahead of this recovery reply.
            time.sleep(self.recovery_delay)
            self._queue(
                response(
                    request["id"],
                    {
                        "action_id": request["params"]["action_id"],
                        "status": "done",
                        "confirm": "applied",
                        "reason": None,
                        "spent": 0,
                        "detail": {"recovered": True},
                    },
                )
            )
        elif method == "status":
            self.status_sent.set()
            self._queue(response(request["id"], {"mode": "play", "level": "L2"}))
        else:
            self._queue(response(request["id"], {}))
        return len(data)

    def recv(self, timeout=5.0):
        with self._mu:
            if not self.reads:
                raise ConnectionClosed("no scripted response")
            item = self.reads.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def methods(self):
        with self._mu:
            return [request["method"] for request in self.sent]


class BridgeConcurrencyTests(unittest.TestCase):
    """ISSUE-12: one BridgeClient must serialise overlapping requests."""

    def test_same_client_serialises_concurrent_requests(self):
        transport = ConcurrentEchoTransport()
        client = BridgeClient(42, transport=transport, default_timeout=5.0)
        client.hello()
        results = {}
        errors = []
        barrier = threading.Barrier(2)

        def call(name, method):
            try:
                barrier.wait(5.0)
                results[name] = method()
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append((name, exc))

        threads = [
            threading.Thread(target=call, args=("ping", client.ping)),
            threading.Thread(target=call, args=("snapshot", client.snapshot)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)
        try:
            self.assertEqual([thread.is_alive() for thread in threads], [False, False])
            self.assertEqual(errors, [])
            self.assertEqual(results["ping"]["method"], "ping")
            self.assertEqual(results["snapshot"]["method"], "snapshot")
            # Never two requests on the wire at once, so no reply can be stolen.
            self.assertEqual(transport.max_in_flight, 1)
            self.assertEqual(sorted(transport.methods()), ["hello", "ping", "snapshot"])
        finally:
            client.close()

    def test_lost_write_recovers_original_id_while_status_waits(self):
        transport = LostWriteTransport()
        client = BridgeClient(42, transport=transport, default_timeout=5.0)
        client.hello()
        out = {}
        errors = []

        def run_execute():
            try:
                out["execute"] = client.execute(
                    "confirm_board", {}, action_id="act-21"
                )
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(("execute", exc))

        execute_thread = threading.Thread(target=run_execute)
        execute_thread.start()
        self.assertTrue(transport.execute_sent.wait(5.0))
        self.assertTrue(transport.recovery_started.wait(5.0))

        def run_status():
            try:
                out["status"] = client.status()
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(("status", exc))

        status_thread = threading.Thread(target=run_status)
        status_thread.start()
        execute_thread.join(10.0)
        status_thread.join(10.0)
        try:
            self.assertEqual(
                [execute_thread.is_alive(), status_thread.is_alive()], [False, False]
            )
            self.assertEqual(errors, [])
            self.assertEqual(out["execute"]["status"], "done")
            self.assertEqual(out["execute"]["confirm"], "applied")
            self.assertEqual(out["execute"]["action_id"], "act-21")
            self.assertEqual(out["status"]["mode"], "play")
            # The write is sent once and only the original id is queried; the
            # status call waited for recovery instead of interleaving.
            self.assertEqual(transport.methods().count("execute"), 1)
            self.assertEqual(
                transport.methods(),
                ["hello", "execute", "hello", "action_status", "status"],
            )
            self.assertTrue(transport.status_sent.is_set())
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
