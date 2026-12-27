"""BB-99: isolated protocol, privacy, and native policy tests."""

import ast
import contextlib
import errno
import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import native_connection as diag

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(diag.__file__).resolve()
INFO = b'INFO {"server_id":"SECRET_SENTINEL"}\r\n'
EXPECTED = diag.CONNECT + diag.PING


def bound_socket():
    for _ in range(16):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            if sock.getsockname()[1] != 4222:
                return sock
        except BaseException:
            sock.close()
            raise
        sock.close()
    raise RuntimeError("could not allocate a non-default ephemeral port")


def assert_native_connect_write(test, source):
    tree = ast.parse(source)
    ack = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_nats_publish_acked")
    writes = [n for n in ast.walk(ack) if isinstance(n, ast.Call)
              and isinstance(n.func, ast.Attribute) and n.func.attr == "write"
              and isinstance(n.func.value, ast.Name) and n.func.value.id == "f"
              and n.args and isinstance(n.args[0], ast.Constant)
              and isinstance(n.args[0].value, bytes) and n.args[0].value.startswith(b"CONNECT ")]
    test.assertEqual(len(writes), 1)
    test.assertEqual(ast.literal_eval(writes[0].args[0]), diag.CONNECT)


class Fixture:
    def __init__(self, handler):
        self.listener = bound_socket()
        self.listener.listen(1)
        self.listener.settimeout(4)
        self.port = self.listener.getsockname()[1]
        self.outbound = b""
        self.error = None
        self.handler = handler
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def _run(self):
        try:
            with self.listener:
                conn, _ = self.listener.accept()
                with conn:
                    conn.settimeout(1)
                    self.handler(conn, self)
                    while True:
                        try:
                            data = conn.recv(4096)
                        except (TimeoutError, ConnectionResetError):
                            break
                        if not data:
                            break
                        self.outbound += data
        except Exception as exc:
            self.error = exc

    def __exit__(self, *args):
        self.thread.join(5)
        if self.thread.is_alive():
            raise AssertionError("fixture failed to terminate")
        if self.error:
            raise self.error


def handshake(conn, fixture):
    conn.sendall(INFO)
    while len(fixture.outbound) < len(EXPECTED):
        data = conn.recv(len(EXPECTED) - len(fixture.outbound))
        if not data:
            raise AssertionError("premature diagnostic close")
        fixture.outbound += data


def run_fixture(handler):
    with Fixture(handler) as fixture:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = diag.main(["--port", str(fixture.port)])
    return rc, json.loads(output.getvalue()), fixture.outbound


class DiagnosticTests(unittest.TestCase):
    def assert_result(self, result, expected):
        rc, output, outbound = result
        self.assertEqual(output["result"], expected)
        self.assertEqual(rc, 0 if expected == "connected_pong" else 1)
        self.assertEqual(set(output), {"schema", "endpoint", "result"})
        self.assertEqual(output["schema"], "bloodbank.native_connection.v1")
        self.assertEqual(output["endpoint"]["host"], "127.0.0.1")
        self.assertEqual(output["endpoint"]["source"], "port_override")
        self.assertNotIn("SECRET_SENTINEL", json.dumps(output))
        self.assertTrue(outbound in (b"", EXPECTED, EXPECTED + diag.PONG), outbound)
        return outbound

    @unittest.skipUnless(hasattr(signal, "SIGSTOP") and hasattr(os, "WUNTRACED"), "requires POSIX process control")
    def test_prebuffered_pong_actual_cli(self):
        with bound_socket() as listener:
            listener.listen(1)
            listener.settimeout(5)
            proc = subprocess.Popen([sys.executable, str(SCRIPT), "--port", str(listener.getsockname()[1])],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            stopped = False
            try:
                with listener.accept()[0] as peer:
                    peer.settimeout(5)
                    os.kill(proc.pid, signal.SIGSTOP)
                    stopped = True
                    _, status = os.waitpid(proc.pid, os.WUNTRACED)
                    self.assertTrue(os.WIFSTOPPED(status))
                    peer.sendall(b"INFO {}\r\nPONG\r\n")
                    os.kill(proc.pid, signal.SIGCONT)
                    stopped = False
                    stdout, stderr = proc.communicate(timeout=5)
                    self.assertEqual(proc.returncode, 1)
                    self.assertEqual(json.loads(stdout)["result"], "protocol_error")
                    self.assertEqual(stderr, "")
                    self.assertEqual(peer.recv(4096), b"")
            finally:
                if proc.poll() is None:
                    if stopped:
                        os.kill(proc.pid, signal.SIGCONT)
                    proc.kill()
                    proc.communicate(timeout=5)

    def test_prebuffered_pong_mocked_single_receive(self):
        with mock.patch.object(diag.socket, "socket") as factory:
            sock = factory.return_value.__enter__.return_value
            sock.recv.return_value = b"INFO {}\r\nPONG\r\n"
            self.assertEqual(diag.check(12345), "protocol_error")
            sock.send.assert_not_called()

    def test_malformed_server_error_and_overflow(self):
        for frame in (b'-ERR bad\nSECRET_SENTINEL\r\n', b'-ERR bad\rSECRET_SENTINEL\r\n',
                      b'-ERR \xffSECRET_SENTINEL\r\n', b'INFO {"nested":[1e999]}\r\n',
                      b'INFO {"nested":-1e999}\r\n'):
            with self.subTest(frame=frame):
                def handler(conn, fixture):
                    conn.sendall(frame)
                self.assertEqual(self.assert_result(run_fixture(handler), "protocol_error"), b"")

    def test_terminal_parse_deadline_precedence(self):
        for kind, result in (("server_error", "server_error"), ("protocol", "protocol_error"),
                             ("tls", "unsupported_tls"), ("eof", "eof")):
            for instant in (1.0, 3.0):
                with self.subTest(kind=kind, instant=instant):
                    clock = [0.0]
                    def delayed(_line):
                        clock[0] = instant
                        if kind == "server_error":
                            return True
                        raise {"protocol": diag.ProtocolError, "tls": diag.UnsupportedTLS,
                               "eof": diag.EndOfStream}[kind]()
                    with mock.patch.object(diag.time, "monotonic", side_effect=lambda: clock[0]), \
                         mock.patch.object(diag.socket, "socket"), \
                         mock.patch.object(diag.Reader, "line", return_value=b"-ERR x\r\n"), \
                         mock.patch.object(diag, "_server_error", side_effect=delayed):
                        self.assertEqual(diag.check(12345), result if instant < 3 else "timeout")

    def test_ephemeral_allocator_skips_default_and_is_bounded(self):
        blocked, allowed = mock.Mock(), mock.Mock()
        blocked.getsockname.return_value = ("127.0.0.1", 4222)
        allowed.getsockname.return_value = ("127.0.0.1", 12345)
        with mock.patch.object(diag.socket, "socket", side_effect=[blocked, allowed]):
            self.assertIs(bound_socket(), allowed)
        blocked.close.assert_called_once()
        with mock.patch.object(diag.socket, "socket", side_effect=lambda *args: blocked):
            with self.assertRaises(RuntimeError):
                bound_socket()
        self.assertEqual(blocked.close.call_count, 17)

    def test_success_exact_outbound(self):
        def handler(conn, fixture):
            handshake(conn, fixture)
            conn.sendall(diag.PONG)
        self.assertEqual(self.assert_result(run_fixture(handler), "connected_pong"), EXPECTED)

    def test_fragment_every_boundary(self):
        for split in range(1, len(INFO)):
            with self.subTest(split=split):
                def handler(conn, fixture):
                    conn.sendall(INFO[:split])
                    conn.sendall(INFO[split:])
                    while len(fixture.outbound) < len(EXPECTED):
                        fixture.outbound += conn.recv(len(EXPECTED) - len(fixture.outbound))
                    for byte in diag.PONG:
                        conn.sendall(bytes([byte]))
                self.assert_result(run_fixture(handler), "connected_pong")

    def test_ping_ok_and_info_update(self):
        def handler(conn, fixture):
            handshake(conn, fixture)
            conn.sendall(b'PING\r\n+OK\r\nINFO {"tls_required":false}\r\n')
            while len(fixture.outbound) < len(EXPECTED) + len(diag.PONG):
                fixture.outbound += conn.recv(len(EXPECTED) + len(diag.PONG) - len(fixture.outbound))
            conn.sendall(diag.PONG)
        self.assertEqual(self.assert_result(run_fixture(handler), "connected_pong"), EXPECTED + diag.PONG)

    def test_initial_server_error_is_private(self):
        def handler(conn, fixture):
            conn.sendall(b"-ERR SECRET_SENTINEL\r\n")
        self.assertEqual(self.assert_result(run_fixture(handler), "server_error"), b"")

    def test_server_error_after_connect_is_private(self):
        def handler(conn, fixture):
            handshake(conn, fixture)
            conn.sendall(b"-ERR SECRET_SENTINEL\r\n")
        self.assert_result(run_fixture(handler), "server_error")

    def test_tls_refused_before_connect(self):
        def handler(conn, fixture):
            conn.sendall(b'INFO {"tls_required":true}\r\n')
        self.assertEqual(self.assert_result(run_fixture(handler), "unsupported_tls"), b"")

    def test_tls_update_refused(self):
        def handler(conn, fixture):
            handshake(conn, fixture)
            conn.sendall(b'INFO {"tls_required":true}\r\n')
        self.assert_result(run_fixture(handler), "unsupported_tls")

    def test_eof_initial_and_partial(self):
        for frame in (b"", b"INFO {"):
            with self.subTest(frame=frame):
                def handler(conn, fixture):
                    if frame:
                        conn.sendall(frame)
                self.assert_result(run_fixture(handler), "eof")

    def test_eof_after_connect(self):
        self.assert_result(run_fixture(handshake), "eof")

    def test_malformed_first_frames(self):
        for frame in (b'INFO []\r\n', b'INFO {\xff}\r\n', b'INFO {"a":NaN}\r\n',
                      b'INFO {"tls_required":1}\r\n', b'INFO {"tls_required":true,"tls_required":false}\r\n',
                      b'PONG\r\n', b'-ERR \r\n'):
            with self.subTest(frame=frame):
                def handler(conn, fixture):
                    conn.sendall(frame)
                self.assertEqual(self.assert_result(run_fixture(handler), "protocol_error"), b"")

    def test_unexpected_response_frames(self):
        for frame in (b'PONGextra\r\n', b'MSG x 1 4\r\n', b'-ERR\r\n', b'INFO []\r\n'):
            with self.subTest(frame=frame):
                def handler(conn, fixture):
                    handshake(conn, fixture)
                    conn.sendall(frame)
                self.assert_result(run_fixture(handler), "protocol_error")

    def test_oversized_frame(self):
        def handler(conn, fixture):
            conn.sendall(b"INFO " + b"x" * diag.MAX_FRAME)
        self.assert_result(run_fixture(handler), "protocol_error")

    def test_frame_count_limit(self):
        def handler(conn, fixture):
            handshake(conn, fixture)
            conn.sendall(b'+OK\r\n' * diag.MAX_FRAMES + diag.PONG)
        self.assert_result(run_fixture(handler), "protocol_error")

    def test_total_byte_limit(self):
        def handler(conn, fixture):
            handshake(conn, fixture)
            frame = b'INFO {"x":"' + b'x' * 8000 + b'"}\r\n'
            try:
                conn.sendall(frame * 9)
            except (BrokenPipeError, ConnectionResetError):
                pass
        self.assert_result(run_fixture(handler), "protocol_error")

    def test_timeout_is_absolute_with_drip(self):
        def handler(conn, fixture):
            for byte in b'INFO {}\r\n':
                try:
                    conn.sendall(bytes([byte]))
                except (BrokenPipeError, ConnectionResetError):
                    break
                time.sleep(0.04)
        with mock.patch.object(diag, "DEADLINE_SECONDS", 0.12):
            start = time.monotonic()
            self.assert_result(run_fixture(handler), "timeout")
            self.assertLess(time.monotonic() - start, 1.5)

    def test_late_recv_and_buffered_frame_are_rejected(self):
        clock = [0.0]
        sock = mock.Mock()
        def receive(_size):
            clock[0] = 3.0
            return diag.PONG
        sock.recv.side_effect = receive
        reader = diag.Reader(sock, 3.0)
        with mock.patch.object(diag.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(TimeoutError):
                reader.line()
            reader.buffer = diag.PONG
            with self.assertRaises(TimeoutError):
                reader.line()
        self.assertEqual(sock.recv.call_count, 1)

    def test_late_connect_and_send_are_rejected(self):
        clock = [0.0]
        with mock.patch.object(diag.time, "monotonic", side_effect=lambda: clock[0]), mock.patch.object(diag.socket, "socket") as factory:
            sock = factory.return_value.__enter__.return_value
            sock.connect.side_effect = lambda _endpoint: clock.__setitem__(0, 3.0)
            self.assertEqual(diag.check(12345), "timeout")
            sock.send.assert_not_called()
        clock[0] = 0.0
        sock = mock.Mock()
        def send_late(data):
            clock[0] = 3.0
            return len(data)
        sock.send.side_effect = send_late
        with mock.patch.object(diag.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(TimeoutError):
                diag._send(sock, b"PING\r\n", 3.0)

    def test_deadline_before_success_after_frame_parse(self):
        clock = [0.0]
        with mock.patch.object(diag.time, "monotonic", side_effect=lambda: clock[0]), mock.patch.object(diag.socket, "socket"), mock.patch.object(diag, "_send"), mock.patch.object(diag.Reader, "line") as line:
            def next_frame():
                if line.call_count == 1:
                    return b"INFO {}\r\n"
                clock[0] = 3.0
                return diag.PONG
            line.side_effect = next_frame
            self.assertEqual(diag.check(12345), "timeout")

    @unittest.skipUnless(hasattr(signal, "SIGSTOP") and hasattr(os, "WUNTRACED"), "requires POSIX process control")
    def test_real_cli_timely_and_paused_late_pong(self):
        for late in (False, True):
            with self.subTest(late=late), bound_socket() as listener:
                listener.listen(1)
                listener.settimeout(5)
                port = listener.getsockname()[1]
                self.assertNotEqual(port, 4222)
                proc = subprocess.Popen([sys.executable, str(SCRIPT), "--port", str(port)],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                stopped = False
                try:
                    with listener.accept()[0] as peer:
                        peer.settimeout(5)
                        peer.sendall(b"INFO {}\r\n")
                        outbound = b""
                        while len(outbound) < len(EXPECTED):
                            chunk = peer.recv(len(EXPECTED) - len(outbound))
                            self.assertTrue(chunk)
                            outbound += chunk
                        self.assertEqual(outbound, EXPECTED)
                        if late:
                            os.kill(proc.pid, signal.SIGSTOP)
                            stopped = True
                            _, status = os.waitpid(proc.pid, os.WUNTRACED)
                            self.assertTrue(os.WIFSTOPPED(status))
                            time.sleep(3.3)
                        peer.sendall(diag.PONG)
                        if late:
                            os.kill(proc.pid, signal.SIGCONT)
                            stopped = False
                        stdout, stderr = proc.communicate(timeout=5)
                        self.assertEqual(proc.returncode, 1 if late else 0)
                        self.assertEqual(json.loads(stdout)["result"], "timeout" if late else "connected_pong")
                        self.assertEqual(stderr, "")
                        self.assertEqual(peer.recv(4096), b"")
                finally:
                    if proc.poll() is None:
                        if stopped:
                            os.kill(proc.pid, signal.SIGCONT)
                        proc.kill()
                        proc.communicate(timeout=5)

    def test_socket_error_deadline_precedence(self):
        for stage in ("connect", "send", "recv"):
            for instant, number, expected in ((1.0, errno.ECONNRESET, "connection_error"),
                                              (1.0, errno.ECONNREFUSED, "tcp_refused"),
                                              (3.0, errno.ECONNRESET, "timeout"),
                                              (3.0, errno.ECONNREFUSED, "timeout")):
                with self.subTest(stage=stage, instant=instant, errno=number):
                    clock = [0.0]
                    with mock.patch.object(diag.time, "monotonic", side_effect=lambda: clock[0]), mock.patch.object(diag.socket, "socket") as factory:
                        sock = factory.return_value.__enter__.return_value
                        sock.recv.return_value = b"INFO {}\r\n"
                        sock.send.side_effect = lambda data: len(data)
                        def fail(*_args):
                            clock[0] = instant
                            raise OSError(number, "SECRET_SENTINEL")
                        getattr(sock, stage).side_effect = fail
                        output = io.StringIO()
                        with contextlib.redirect_stdout(output):
                            self.assertEqual(diag.main(["--port", "12345"]), 1)
                        self.assertEqual(json.loads(output.getvalue())["result"], expected)
                        self.assertNotIn("SECRET_SENTINEL", output.getvalue())

    def test_tcp_refusal_controlled_endpoint(self):
        with bound_socket() as reserved:
            port = reserved.getsockname()[1]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(diag.main(["--port", str(port)]), 1)
            self.assertEqual(json.loads(out.getvalue())["result"], "tcp_refused")

    def test_tcp_refusal_mocked(self):
        with mock.patch.object(diag.socket, "socket") as factory:
            factory.return_value.__enter__.return_value.connect.side_effect = ConnectionRefusedError(errno.ECONNREFUSED, "SECRET_SENTINEL")
            self.assertEqual(diag.check(1), "tcp_refused")

    def test_other_socket_error_is_private(self):
        with mock.patch.object(diag.socket, "socket") as factory:
            factory.return_value.__enter__.return_value.connect.side_effect = OSError(errno.EACCES, "SECRET_SENTINEL")
            self.assertEqual(diag.check(1), "connection_error")

    def test_partial_send_and_deadline(self):
        sock = mock.Mock()
        sock.send.side_effect = [1, 2, 1]
        diag._send(sock, b'abcd', time.monotonic() + 1)
        self.assertEqual([x.args[0] for x in sock.send.call_args_list], [b'abcd', b'bcd', b'd'])
        with self.assertRaises(TimeoutError):
            diag._send(sock, b'x', time.monotonic() - 1)

    def test_invalid_arguments_do_not_connect_or_echo(self):
        for args in (["--host", "SECRET_SENTINEL"], ["--port", "0"], ["--port", "65536"],
                     ["--port", "SECRET_SENTINEL"], ["--port", "9" * 5000], ["--po", "123"], ["--port"],
                     ["--help", "--bad", "SECRET_SENTINEL"], ["--bad", "SECRET_SENTINEL", "--help"]):
            with self.subTest(args=args), mock.patch.object(diag.socket, "socket") as factory:
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    self.assertEqual(diag.main(args), 2)
                factory.assert_not_called()
                self.assertEqual(json.loads(stdout.getvalue()), {"schema": "bloodbank.native_connection.v1", "endpoint": None, "result": "invalid_arguments"})
                self.assertEqual(stderr.getvalue(), "")

    def test_help_never_opens_socket(self):
        with mock.patch.object(diag.socket, "socket") as factory, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(diag.main(["--help"]), 0)
            factory.assert_not_called()
            self.assertIn("--port", out.getvalue())

    def test_default_and_override_provenance_without_socket(self):
        with mock.patch.object(diag, "check", return_value="timeout") as check:
            for args, port, source in (([], 4222, "native_default"), (["--port", "4222"], 4222, "port_override")):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(diag.main(args), 1)
                self.assertEqual(json.loads(out.getvalue())["endpoint"], {"host": "127.0.0.1", "port": port, "source": source})
                check.assert_called_with(port)

    def test_subprocess_output_privacy(self):
        def handler(conn, fixture):
            conn.sendall(b"-ERR SECRET_SENTINEL\r\n")
        with Fixture(handler) as fixture:
            proc = subprocess.run([sys.executable, str(SCRIPT), "--port", str(fixture.port)],
                                  env={"SECRET_SENTINEL": "SECRET_SENTINEL"}, capture_output=True, text=True, timeout=4)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)["result"], "server_error")
        self.assertNotIn("SECRET_SENTINEL", proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(fixture.outbound, b"")

    def test_source_policy_drift(self):
        tree = ast.parse((ROOT / "bin/bb-emit").read_text())
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
        defaults = {}
        for node in ast.walk(main):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument" and node.args and isinstance(node.args[0], ast.Constant):
                for kw in node.keywords:
                    if kw.arg == "default" and isinstance(kw.value, ast.Constant):
                        defaults[node.args[0].value] = kw.value.value
        self.assertEqual((defaults["--host"], defaults["--port"]), (diag.HOST, diag.DEFAULT_PORT))
        source = (ROOT / "bin/bb-emit").read_text()
        assert_native_connect_write(self, source)
        changed = source.replace("f.write(" + repr(diag.CONNECT) + ")",
                                 "unused = " + repr(diag.CONNECT) + "\n        f.write(b'CONNECT changed\\r\\n')", 1)
        self.assertNotEqual(changed, source)
        with self.assertRaises(AssertionError):
            assert_native_connect_write(self, changed)


if __name__ == "__main__":
    unittest.main()
