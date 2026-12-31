"""Real hub processes: a restart mid-queue publishes every queued hook exactly once by event id (DW-55).

Two real hubs share one activated socket and one receipt journal, as systemd runs them. The first is
stopped while one publisher has already put its event on the wire (the broker has not answered) and
three more are queued behind the single publish slot. The second hub replays all four from the publish
spool. The fake broker records every PUB frame, so the assertions read the wire, not the hub's own books.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections import Counter

import pytest

from test_hub import CLIENT, HUB
from test_socket_activation import PYTHON_313, activated_process

sys.path.insert(0, str(HUB.parent))
from publish_spool import publish_event_id  # noqa: E402
from receipts import ReceiptStore  # noqa: E402

CALLS = [f"toolu_proc_{n}" for n in range(4)]


class Broker:
    """A NATS stand-in: records every PUB and sends PubAck when allowed."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.frames: list[dict] = []
        self.lock = threading.Lock()
        self.acknowledge = threading.Event()
        self.closed = False
        self.thread = threading.Thread(target=self.accept, daemon=True)
        self.thread.start()

    def accept(self) -> None:
        while not self.closed:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(10)
            try:
                conn.sendall(b'INFO {"server_id":"restart-test"}\r\n')
                frame = bytearray()
                while b"PING\r\n" not in frame:
                    data = conn.recv(65536)
                    if not data:
                        return
                    frame.extend(data)
                wire = bytes(frame)
                header = wire.index(b"PUB ")
                start = wire.index(b"\r\n", header) + 2
                size = int(wire[header:start].split()[-1])
                with self.lock:
                    self.frames.append(json.loads(wire[start:start + size]))
                if self.acknowledge.wait(9):
                    inbox = wire.split(b"SUB ", 1)[1].split(b" ", 1)[0]
                    ack = b'{"stream":"BLOODBANK_EVENTS","seq":1}'
                    conn.sendall(b"MSG " + inbox + b" 1 " + str(len(ack)).encode() + b"\r\n" + ack + b"\r\n")
            except (OSError, ValueError):
                return

    def seen(self) -> list[dict]:
        with self.lock:
            return list(self.frames)

    def close(self) -> None:
        self.closed = True
        self.acknowledge.set()
        self.sock.close()


def wait_until(predicate, timeout, what):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"never happened: {what}")
        time.sleep(0.05)


@pytest.mark.skipif(not PYTHON_313, reason="the activated hub needs Python 3.13 like the live unit")
def test_a_real_restart_mid_queue_publishes_each_hook_once_by_event_id(tmp_path):
    path = tmp_path / "activated.sock"
    (tmp_path / "handlers.toml").write_text("")
    broker = Broker()
    env = {"HOOK_HUB_PUBLISH": "true", "HOOK_HUB_PUBLISH_SLOTS": "1", "HOOK_HUB_OBSERVATIONS_PUBLISH": "false",
           "BLOODBANK_ENABLED": "true", "BLOODBANK_ASM": "false",
           "BLOODBANK_NATS_HOST": "127.0.0.1", "BLOODBANK_NATS_PORT": str(broker.port),
           "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    client_env = {**os.environ, "BB_HOOK_SOCKET": str(path)}
    client_env.pop("BB_HOOK_HUB", None)
    first = second = None
    try:
        with socket.socket(socket.AF_UNIX) as owned:
            owned.bind(str(path))
            owned.listen(16)
            first = activated_process(tmp_path, owned, env)
            for call in CALLS:
                payload = json.dumps({"session_id": "restart-session", "tool_use_id": call, "tool_name": "Bash",
                                      "tool_input": {}, "tool_response": {"stdout": "x", "exit_code": 0}}).encode()
                reply = subprocess.run([str(CLIENT), "--cli", "codex", "--native", "PostToolUse"],
                                       input=payload, capture_output=True, env=client_env, timeout=10)
                assert reply.returncode == 0
            wait_until(lambda: len(broker.seen()) >= 1, 8, "the first publisher reached the broker")
            stopped_at = time.monotonic()
            first.terminate()
            first.wait(timeout=8)
            assert first.returncode == 0, first.stderr.read().decode(errors="replace")
            # Under systemd's TimeoutStopSec=5 and the bb-hook client's 3 s ping deadline.
            assert time.monotonic() - stopped_at < 4.5
            log = (tmp_path / "hub.log").read_text()
            assert "spooled 4 unfinished publishers (1 running, 3 queued)" in log, log
            assert "interrupted 0 remaining tasks" in log
            assert len(list((tmp_path / "publish-spool").glob("spool-*.json"))) == 1
            assert len(broker.seen()) == 1

            broker.acknowledge.set()
            second = activated_process(tmp_path, owned, env)
            store = ReceiptStore(tmp_path / "receipts.sqlite3")

            def settled() -> bool:
                items = store.history()["items"]
                return len(items) == 4 and all(i["status"] == "succeeded" for i in items)
            wait_until(settled, 15, "every replayed publisher succeeded")
    finally:
        broker.close()
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=8)
    iids = {row["invocation_id"] for row in store.history()["items"]}
    assert len(iids) == 4
    wanted = {publish_event_id(iid) for iid in iids}
    wire = Counter(frame["id"] for frame in broker.seen())
    # Four hooks, four event ids, nothing else on the wire. The one that was already sent before the
    # stop went out a second time under the same id (the broker never answered); Candystore keeps one row.
    assert set(wire) == wanted, (set(wire), wanted)
    assert sorted(wire.values()) == [1, 1, 1, 2]
    for item in store.history()["items"]:
        publisher = next(e for e in item["executions"] if e["handler_id"] == "bloodbank-publisher")
        assert (publisher["status"], publisher["publish_status"], publisher["stream"], publisher["seq"]) == ("succeeded", "stored", "BLOODBANK_EVENTS", 1)
        assert publisher["event_id"] == publish_event_id(item["invocation_id"])
        assert not any(t["status"] == "interrupted" for t in store.detail(item["invocation_id"])["timeline"])
    wait_until(lambda: not list((tmp_path / "publish-spool").glob("spool-*.json")), 5, "spool files spent")
    log = (tmp_path / "hub.log").read_text()
    assert "replaying 4 spooled publishers from 1 spool file" in log
    assert "hub_restarted" not in json.dumps(store.history()["items"])
