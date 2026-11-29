"""Process-notification relay: completions survive reconnects and offline gaps.

The registry's completion queue is destructive to read, so the relay holds the only
copy of each drained notification. A fake registry supplies the queue; the relay's
send callback stands in for the transport.
"""
from __future__ import annotations

import queue
import sys
import threading
import types
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"


@pytest.fixture()
def relay_mod(monkeypatch):
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost import process_relay

        registry = types.SimpleNamespace(completion_queue=queue.Queue())
        monkeypatch.setattr(process_relay, "_registry", lambda: registry)
        yield process_relay, registry.completion_queue
    finally:
        sys.path.remove(str(PLUGIN_DIR))
        for key in [k for k in sys.modules if k == "toolhost" or k.startswith("toolhost.")]:
            del sys.modules[key]


def test_notification_sent_while_offline_is_kept_and_sent_later(relay_mod):
    mod, completions = relay_mod
    sent: list = []
    online = {"up": False}

    def send(frame):
        if not online["up"]:
            raise ConnectionError("not connected")
        sent.append(frame)

    relay = mod.ProcessNotificationRelay(send)
    completions.put({"session_id": "proc_1", "exit_code": 0})
    assert relay.drain_once() == 0
    online["up"] = True
    completions.put({"session_id": "proc_2", "exit_code": 1})
    assert relay.drain_once() == 2
    assert [f["id"] for f in sent] == ["proc_1", "proc_2"]
    assert sent[0] == {"t": "event", "kind": "process_notification", "id": "proc_1",
                       "data": {"session_id": "proc_1", "exit_code": 0}}


def test_relay_keeps_running_after_a_stop_start_cycle(relay_mod):
    """Every reconnect stops and restarts the relay; the second session must relay too."""
    mod, completions = relay_mod
    delivered = threading.Event()
    sent: list = []

    def send(frame):
        sent.append(frame)
        delivered.set()

    relay = mod.ProcessNotificationRelay(send, poll_interval=0.01)
    relay.start()
    relay.stop()
    relay.start()
    try:
        completions.put({"session_id": "proc_after_reconnect"})
        assert delivered.wait(5)
    finally:
        relay.stop()
    assert [f["id"] for f in sent] == ["proc_after_reconnect"]
