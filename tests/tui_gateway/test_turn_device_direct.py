"""A backend without a session authority (the direct ``prompt.submit`` path) runs each turn under the
submitting connection's announced label and, when the label names a device, the principal of that
connection's verified credential: what ``turn_client()`` / ``turn_device()`` read inside the turn."""

from __future__ import annotations

import threading
import types
from unittest.mock import MagicMock

import pytest

from tui_gateway import server

DEVICE = {'name': 'hermes-desktop', 'kind': 'desktop', 'device_id': 'laptop-1'}


class _ImmediateThread:
    def __init__(self, target=None, daemon=None, **kw):
        self._target = target

    def start(self):
        self._target()


class _Transport:
    def __init__(self, client, identity):
        self.client_identity, self.auth_identity = client, identity

    def write(self, obj):
        return True


@pytest.fixture
def gated(monkeypatch):
    from hermes_cli import web_server
    monkeypatch.setattr(web_server.app.state, 'auth_required', True, raising=False)


def _run_turn(monkeypatch, tmp_path, transport):
    """One real ``prompt.submit`` on the direct path; returns what the agent's turn read."""
    from agent.delegation_context import delegated_child_context
    from hermes_cli.plugin_session import turn_client, turn_device
    from tui_gateway.transport import bind_transport, reset_transport
    seen = []

    class _Agent:
        session_id = 'k'
        _cached_system_prompt = ''

        def run_conversation(self, prompt, **kw):
            with delegated_child_context():
                child = turn_device()
            seen.append((turn_client(), turn_device(), child))
            return {'final_response': 'ok', 'completed': True,
                    'messages': [{'role': 'assistant', 'content': 'ok'}]}

    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(server, '_get_db', lambda: MagicMock())
    monkeypatch.setattr(server, '_emit', lambda *a, **kw: None)
    monkeypatch.setattr(server, '_emit', lambda *a, **kw: None)
    monkeypatch.setattr(server, '_session_info', lambda *a, **kw: {})  # no git probe on a fake session
    monkeypatch.setattr(server, 'render_message', lambda raw, cols: None)
    monkeypatch.setattr(server, '_sync_session_key_after_compress', lambda *a, **kw: None)
    monkeypatch.setattr(server.threading, 'Thread', _ImmediateThread)
    session = {'agent': _Agent(), 'session_key': 'k', 'history': [], 'history_lock': threading.Lock(),
               'running': False, 'attached_images': [], 'history_version': 0, 'image_counter': 0, 'cols': 80,
               'slash_worker': None, 'show_reasoning': False, 'tool_progress_mode': 'all', 'pending_title': None}
    server._sessions['sid'] = session
    token = bind_transport(transport)
    try:
        resp = server.handle_request({'id': '1', 'method': 'prompt.submit',
                                      'params': {'session_id': 'sid', 'text': 'hello'}})
        assert 'result' in resp, resp
    finally:
        reset_transport(token)
        server._sessions.pop('sid', None)
    return seen


def test_a_device_label_reaches_the_turn_with_the_credential_s_principal(monkeypatch, tmp_path, gated):
    from hermes_cli.plugin_session import TurnDevice
    identity = {'user_id': 'alice', 'provider': 'nous', 'issuer': 'https://portal.example'}
    device = TurnDevice('laptop-1', 'nous:https://portal.example:alice')
    # A delegated child of the turn reads no client of its own, but the parent turn's device.
    assert _run_turn(monkeypatch, tmp_path, _Transport(DEVICE, identity)) == [(DEVICE, device, device)]


def test_a_connection_that_names_nobody_gets_no_principal(monkeypatch, tmp_path, gated):
    from hermes_cli.plugin_session import TurnDevice
    seen = _run_turn(monkeypatch, tmp_path, _Transport(DEVICE, None))
    assert [entry[1] for entry in seen] == [TurnDevice('laptop-1', None)]


def test_a_turn_without_a_label_has_no_client_and_no_device(monkeypatch, tmp_path):
    assert _run_turn(monkeypatch, tmp_path, _Transport(None, None)) == [(None, None, None)]
