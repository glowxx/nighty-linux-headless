import io
import json
import socket
import ssl
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import bridge  # noqa: E402


def _sent_code(mock_send):
    args, kwargs = mock_send.call_args
    if "code" in kwargs:
        return kwargs["code"]
    return args[2] if len(args) > 2 else 200


def _sent_body(mock_send):
    args, _ = mock_send.call_args
    body = args[0]
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    return body


def _post_handler(path, body=b"{}", headers=None):
    handler = bridge.H.__new__(bridge.H)
    handler.command = "POST"
    handler.path = path
    handler.request_version = "HTTP/1.1"
    handler.headers = {"Content-Length": str(len(body))}
    if headers:
        handler.headers.update(headers)
    handler.rfile = io.BytesIO(body)
    handler._send = mock.Mock()
    return handler


def _get_handler(path, headers=None):
    handler = bridge.H.__new__(bridge.H)
    handler.command = "GET"
    handler.path = path
    handler.request_version = "HTTP/1.1"
    handler.headers = dict(headers or {})
    handler._send = mock.Mock()
    return handler


class _FakeResponse:
    def __init__(self, body=b"{}"):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        if limit < 0:
            return self.body
        return self.body[:limit]


class BridgeRouteAndOriginTests(unittest.TestCase):
    def test_locked_control_routes_are_closed_for_exact_and_suffix_paths(self):
        paths = (
            "/rpc", "/rpc?x=1", "/rpcX", "/rpc/", "/rpc/extra",
            "/provision", "/provisionX", "/recheck_auth", "/recheck_authX",
            "/check_account", "/check_accountX", "/check_bot", "/check_botX",
        )
        payload = json.dumps({"api": 0, "method": "run", "args": []}).encode()
        for path in paths:
            with self.subTest(path=path):
                handler = _post_handler(path, payload, {
                    "Origin": "http://evil.example",
                    "Host": "panel.local:8088",
                })
                with mock.patch.object(bridge, "setup_locked", return_value=True), \
                        mock.patch.object(bridge, "add_account_active", return_value=False), \
                        mock.patch.object(bridge, "web_up", return_value=False), \
                        mock.patch.object(bridge, "panel_blocked", return_value=False), \
                        mock.patch.object(bridge.urllib.request, "urlopen",
                                          side_effect=AssertionError("stub reached")) as opened:
                    handler.do_POST()
                self.assertEqual(_sent_code(handler._send), 404, path)
                opened.assert_not_called()

    def test_control_post_rejects_cross_origin_before_dispatch(self):
        payload = json.dumps({"api": 0, "method": "run", "args": []}).encode()
        for path in ("/rpc", "/provision", "/recheck_auth", "/check_account", "/check_bot"):
            with self.subTest(path=path):
                handler = _post_handler(path, payload, {
                    "Origin": "http://evil.example",
                    "Host": "panel.local:8088",
                })
                with mock.patch.object(bridge, "setup_locked", return_value=False), \
                        mock.patch.object(bridge, "add_account_active", return_value=False), \
                        mock.patch.object(bridge.urllib.request, "urlopen",
                                          side_effect=AssertionError("handler ran")) as opened:
                    handler.do_POST()
                self.assertEqual(_sent_code(handler._send), 403, path)
                self.assertIn("origin mismatch", _sent_body(handler._send))
                opened.assert_not_called()

    def test_exact_rpc_route_with_same_origin_still_works(self):
        payload = json.dumps({"api": 0, "method": "getUserProfiles", "args": []}).encode()
        reply = b'{"ok":true,"result":{"running":false}}'
        handler = _post_handler("/rpc?trace=1", payload, {
            "Origin": "http://panel.local:8088",
            "Host": "panel.local:8088",
        })
        with mock.patch.object(bridge, "setup_locked", return_value=False), \
                mock.patch.object(bridge, "add_account_active", return_value=False), \
                mock.patch.object(bridge.urllib.request, "urlopen",
                                  return_value=_FakeResponse(reply)) as opened:
            handler.do_POST()
        self.assertEqual(_sent_code(handler._send), 200)
        self.assertEqual(_sent_body(handler._send), reply.decode())
        opened.assert_called_once()


class LockedStateMinimalTests(unittest.TestCase):
    def test_locked_state_returns_minimal_json_instead_of_404(self):
        for ready in (False, True):
            with self.subTest(ready=ready):
                handler = _get_handler("/state?since=1")
                with mock.patch.object(bridge, "setup_locked", return_value=True), \
                        mock.patch.object(bridge, "add_account_active", return_value=False), \
                        mock.patch.object(bridge, "web_up", return_value=ready), \
                        mock.patch.object(bridge, "get_state",
                                          side_effect=AssertionError("full state must not be computed")):
                    handler.do_GET()
                self.assertEqual(_sent_code(handler._send), 200)
                body = json.loads(_sent_body(handler._send))
                self.assertEqual(body, {"mode": "main", "ready": ready, "locked": True})
                for leaked in ("app_id", "cur", "events", "total", "main_idx", "username"):
                    self.assertNotIn(leaked, body)

    def test_add_account_mode_keeps_full_state_when_locked(self):
        handler = _get_handler("/state")
        with mock.patch.object(bridge, "setup_locked", return_value=True), \
                mock.patch.object(bridge, "add_account_active", return_value=True), \
                mock.patch.object(bridge, "get_state", return_value={"mode": "setup", "step": 2}) as state:
            handler.do_GET()
        self.assertEqual(_sent_code(handler._send), 200)
        self.assertEqual(json.loads(_sent_body(handler._send)), {"mode": "setup", "step": 2})
        state.assert_called_once()

    def test_loading_and_authorize_pages_use_state_fields_present_after_lock(self):
        loading = bridge.loading_page().decode("utf-8")
        self.assertIn("fetch('/state'", loading)
        self.assertIn("if(s.mode==='main') return !!s.ready;", loading)

        with mock.patch.object(bridge, "authorization_status", return_value={
            "authorize_url": "https://discord.com/oauth2/authorize?client_id=1",
            "bot_name": "Bot",
            "integration": "user",
            "app_id": "1",
        }):
            authorize = bridge.authorize_page().decode("utf-8")
        self.assertIn("jtry('/state')", authorize)
        self.assertIn("s.mode!=='authorize'&&s.mode!=='setup'", authorize)


class BridgeTlsTests(unittest.TestCase):
    def test_discord_requests_use_verified_tls_context(self):
        self.assertTrue(bridge._ctx.check_hostname)
        self.assertEqual(bridge._ctx.verify_mode, ssl.CERT_REQUIRED)
        with mock.patch.object(bridge.urllib.request, "urlopen",
                               side_effect=RuntimeError("no network in test")) as opened:
            status, payload = bridge._discord_bot_get("dummy-token", "/users/@me")
        self.assertEqual(status, -1)
        self.assertIsNone(payload)
        opened.assert_called_once()
        self.assertIs(opened.call_args.kwargs.get("context"), bridge._ctx)
        self.assertTrue(opened.call_args.kwargs["context"].check_hostname)
        self.assertEqual(opened.call_args.kwargs["context"].verify_mode, ssl.CERT_REQUIRED)


class BridgeWebSocketTests(unittest.TestCase):
    def setUp(self):
        self._threads = []
        self._sockets = []

    def tearDown(self):
        for sock in self._sockets:
            try:
                sock.close()
            except OSError:
                pass
        for proc in self._threads:
            proc.join(timeout=2)

    def _pair(self):
        a, b = socket.socketpair()
        self._sockets.extend([a, b])
        return a, b

    def _close_peer(self, sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _finish_ws_test(self, rfile, *peers):
        for sock in peers:
            self._close_peer(sock)
        for proc in list(self._threads):
            proc.join(timeout=2)
        self._threads.clear()
        rfile.close()

    def _handler(self, connection, rfile, headers=None):
        handler = bridge.H.__new__(bridge.H)
        handler.command = "GET"
        handler.path = "/socket.io/?EIO=4&transport=websocket"
        handler.request_version = "HTTP/1.1"
        handler.headers = {
            "Host": "panel.local:8088",
            "Origin": "http://panel.local:8088",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            "Sec-WebSocket-Version": "13",
            "Cookie": "session=abc",
        }
        if headers:
            handler.headers.update(headers)
        handler.connection = connection
        handler.rfile = rfile
        handler.close_connection = False
        handler._send = mock.Mock()
        return handler

    def _recv_until(self, sock, marker, suffix=b"", timeout=2.0):
        sock.settimeout(timeout)
        data = b""
        deadline = time.monotonic() + timeout
        while marker not in data or suffix not in data.split(marker, 1)[1]:
            if time.monotonic() > deadline:
                raise AssertionError("timed out waiting for %r, got %r" % (marker, data))
            chunk = sock.recv(4096)
            if not chunk:
                raise AssertionError("peer closed before %r, got %r" % (marker, data))
            data += chunk
        return data

    def test_ws_forbidden_origin_rejected_before_opening_upstream(self):
        client_peer, server_side = self._pair()
        rfile = server_side.makefile("rb")
        try:
            handler = self._handler(server_side, rfile, {
                "Origin": "http://evil.example",
                "Host": "panel.local:8088",
            })
            with mock.patch.object(bridge.socket, "create_connection") as create:
                handler._proxy_ws()
            create.assert_not_called()
            self.assertEqual(_sent_code(handler._send), 403)
        finally:
            rfile.close()

    def test_ws_without_pipelined_data_does_not_block_and_relays_both_ways(self):
        client_peer, server_side = self._pair()
        upstream_mock, upstream_peer = self._pair()
        rfile = server_side.makefile("rb")
        handler = self._handler(server_side, rfile)
        errors = []

        def run():
            try:
                handler._proxy_ws()
            except Exception as exc:
                errors.append(exc)

        try:
            with mock.patch.object(bridge.socket, "create_connection", return_value=upstream_mock):
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                self._threads.append(thread)
                request = self._recv_until(upstream_peer, b"\r\n\r\n")
                header_text = request.decode("latin-1")
                self.assertIn("GET /socket.io/?EIO=4&transport=websocket HTTP/1.1", header_text)
                self.assertIn("Host: 127.0.0.1:8090", header_text)
                self.assertIn("Origin: http://127.0.0.1:8090", header_text)
                self.assertIn("Cookie: session=abc", header_text)

                upstream_peer.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                client_peer.settimeout(2.0)
                self.assertEqual(client_peer.recv(4096),
                                 b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")

                client_peer.sendall(b"client-frame")
                upstream_peer.settimeout(2.0)
                self.assertEqual(upstream_peer.recv(4096), b"client-frame")

                upstream_peer.sendall(b"server-frame")
                self.assertEqual(client_peer.recv(4096), b"server-frame")
                client_peer.close()
                upstream_peer.close()
            self.assertFalse(errors, errors)
        finally:
            self._finish_ws_test(rfile, client_peer, upstream_peer)

    def test_ws_prebuffered_client_bytes_are_forwarded_without_loss(self):
        client_peer, server_side = self._pair()
        upstream_mock, upstream_peer = self._pair()
        request = (b"GET /socket.io/?EIO=4&transport=websocket HTTP/1.1\r\n"
                   b"Host: panel.local:8088\r\n"
                   b"Origin: http://panel.local:8088\r\n"
                   b"Upgrade: websocket\r\n"
                   b"Connection: Upgrade\r\n"
                   b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                   b"Sec-WebSocket-Version: 13\r\n\r\n"
                   b"EARLY-FRAME-DATA")
        client_peer.sendall(request)
        rfile = server_side.makefile("rb")
        # Reproduce BaseHTTPRequestHandler's header parsing: extra bytes stay
        # buffered in rfile and must reach the upstream before the relay loop.
        while True:
            line = rfile.readline()
            if line in (b"\r\n", b"\n", b""):
                break
        handler = self._handler(server_side, rfile)
        errors = []

        def run():
            try:
                handler._proxy_ws()
            except Exception as exc:
                errors.append(exc)

        try:
            with mock.patch.object(bridge.socket, "create_connection", return_value=upstream_mock):
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                self._threads.append(thread)
                data = self._recv_until(upstream_peer, b"\r\n\r\n", b"EARLY-FRAME-DATA")
                self.assertTrue(data.endswith(b"EARLY-FRAME-DATA"), data)
                client_peer.close()
                upstream_peer.close()
            self.assertFalse(errors, errors)
        finally:
            self._finish_ws_test(rfile, client_peer, upstream_peer)

    def _recv_exact(self, sock, size, timeout=3.0):
        sock.settimeout(timeout)
        data = b""
        while len(data) < size:
            chunk = sock.recv(65536)
            if not chunk:
                raise AssertionError("peer closed at %d/%d bytes" % (len(data), size))
            data += chunk
        return data

    def _prebuffered_ws_exchange(self, payload):
        client_peer, server_side = self._pair()
        upstream_mock, upstream_peer = self._pair()
        request = (b"GET /socket.io/?EIO=4&transport=websocket HTTP/1.1\r\n"
                   b"Host: panel.local:8088\r\n"
                   b"Origin: http://panel.local:8088\r\n"
                   b"Upgrade: websocket\r\n"
                   b"Connection: Upgrade\r\n"
                   b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                   b"Sec-WebSocket-Version: 13\r\n\r\n")
        rfile = server_side.makefile("rb", buffering=len(payload) + 65536)
        client_peer.sendall(request)
        while True:
            line = rfile.readline()
            if line in (b"\r\n", b"\n", b""):
                break
        # Reproduce a BufferedReader that already holds the whole payload
        # (e.g. a large pre-read) before the bridge starts relaying.
        client_peer.sendall(payload)
        self.assertEqual(len(rfile.peek(len(payload))), len(payload))
        handler = self._handler(server_side, rfile)
        errors = []

        def run():
            try:
                handler._proxy_ws()
            except Exception as exc:
                errors.append(exc)

        try:
            with mock.patch.object(bridge.socket, "create_connection", return_value=upstream_mock):
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                self._threads.append(thread)
                header = self._recv_until(upstream_peer, b"\r\n\r\n")
                header_part, first = header.split(b"\r\n\r\n", 1)
                received = bytearray(first)
                while len(received) < len(payload):
                    received.extend(self._recv_exact(
                        upstream_peer, min(65536, len(payload) - len(received))))
                self.assertEqual(bytes(received), payload)
                upstream_peer.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                client_peer.settimeout(2.0)
                self.assertEqual(
                    client_peer.recv(4096),
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                client_peer.close()
                upstream_peer.close()
            self.assertFalse(errors, errors)
        finally:
            self._finish_ws_test(rfile, client_peer, upstream_peer)

    def test_ws_70000_bytes_prebuffered_before_101_are_all_forwarded(self):
        self._prebuffered_ws_exchange(bytes(range(256)) * 273 + bytes(range(112)))


if __name__ == "__main__":
    unittest.main()
