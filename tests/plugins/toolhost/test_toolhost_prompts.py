"""Device prompts: the local channel to the Desktop and the device's confirm policy.

Prompts never cross the gateway: the ToolHost frames them on its own stdout
(``LOCALRUN1 <nonce> <json>``) for the Desktop that spawned it and reads answers
from stdin. The bridge binds the per-thread callback slots the CLI uses (vault
unlock / code / save_login + the approval callback) around every device call, so
the real handlers work unmodified, and applies the device policy first:
sensitive locations always need a one-time consent, and the confirm mode
(``changes`` by default) asks before state-changing calls. Without a channel,
every prompt is declined.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"
REPO_ROOT = PLUGIN_DIR.parent.parent
NONCE = "0123456789abcdef0123456789abcdef"


@pytest.fixture()
def toolhost(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        yield
    finally:
        sys.path.remove(str(PLUGIN_DIR))
        for key in [k for k in sys.modules if k == "toolhost" or k.startswith("toolhost.")]:
            del sys.modules[key]


class _Desktop:
    """The Desktop end of the channel: records messages and answers prompts by kind at once."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.prompts: list[dict] = []
        self.withdrawn: list[str] = []
        self.bridge = None

    def send(self, message: dict) -> None:
        if message["t"] == "prompt_withdrawn":
            self.withdrawn.append(message["id"])
            return
        self.prompts.append(message)
        if message["kind"] in self.answers:
            self.bridge.answer(message["id"], self.answers[message["kind"]])

    def kinds(self) -> list[str]:
        return [prompt["kind"] for prompt in self.prompts]


def _desktop(answers: dict, confirm: str = "changes") -> _Desktop:
    from toolhost.prompts import PromptBridge

    desktop = _Desktop(answers)
    desktop.bridge = PromptBridge(desktop.send, confirm=confirm, timeout_secs=5.0)
    return desktop


# ---- the local channel -------------------------------------------------------

class _Stdout(io.StringIO):
    """The ToolHost's stdout as the Desktop reads it; ``written`` fires on the first line."""

    def __init__(self):
        super().__init__()
        self.written = threading.Event()

    def write(self, text: str) -> int:
        count = super().write(text)
        self.written.set()
        return count


def test_channel_frames_prompts_with_the_nonce_and_feeds_answers_back(toolhost):
    from toolhost.channel import LocalChannel
    from toolhost.prompts import PromptBridge

    out = _Stdout()
    read_fd, write_fd = os.pipe()
    channel = LocalChannel(NONCE, out, os.fdopen(read_fd, "r", encoding="utf-8"))
    bridge = PromptBridge(channel.send, timeout_secs=5.0)
    reader = channel.start(bridge.answer, bridge.fail_all)

    def answer_when_asked() -> None:
        assert out.written.wait(10)
        prompt = json.loads(out.getvalue().split(" ", 2)[2])
        lines = ["not json\n", json.dumps({"t": "noise", "id": prompt["id"]}) + "\n",
                 json.dumps({"t": "answer", "id": prompt["id"], "value": "hunter2"}) + "\n"]
        os.write(write_fd, "".join(lines).encode())

    answerer = threading.Thread(target=answer_when_asked, daemon=True)
    answerer.start()
    assert bridge.ask("secret", {"title": "Unlock", "detail": "d"}) == "hunter2"
    answerer.join(timeout=5)

    [line] = out.getvalue().splitlines()
    prefix, nonce, body = line.split(" ", 2)
    assert (prefix, nonce) == ("LOCALRUN1", NONCE)
    assert json.loads(body) == {"t": "prompt", "id": json.loads(body)["id"], "kind": "secret",
                                "data": {"title": "Unlock", "detail": "d"}}

    os.close(write_fd)  # the Desktop went away
    reader.join(timeout=5)
    assert bridge.ask("consent", {"title": "x", "description": "y"}) is None
    assert bridge.waiting_count() == 0


@pytest.mark.parametrize("raw", ["", "not-a-nonce", NONCE.upper(), NONCE + "0"])
def test_a_missing_or_malformed_nonce_opens_no_channel(toolhost, raw):
    from toolhost.channel import pop_nonce

    env = {"LOCALRUN_PROMPT_NONCE": raw}
    assert pop_nonce(env) is None
    assert env == {}


def test_the_nonce_is_removed_from_the_environment(toolhost):
    from toolhost.channel import pop_nonce

    env = {"LOCALRUN_PROMPT_NONCE": NONCE, "OTHER": "kept"}
    assert pop_nonce(env) == NONCE
    assert env == {"OTHER": "kept"}


def test_isolated_stdio_keeps_stray_output_and_children_off_the_channel(tmp_path):
    """Subprocess proof: after isolation only framed channel lines reach the real stdout, and a
    tool child that inherits stdin/stdout can neither read the Desktop's answers nor write lines."""
    script = (
        "import subprocess, sys\n"
        "from toolhost.channel import LocalChannel, isolate_stdio\n"
        "reader, writer = isolate_stdio()\n"
        "print('stray print')\n"
        "subprocess.run([sys.executable, '-c', 'import sys; print(\"child out\"); "
        "print(\"child read:\", repr(sys.stdin.read()))'], check=True)\n"
        f"LocalChannel({NONCE!r}, writer, reader).send({{'t': 'prompt_withdrawn', 'id': 'p1'}})\n"
        "print('parent read:', reader.readline().strip(), file=sys.stderr)\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO_ROOT), str(PLUGIN_DIR)]),
           "HERMES_HOME": str(tmp_path / "home")}
    done = subprocess.run([sys.executable, "-c", script], input='{"t":"answer"}\n', env=env,
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr[-800:]
    assert done.stdout.splitlines() == [f'LOCALRUN1 {NONCE} {{"t":"prompt_withdrawn","id":"p1"}}']
    assert "stray print" in done.stderr and "child out" in done.stderr
    assert "child read: ''" in done.stderr
    assert 'parent read: {"t":"answer"}' in done.stderr


# ---- the bridge -----------------------------------------------------------------

def test_without_a_channel_every_prompt_fails_closed_at_once(toolhost):
    from toolhost.prompts import PromptBridge

    bridge = PromptBridge(None)
    assert bridge.ask("consent", {"title": "x", "description": "y"}) is None
    assert bridge.waiting_count() == 0


def test_an_unanswered_prompt_times_out_and_is_withdrawn(toolhost):
    desktop = _desktop({})
    assert desktop.bridge.ask("text", {"title": "Code"}) is None
    [prompt] = desktop.prompts
    assert desktop.withdrawn == [prompt["id"]]
    assert desktop.bridge.answer(prompt["id"], "late") is False  # nobody waits anymore


def test_ask_fails_closed_when_send_raises(toolhost):
    from toolhost.prompts import PromptBridge

    def _boom(_message):
        raise ConnectionError("channel closed")

    bridge = PromptBridge(_boom, timeout_secs=5.0)
    assert bridge.ask("text", {"title": "Code"}) is None
    assert bridge.waiting_count() == 0


def test_gated_installs_and_restores_thread_callbacks(toolhost):
    from agent.vault_backends import unlock as vault_unlock

    desktop = _desktop({"text": "999999"}, confirm="dangerous")
    results: list = []

    def _sentinel_unlock(_backend, _display):
        return "sentinel"

    def _worker():
        # The gate must chain the thread's OWN previous callback, whatever it was.
        vault_unlock.set_unlock_prompt_callback(_sentinel_unlock)

        def _inside():
            assert vault_unlock.get_unlock_prompt_callback() is not _sentinel_unlock
            return vault_unlock.get_code_prompt_callback()("site", "hint")

        results.append(desktop.bridge.gated({"tool": "browser_vault", "args": {}}, _inside))
        results.append(vault_unlock.get_unlock_prompt_callback())

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=10)
    assert results == ["999999", _sentinel_unlock]


# ---- the device policy, on real tools ---------------------------------------------

@pytest.fixture()
def dispatcher(toolhost):
    from toolhost.dispatch import ToolDispatcher

    d = ToolDispatcher(max_workers=2)
    try:
        yield d
    finally:
        d.shutdown()


def _write_call(path: Path, session_id: str = "s1", call_id: str = "w") -> dict:
    return {"id": call_id, "tool": "write_file", "session_id": session_id, "timeout_secs": 60,
            "args": {"path": str(path), "content": "hello"}}


def _read_call(path: Path, session_id: str = "s1") -> dict:
    return {"id": "r", "tool": "read_file", "session_id": session_id, "timeout_secs": 60,
            "args": {"path": str(path)}}


def test_without_a_channel_a_changing_call_is_refused_before_it_runs(dispatcher, tmp_path):
    from toolhost.prompts import PromptBridge

    target = tmp_path / "out.txt"
    result = dispatcher.run(_write_call(target), gate=PromptBridge(None).gated)
    assert "declined write_file" in json.loads(result["payload"])["error"]
    assert not target.exists()


def test_changes_mode_confirms_writes_but_not_reads(dispatcher, tmp_path):
    desktop = _desktop({"confirm": "once"})
    target = tmp_path / "out.txt"

    written = dispatcher.run(_write_call(target), gate=desktop.bridge.gated)
    assert written["ok"] is True and target.read_text(encoding="utf-8") == "hello"
    [confirm] = desktop.prompts
    assert confirm["kind"] == "confirm"
    assert confirm["data"]["tool"] == "write_file" and str(target) in confirm["data"]["summary"]
    assert confirm["data"]["allow_session"] is True

    read = dispatcher.run(_read_call(target), gate=desktop.bridge.gated)
    assert "hello" in read["payload"]
    assert desktop.kinds() == ["confirm"]  # the read asked nothing


def test_a_denied_confirm_never_runs_the_call(dispatcher, tmp_path):
    desktop = _desktop({"confirm": "deny"})
    target = tmp_path / "out.txt"
    result = dispatcher.run(_write_call(target), gate=desktop.bridge.gated)
    assert "declined write_file" in json.loads(result["payload"])["error"]
    assert not target.exists()


def test_a_session_grant_covers_only_the_same_session_and_tool(dispatcher, tmp_path):
    desktop = _desktop({"confirm": "session"})
    dispatcher.run(_write_call(tmp_path / "a.txt", "s1"), gate=desktop.bridge.gated)
    dispatcher.run(_write_call(tmp_path / "b.txt", "s1"), gate=desktop.bridge.gated)
    assert len(desktop.prompts) == 1  # granted for s1 + write_file

    dispatcher.run(_write_call(tmp_path / "c.txt", "s2"), gate=desktop.bridge.gated)
    patch = {"id": "p", "tool": "patch", "session_id": "s1", "timeout_secs": 60,
             "args": {"path": str(tmp_path / "a.txt"), "old_string": "hello", "new_string": "bye"}}
    dispatcher.run(patch, gate=desktop.bridge.gated)
    assert [p["data"]["tool"] for p in desktop.prompts] == ["write_file", "write_file", "patch"]
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "bye"


def test_a_sensitive_read_asks_even_in_dangerous_mode_and_no_grant_covers_it(dispatcher, tmp_path):
    desktop = _desktop({"confirm": "session", "consent": False}, confirm="all")
    plain = tmp_path / "notes.txt"
    plain.write_text("plain", encoding="utf-8")
    dispatcher.run(_read_call(plain), gate=desktop.bridge.gated)  # "session" grant for s1 + read_file
    secret = Path.home() / ".ssh" / "lrtest-no-such-key"

    for confirm in ("all", "dangerous"):
        desktop.bridge.confirm = confirm
        result = dispatcher.run(_read_call(secret), gate=desktop.bridge.gated)
        assert "sensitive location" in json.loads(result["payload"])["error"]
    consents = [p for p in desktop.prompts if p["kind"] == "consent"]
    assert len(consents) == 2 and str(secret) in consents[0]["data"]["description"]
    assert "allow_session" not in consents[0]["data"]


def test_a_search_that_would_descend_into_a_sensitive_location_asks(dispatcher):
    desktop = _desktop({"consent": False}, confirm="dangerous")
    result = dispatcher.run({"id": "s", "tool": "search_files", "session_id": "s1", "timeout_secs": 60,
                             "args": {"pattern": "BEGIN OPENSSH", "path": str(Path.home())}},
                            gate=desktop.bridge.gated)
    assert "sensitive location" in json.loads(result["payload"])["error"]
    assert desktop.kinds() == ["consent"]


def _code_call(marker: Path) -> dict:
    return {"id": "x", "tool": "execute_code", "session_id": "s1", "timeout_secs": 120,
            "args": {"code": f"open({str(marker)!r}, 'w').write('ran')"}}


def test_execute_code_asks_for_consent_and_a_no_never_runs_it(dispatcher, tmp_path):
    desktop = _desktop({"consent": False, "confirm": "session"}, confirm="dangerous")
    marker = tmp_path / "ran.txt"
    result = dispatcher.run(_code_call(marker), gate=desktop.bridge.gated)
    [consent] = desktop.prompts
    assert consent["kind"] == "consent" and "ran.txt" in consent["data"]["command"]
    assert "did not allow execute_code" in json.loads(result["payload"])["error"]
    assert not marker.exists()


def test_an_approved_script_runs_after_one_consent_in_changes_mode(dispatcher, tmp_path):
    desktop = _desktop({"consent": True, "confirm": "session"})
    marker = tmp_path / "ran.txt"
    result = dispatcher.run(_code_call(marker), gate=desktop.bridge.gated)
    assert result["ok"] is True, result
    assert desktop.kinds() == ["consent"]  # the consent replaces the confirm; no session grant
    assert marker.read_text(encoding="utf-8") == "ran"


def _rm_call(target: Path) -> dict:
    return {"id": "rm", "tool": "terminal", "args": {"command": f"rm -rf {target.as_posix()}"},
            "timeout_secs": 60}


def test_dangerous_terminal_command_asks_and_a_no_denies(dispatcher, tmp_path):
    desktop = _desktop({"consent": False}, confirm="dangerous")
    target = tmp_path / "scratch"
    target.mkdir()
    result = dispatcher.run(_rm_call(target), gate=desktop.bridge.gated)

    [consent] = desktop.prompts
    assert consent["kind"] == "consent"
    assert "rm -rf" in consent["data"]["command"] and consent["data"]["title"] and consent["data"]["description"]
    assert result["ok"] is True and "denied" in result["payload"].lower()
    assert target.exists()


def test_dangerous_terminal_command_unanswered_denies(dispatcher, tmp_path):
    desktop = _desktop({}, confirm="dangerous")
    target = tmp_path / "scratch"
    target.mkdir()
    result = dispatcher.run(_rm_call(target), gate=desktop.bridge.gated)

    assert desktop.kinds() == ["consent"]
    assert result["ok"] is True and "BLOCKED" in result["payload"]
    assert target.exists()
    assert desktop.bridge.waiting_count() == 0


def test_computer_use_click_asks_and_proceeds_on_yes(dispatcher, tmp_path):
    desktop = _desktop({"consent": True}, confirm="dangerous")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    # No real driver: past the approval gate the call stops at backend selection.
    (home / "config.yaml").write_text("computer_use:\n  backend: lrtest-no-such-backend\n", encoding="utf-8")
    result = dispatcher.run({"id": "cu", "tool": "computer_use", "session_id": "lrtest-cu",
                             "args": {"action": "click", "x": 5, "y": 5}, "timeout_secs": 60},
                            gate=desktop.bridge.gated)

    [consent] = desktop.prompts
    assert "click" in consent["data"]["command"]
    payload = json.loads(result["payload"])
    assert "backend unavailable" in payload["error"]
    assert "BLOCKED" not in payload["error"]
