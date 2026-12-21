from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import bridge  # noqa: E402
import enforce_config  # noqa: E402

SPEC = importlib.util.spec_from_file_location("nighty_repack_overlay", SCRIPTS / "repack.py")
assert SPEC and SPEC.loader
REPACK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPACK)


def _start_stub_handler(env: dict[str, str] | None = None):
    scope: dict = {}
    with mock.patch.dict(os.environ, env or {}):
        exec(REPACK.STUB_INIT, scope)
    scope["_log"] = mock.Mock()
    with mock.patch("http.server.ThreadingHTTPServer") as server, \
            mock.patch.object(scope["threading"], "Thread") as thread:
        thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
        scope["_start_ctl"]()
    handler_type = server.call_args.args[1]
    scope["_log"].reset_mock()
    return scope, handler_type


def _sent_code(mock_send):
    call = mock_send.call_args
    if call is None:
        raise AssertionError("handler did not send a response")
    if len(call.args) > 2:
        return call.args[2]
    if len(call.args) > 1 and isinstance(call.args[1], int):
        return call.args[1]
    return call.kwargs.get("code", 200)


def _sent_body(mock_send):
    return mock_send.call_args.args[0]


def _handler_call(handler_type, method: str, path: str, payload=None):
    handler = handler_type.__new__(handler_type)
    handler.command = method
    handler.path = path
    handler.headers = {}
    handler._send = mock.Mock()
    if method == "POST":
        raw = payload if isinstance(payload, bytes) else json.dumps(payload or {}).encode()
        handler.headers = {"Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        handler.do_POST()
    else:
        handler.do_GET()
    call = handler._send.call_args
    code = call.args[1] if len(call.args) > 1 else call.kwargs.get("code", 200)
    return call.args[0], code, handler


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class _FakeResponse:
    def __init__(self, body: bytes = b"{}", status: int = 200):
        self.body = body
        self.status = status
        self.headers = {}
        self.read_limits: list[int] = []

    def read(self, limit: int = -1) -> bytes:
        self.read_limits.append(limit)
        if limit is None or limit < 0:
            return self.body
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class StubOverlayTests(unittest.TestCase):
    def test_events_ring_uses_absolute_seq_since_and_truncation_metadata(self) -> None:
        scope, H = _start_stub_handler({
            "NIGHTY_STUB_EVENTS_MAX": "3",
            "NIGHTY_STUB_EVENTS_MAX_BYTES": "100000",
        })
        for i in range(5):
            scope["_emit"]("tick", n=i)
        scope["_emit"]("tick", n=0)  # 6th event -> ring keeps seq 3,4,5? env=3 -> seq 3,4,5
        body, code, _ = _handler_call(H, "GET", "/bridge/events?since=0")
        self.assertEqual(code, 200)
        seqs = [e["seq"] for e in body["events"]]
        self.assertEqual(seqs, [3, 4, 5])
        self.assertEqual(body["total"], 6)
        self.assertEqual(body["oldest_seq"], 3)
        self.assertEqual(body["latest_seq"], 5)
        self.assertTrue(body["truncated"])

        body, _, _ = _handler_call(H, "GET", "/bridge/events?since=4")
        self.assertEqual([e["seq"] for e in body["events"]], [4, 5])
        self.assertFalse(body["truncated"])
        body, _, _ = _handler_call(H, "GET", "/bridge/events?since=1")
        self.assertEqual([e["seq"] for e in body["events"]], [3, 4, 5])
        self.assertTrue(body["truncated"])
        body, _, _ = _handler_call(H, "GET", "/bridge/events?since=99")
        self.assertEqual(body["events"], [])
        self.assertEqual(body["latest_seq"], 5)
        body, _, _ = _handler_call(H, "GET", "/bridge/events?since=nonsense")
        self.assertEqual([e["seq"] for e in body["events"]], [3, 4, 5])

    def test_event_byte_budget_caps_stored_payload_and_evicts_oldest(self) -> None:
        scope, H = _start_stub_handler({
            "NIGHTY_STUB_EVENTS_MAX": "100",
            "NIGHTY_STUB_EVENTS_MAX_BYTES": "4096",
            "NIGHTY_STUB_EVENT_STR_MAX": "256",
        })
        for i in range(20):
            scope["_emit"]("evaluate_js", uid="master", script=("x" * 700) + str(i))
        self.assertLessEqual(scope["_ev_bytes"], 4096)
        self.assertLess(len(scope["_events"]), 20)
        body, _, _ = _handler_call(H, "GET", "/bridge/events?since=0")
        self.assertGreater(body["oldest_seq"], 0)
        self.assertTrue(body["truncated"])
        self.assertTrue(all(len(e.get("script", "")) <= 256 + 32 for e in body["events"]))
        self.assertTrue(all(e.get("_truncated") for e in body["events"]))

    def test_rejected_event_does_not_consume_seq_or_move_latest_seq(self) -> None:
        scope, H = _start_stub_handler({
            "NIGHTY_STUB_EVENTS_MAX": "10",
            "NIGHTY_STUB_EVENTS_MAX_BYTES": "64",
            "NIGHTY_STUB_EVENT_STR_MAX": "4096",
        })
        huge = {f"k{i}": "x" * 200 for i in range(10)}
        scope["_emit"]("huge", **huge)
        self.assertEqual(scope["_events"], [], "oversized event must be rejected")
        self.assertEqual(scope["_ev_next_seq"], 0, "rejected event must not consume seq")

        scope["_emit"]("small", n=1)
        body, code, _ = _handler_call(H, "GET", "/bridge/events?since=0")
        self.assertEqual(code, 200)
        self.assertEqual([e["seq"] for e in body["events"]], [0])
        self.assertEqual(body["oldest_seq"], 0)
        self.assertEqual(body["latest_seq"], 0, "latest_seq must name a stored event")
        self.assertEqual(body["total"], 1)
        self.assertFalse(body["truncated"])

    def test_master_url_survives_event_ring_truncation(self) -> None:
        scope, H = _start_stub_handler({
            "NIGHTY_STUB_EVENTS_MAX": "3",
            "NIGHTY_STUB_EVENTS_MAX_BYTES": "100000",
        })
        master = scope["Window"]("master", "Nighty", url="https://panel.local/loading")
        popup = scope["Window"]("win2", "Create app", url="https://discord.com/popup")
        scope["windows"].extend([master, popup])
        master.load_url("https://panel.local/main")
        for _ in range(6):
            popup.load_url("https://discord.com/app")
        body, _, _ = _handler_call(H, "GET", "/bridge/events?since=0")
        self.assertEqual(body["current_url"], "https://discord.com/app")
        self.assertEqual(body["master_url"], "https://panel.local/main")
        self.assertNotIn("https://panel.local/main", [e.get("url") for e in body["events"]])
        self.assertTrue(body["truncated"])

    def test_async_overload_is_503_and_never_reports_started(self) -> None:
        scope, H = _start_stub_handler({
            "NIGHTY_STUB_QUEUE_MAX": "2",
            "NIGHTY_STUB_RPC_WAIT": "0.15",
        })
        api = types.SimpleNamespace(run=mock.Mock(return_value="done"))
        scope["_JS_API"].append(api)
        first, code, _ = _handler_call(H, "POST", "/api/call",
                                       {"api": 0, "method": "run", "async": True})
        self.assertEqual(code, 200)
        self.assertTrue(first["started"])
        second, code, _ = _handler_call(H, "POST", "/api/call",
                                        {"api": 0, "method": "run", "async": True})
        self.assertEqual(code, 503)
        self.assertFalse(second["ok"])
        self.assertTrue(second["overloaded"])
        self.assertNotIn("started", second)
        self.assertEqual(scope["_taskq"].qsize(), 1)

        started = time.monotonic()
        third, code, _ = _handler_call(H, "POST", "/api/call",
                                       {"api": 0, "method": "run", "timeout": 60})
        elapsed = time.monotonic() - started
        self.assertEqual(code, 200)
        self.assertTrue(third["running"])
        self.assertNotIn("result", third)
        self.assertLess(elapsed, 1.0, "stub ignored its bounded wait contract")
        self.assertEqual(scope["_taskq"].qsize(), 2)

        fourth, code, _ = _handler_call(H, "POST", "/api/call",
                                        {"api": 0, "method": "run", "timeout": 1})
        self.assertEqual(code, 503)
        self.assertFalse(fourth["ok"])
        api.run.assert_not_called()

    def test_async_flood_reserves_queue_room_for_sync_rpc(self) -> None:
        scope, H = _start_stub_handler({
            "NIGHTY_STUB_QUEUE_MAX": "4",
            "NIGHTY_STUB_RPC_WAIT": "0.1",
        })
        api = types.SimpleNamespace(run=mock.Mock(return_value="done"))
        scope["_JS_API"].append(api)
        for _ in range(3):
            body, code, _ = _handler_call(H, "POST", "/api/call",
                                          {"api": 0, "method": "run", "async": True})
            self.assertEqual(code, 200)
            self.assertTrue(body["started"])
        body, code, _ = _handler_call(H, "POST", "/api/call",
                                      {"api": 0, "method": "run", "async": True})
        self.assertEqual(code, 503)
        self.assertFalse(body["ok"])
        self.assertEqual(scope["_taskq"].qsize(), 3)
        body, code, _ = _handler_call(H, "POST", "/api/call",
                                      {"api": 0, "method": "run", "timeout": 0.1})
        self.assertEqual(code, 200)
        self.assertTrue(body["running"])
        self.assertEqual(scope["_taskq"].qsize(), 4)

    def test_client_disconnect_is_contained_and_repeated_logs_are_throttled(self) -> None:
        scope, H = _start_stub_handler({"NIGHTY_STUB_LOG_REPEAT": "30"})
        handler = H.__new__(H)
        handler.close_connection = False
        handler.send_response = mock.Mock(side_effect=BrokenPipeError("gone"))
        for _ in range(8):
            handler._send({"ok": True})
        self.assertTrue(handler.close_connection)
        self.assertEqual(scope["_log"].call_count, 1)

    def test_async_concurrency_cannot_race_into_sync_reserve(self) -> None:
        scope, H = _start_stub_handler({
            "NIGHTY_STUB_QUEUE_MAX": "4",
            "NIGHTY_STUB_RPC_WAIT": "0.1",
        })
        api = types.SimpleNamespace(run=mock.Mock(return_value="done"))
        scope["_JS_API"].append(api)
        barrier = threading.Barrier(12)
        accepted = []
        lock = threading.Lock()

        def flood():
            barrier.wait(timeout=5)
            body, code, _ = _handler_call(H, "POST", "/api/call",
                                          {"api": 0, "method": "run", "async": True})
            with lock:
                accepted.append((code, body))

        threads = [threading.Thread(target=flood) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
        started = [body for code, body in accepted if code == 200 and body.get("started")]
        self.assertEqual(len(started), 3, accepted)
        self.assertEqual(sum(1 for code, _ in accepted if code == 503), 9)
        self.assertEqual(scope["_taskq"].qsize(), 3)

        body, code, _ = _handler_call(H, "POST", "/api/call",
                                      {"api": 0, "method": "run", "timeout": 1})
        self.assertEqual(code, 200)
        self.assertTrue(body["running"])
        self.assertEqual(scope["_taskq"].qsize(), 4)
        body, code, _ = _handler_call(H, "POST", "/api/call",
                                      {"api": 0, "method": "run", "timeout": 1})
        self.assertEqual(code, 503)
        self.assertTrue(body["overloaded"])

    def test_request_body_limit_is_enforced_without_reading_it(self) -> None:
        scope, H = _start_stub_handler({"NIGHTY_STUB_MAX_REQUEST_BYTES": "2048"})
        handler = H.__new__(H)
        handler.command = "POST"
        handler.path = "/api/call"
        handler.headers = {"Content-Length": "4096"}
        handler.rfile = io.BytesIO(b"x" * 4096)
        handler._send = mock.Mock()
        handler.do_POST()
        self.assertEqual(_sent_code(handler._send), 413)
        self.assertFalse(handler._send.call_args.args[0]["ok"])
        self.assertTrue(handler.close_connection)
        self.assertEqual(handler.rfile.tell(), 0)

        handler.headers = {"Content-Length": "-1"}
        handler.close_connection = False
        handler.do_POST()
        self.assertEqual(_sent_code(handler._send), 400)

    def test_live_stub_server_enforces_concurrency_and_queue_limits(self) -> None:
        port = _free_port()
        scope: dict = {}
        env = {
            "NIGHTY_STUB_PORT": str(port),
            "NIGHTY_STUB_MAX_CONCURRENT": "2",
            "NIGHTY_STUB_QUEUE_MAX": "3",
            "NIGHTY_STUB_RPC_WAIT": "0.35",
            "NIGHTY_STUB_LOG_REPEAT": "30",
        }
        with mock.patch.dict(os.environ, env):
            exec(REPACK.STUB_INIT, scope)
        scope["_log"] = mock.Mock()
        scope["_JS_API"].append(types.SimpleNamespace(run=lambda *a: "ok"))
        scope["_start_ctl"]()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("stub control server did not start")

        def request(method: str, path: str, body: bytes | None = None):
            req = urllib.request.Request(
                "http://127.0.0.1:%d%s" % (port, path), data=body, method=method,
                headers={"Content-Type": "application/json"} if body is not None else {})
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                try:
                    raw = exc.read()
                finally:
                    try: exc.close()
                    except Exception: pass
                try:
                    return exc.code, json.loads(raw.decode())
                except Exception:
                    return exc.code, raw.decode()

        async_body = json.dumps({"api": 0, "method": "run", "async": True}).encode()
        for _ in range(2):
            status, reply = request("POST", "/api/call", async_body)
            self.assertEqual(status, 200)
            self.assertTrue(reply["started"])
        status, reply = request("POST", "/api/call", async_body)
        self.assertEqual(status, 503)
        self.assertFalse(reply["ok"])
        self.assertTrue(reply["overloaded"])

        result: list = []

        def slow_sync():
            body = json.dumps({"api": 0, "method": "run", "timeout": 10}).encode()
            result.append(request("POST", "/api/call", body))

        thr = threading.Thread(target=slow_sync)
        thr.start()
        time.sleep(0.1)
        # One concurrency slot is held by the waiting sync call; the second
        # still serves a lightweight request (no false overload on /api/methods).
        status, methods = request("GET", "/api/methods")
        self.assertEqual(status, 200, methods)
        self.assertIn("apis", methods)
        thr.join(timeout=5)
        self.assertFalse(thr.is_alive())
        self.assertEqual(result[0][0], 200)
        self.assertTrue(result[0][1]["running"])

        # Hold every server worker slot with idle, incomplete HTTP requests;
        # the next request must be rejected immediately without spawning work.
        held = []
        try:
            for _ in range(2):
                held.append(socket.create_connection(("127.0.0.1", port), timeout=1))
            overloaded = None
            for _ in range(20):
                status, overload = request("GET", "/api/methods")
                if status == 503:
                    overloaded = overload
                    break
                time.sleep(0.02)
            self.assertIsNotNone(overloaded)
            self.assertFalse(overload["ok"])
            self.assertTrue(overload["overloaded"])
        finally:
            for sock in held:
                sock.close()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status, methods = request("GET", "/api/methods")
            if status == 200:
                break
            time.sleep(0.05)
        self.assertEqual(status, 200, methods)
        self.assertIn("apis", methods)


class BridgeOverlayTests(unittest.TestCase):
    def setUp(self) -> None:
        bridge._log_state.clear()
        bridge._state_sf_slot[0] = None
        bridge._web_up_cache.update({"t": 0.0, "v": False})

    def _bridge_handler(self, method: str, path: str, body: bytes = b"{}"):
        handler = bridge.H.__new__(bridge.H)
        handler.command = method
        handler.path = path
        handler.headers = {}
        handler._send = mock.Mock()
        if method == "POST":
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
        return handler

    def test_timeout_contract_stub_answers_before_bridge_clients(self) -> None:
        scope, _ = _start_stub_handler()
        self.assertGreater(scope["_REQUEST_TIMEOUT"], scope["_RPC_WAIT"])
        self.assertGreater(bridge.RPC_PROXY_TIMEOUT, bridge.STUB_RPC_WAIT)
        self.assertGreater(bridge.STUB_CALL_TIMEOUT, bridge.STUB_RPC_WAIT)
        self.assertGreater(bridge.REQUEST_TIMEOUT, bridge.RPC_PROXY_TIMEOUT)
        self.assertGreater(bridge.REQUEST_TIMEOUT, bridge.PROXY_TIMEOUT)
        self.assertGreater(bridge.STUB_GET_TIMEOUT, 0)
        wait = bridge.STUB_RPC_WAIT
        clamped = json.loads(bridge._rpc_request_body(
            json.dumps({"api": 0, "method": "m", "args": [], "timeout": wait * 10}).encode()))
        self.assertLessEqual(clamped["timeout"], wait)
        kept = json.loads(bridge._rpc_request_body(
            json.dumps({"api": 0, "method": "m", "args": [], "timeout": 2}).encode()))
        self.assertEqual(kept["timeout"], 2)
        self.assertEqual(bridge._rpc_request_body(b"not json"), b"not json")

    def test_stub_get_rejects_oversized_response(self) -> None:
        fake = _FakeResponse(b"x" * 100)
        with mock.patch.object(bridge, "STUB_MAX_BYTES", 32), \
                mock.patch("urllib.request.urlopen", return_value=fake):
            with self.assertRaises(ValueError):
                bridge.stub_get("/bridge/events?since=0")
        self.assertEqual(fake.read_limits, [33])

    def test_events_endpoint_bounds_stub_read_and_reports_errors(self) -> None:
        fake = _FakeResponse(b"x" * 100)
        with mock.patch.object(bridge, "STUB_MAX_BYTES", 32), \
                mock.patch("urllib.request.urlopen", return_value=fake):
            handler = self._bridge_handler("GET", "/events?since=0")
            handler.headers = {}
            handler.do_GET()
        body = _sent_body(handler._send)
        code = _sent_code(handler._send)
        self.assertEqual(code, 502)
        self.assertFalse(json.loads(body)["ok"])
        self.assertEqual(fake.read_limits, [33])

        with mock.patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")):
            handler = self._bridge_handler("GET", "/events?since=1")
            handler.headers = {}
            handler.do_GET()
        self.assertEqual(_sent_code(handler._send), 504)
        self.assertFalse(json.loads(_sent_body(handler._send))["ok"])

    def test_rpc_success_preserves_onboarding_payload_and_result(self) -> None:
        payload = json.dumps({"api": 0, "method": "getUserProfiles", "args": [],
                              "timeout": 60, "async": False}).encode()
        reply = b'{"ok":true,"result":{"running":false},"note":"unchanged"}'
        fake = _FakeResponse(reply)
        with mock.patch.object(bridge, "setup_locked", return_value=False), \
                mock.patch("urllib.request.urlopen", return_value=fake) as opened:
            handler = self._bridge_handler("POST", "/rpc", payload)
            handler.do_POST()
        sent = json.loads(opened.call_args.args[0].data.decode())
        self.assertEqual(sent["method"], "getUserProfiles")
        self.assertEqual(sent["args"], [])
        self.assertFalse(sent["async"])
        self.assertLessEqual(sent["timeout"], bridge.STUB_RPC_WAIT)
        self.assertEqual(_sent_body(handler._send), reply)
        self.assertEqual(_sent_code(handler._send), 200)

    def test_rpc_http_errors_are_forwarded_and_logged_at_a_bounded_rate(self) -> None:
        payload = json.dumps({"api": 0, "method": "run", "args": [], "timeout": 30}).encode()
        error_body = b'{"ok":false,"error":"boom"}'

        def raise_http_error(*a, **k):
            raise urllib.error.HTTPError("http://stub", 500, "err", {}, io.BytesIO(error_body))

        stderr = io.StringIO()
        with mock.patch.object(bridge, "setup_locked", return_value=False), \
                mock.patch("urllib.request.urlopen", side_effect=raise_http_error), \
                mock.patch("sys.stderr", new=stderr):
            for _ in range(12):
                handler = self._bridge_handler("POST", "/rpc", payload)
                handler.do_POST()
                self.assertEqual(_sent_body(handler._send), error_body)
                self.assertEqual(_sent_code(handler._send), 500)
        lines = [ln for ln in stderr.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("[rpc-error]", lines[0])
        self.assertIn("boom", lines[0])

    def test_rpc_upstream_timeout_returns_json_504(self) -> None:
        payload = json.dumps({"api": 0, "method": "run", "args": []}).encode()
        stderr = io.StringIO()
        with mock.patch.object(bridge, "setup_locked", return_value=False), \
                mock.patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")), \
                mock.patch("sys.stderr", new=stderr):
            handler = self._bridge_handler("POST", "/rpc", payload)
            handler.do_POST()
        args = handler._send.call_args.args
        code = args[2] if len(args) > 2 else handler._send.call_args.kwargs.get("code")
        self.assertEqual(code, 504)
        self.assertFalse(json.loads(args[0])["ok"])

    def test_get_state_coalesces_simultaneous_reads_without_persistent_cache(self) -> None:
        calls = []
        calls_lock = threading.Lock()

        def fake_stub_get(path: str):
            with calls_lock:
                calls.append(path)
            time.sleep(0.15)
            if path.startswith("/bridge/events"):
                return {"events": [], "total": 7, "current_url": "https://discord.com/popup",
                        "master_url": "https://panel.local/main",
                        "oldest_seq": 5, "latest_seq": 6, "truncated": True}
            return {"apis": [{"index": 0, "type": "MainApi", "methods": []}]}

        barrier = threading.Barrier(4)
        results = []

        def worker():
            barrier.wait(timeout=5)
            results.append(bridge.get_state())

        with mock.patch.object(bridge, "stub_get", side_effect=fake_stub_get), \
                mock.patch.object(bridge, "saved_app_id", return_value="123"), \
                mock.patch.object(bridge, "_read_verify", return_value=None), \
                mock.patch.object(bridge, "setup_locked", return_value=True), \
                mock.patch.object(bridge, "web_up", return_value=False):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(len(results), 4)
            self.assertTrue(all(r["cur"] == "https://panel.local/main" for r in results))
            self.assertTrue(all(r["mode"] == "main" and r["total"] == 7 for r in results))
            self.assertEqual(calls.count("/bridge/events?since=0"), 1)
            self.assertEqual(calls.count("/api/methods"), 1)
            self.assertEqual(len(calls), 2)
            bridge.get_state()
            self.assertEqual(len(calls), 4, "single-flight must not become a persistent cache")

    def test_state_readers_are_bounded_when_the_owner_stalls(self) -> None:
        bridge._state_sf_slot[0] = None
        release = threading.Event()
        calls = []
        calls_lock = threading.Lock()
        results = []

        def fake_compute():
            with calls_lock:
                calls.append(1)
                index = len(calls)
            if index == 1:
                release.wait(timeout=5)
                return {"cur": "owner"}
            return {"cur": "follower"}

        try:
            with mock.patch.object(bridge, "_compute_state", side_effect=fake_compute), \
                    mock.patch.object(bridge, "STATE_FOLLOWER_WAIT", 0.2):
                owner = threading.Thread(target=lambda: results.append(bridge.get_state()))
                owner.start()
                deadline = time.monotonic() + 2
                while len(calls) < 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(calls), 1, "owner did not enter _compute_state")

                follower = threading.Thread(target=lambda: results.append(bridge.get_state()))
                started = time.monotonic()
                follower.start()
                follower.join(timeout=2)
                elapsed = time.monotonic() - started
                self.assertFalse(follower.is_alive(), "state reader blocked on a stalled owner")
                release.set()
                owner.join(timeout=5)
                self.assertFalse(owner.is_alive(), "owner thread did not finish")
        finally:
            release.set()
            bridge._state_sf_slot[0] = None
        self.assertLess(elapsed, 1.5, "bounded reader wait exceeded its budget")
        self.assertIn({"cur": "follower"}, results)
        self.assertEqual(len(calls), 2)

    def test_web_up_probe_is_single_flight(self) -> None:
        created = []

        class FakeSocket:
            def settimeout(self, _):
                pass
            def connect(self, _):
                time.sleep(0.05)
            def close(self):
                pass

        def factory(*a, **k):
            created.append(1)
            return FakeSocket()

        barrier = threading.Barrier(6)
        results = []

        def worker():
            barrier.wait(timeout=5)
            results.append(bridge.web_up())

        with mock.patch.object(bridge.socket, "socket", side_effect=factory):
            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        self.assertEqual(results, [True] * 6)
        self.assertEqual(len(created), 1)

    def test_bridge_server_rejects_overload_without_spawning_work(self) -> None:
        server = object.__new__(bridge._BoundedBridgeServer)
        server._slots = threading.BoundedSemaphore(1)
        server._slots.acquire()
        request = mock.Mock()
        server.shutdown_request = mock.Mock()
        bridge._BoundedBridgeServer.process_request(server, request, ("127.0.0.1", 1))
        sent = request.sendall.call_args.args[0]
        self.assertIn(b"503 Service Unavailable", sent)
        self.assertIn(b'"overloaded":true', sent)
        server.shutdown_request.assert_called_once_with(request)

    def test_bridge_post_body_limit_is_enforced_without_reading_it(self) -> None:
        handler = self._bridge_handler("POST", "/rpc", b"x" * 4096)
        handler.headers = {"Content-Length": "4096"}
        handler.close_connection = False
        with mock.patch.object(bridge, "BRIDGE_MAX_REQUEST_BYTES", 1024):
            handler.do_POST()
        self.assertEqual(_sent_code(handler._send), 413)
        self.assertFalse(json.loads(_sent_body(handler._send))["ok"])
        self.assertTrue(handler.close_connection)
        self.assertEqual(handler.rfile.tell(), 0)

    def test_enforce_stub_call_coordinates_wait_and_bounds_read(self) -> None:
        fake = _FakeResponse(b'{"ok": true, "result": {"running": false}}')
        with mock.patch.object(enforce_config, "env", return_value="12345"), \
                mock.patch("urllib.request.urlopen", return_value=fake) as opened:
            result = enforce_config._stub_call("getUserProfiles")
        self.assertEqual(result, {"ok": True, "result": {"running": False}})
        self.assertEqual(opened.call_args.kwargs["timeout"], 8.0)
        sent = json.loads(opened.call_args.args[0].data.decode())
        self.assertGreater(sent["timeout"], 0)
        self.assertLess(sent["timeout"], 8.0)
        self.assertEqual(fake.read_limits, [1024 * 1024 + 1])

        oversized = _FakeResponse(b"x" * 200)
        with mock.patch.object(enforce_config, "env", return_value="12345"), \
                mock.patch.dict(os.environ, {"ENFORCE_STUB_MAX_BYTES": "16"}), \
                mock.patch("urllib.request.urlopen", return_value=oversized):
            self.assertIsNone(enforce_config._stub_call("getUserProfiles"))


class OverlayWiringTests(unittest.TestCase):
    def test_overlay_guards_are_present_in_sources(self) -> None:
        repack_text = (SCRIPTS / "repack.py").read_text(encoding="utf-8")
        for needle in ("NIGHTY_STUB_EVENTS_MAX_BYTES", "oldest_seq", "master_url",
                       "NIGHTY_STUB_QUEUE_MAX", "_TASKQ_ASYNC_LIMIT",
                       "NIGHTY_STUB_MAX_CONCURRENT", "_BoundedSrv", "_log_rl",
                       "_taskq_async_lock", "NIGHTY_STUB_MAX_REQUEST_BYTES"):
            self.assertIn(needle, repack_text)
        bridge_text = (SCRIPTS / "bridge.py").read_text(encoding="utf-8")
        for needle in ("_read_limited", "BRIDGE_MAX_CONCURRENT",
                       "_BoundedBridgeServer", "_rpc_request_body",
                       "RPC_PROXY_TIMEOUT", "_log_rl", "_state_sf_lock",
                       "BRIDGE_MAX_REQUEST_BYTES"):
            self.assertIn(needle, bridge_text)
        guard_text = (SCRIPTS / "webui_guard.py").read_text(encoding="utf-8")
        self.assertIn("suppressed_err", guard_text)
        enforce_text = (SCRIPTS / "enforce_config.py").read_text(encoding="utf-8")
        self.assertIn('"timeout": stub_wait', enforce_text)


if __name__ == "__main__":
    unittest.main()
