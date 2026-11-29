"""Vault, approval and confirm prompts, answered on this machine's Desktop over the local channel.

The ToolHost is headless: the human for every call it runs is looking at the Desktop that
spawned it. Prompts travel over that local channel (``channel.LocalChannel``), never through
the gateway. Tools ask their surface through per-thread slots: three browser-vault callbacks
(``agent.vault_backends.unlock``) and the approval callback
(``tools.terminal_tool.set_approval_callback``), which covers dangerous terminal commands,
computer_use actions and payment-card consent. The bridge binds all four around each call; on
top of them it applies the device's own policy before the handler runs:

* a call that touches a sensitive location (``policy.sensitive_targets``) needs a one-time
  ``consent`` in every confirm mode, and no session grant ever covers it;
* every execute_code script needs a one-time whole-script ``consent`` in every confirm mode
  (the script can spawn processes no per-command check sees);
* the confirm mode (``changes`` by default) asks a ``confirm`` before every other state-changing
  call (``all``: before every call). ``session`` answers allow that tool for the rest of the chat
  (``session_id`` + tool, in memory only).

Channel messages per prompt kind (``{"t": "prompt", "id", "kind", "data"}``) and their answers:
  secret      {title, detail}                                      -> str ("" = declined)
  text        {title, detail, placeholder}                         -> str ("" = declined)
  save_login  {title, detail, origin, label}                       -> {identifier, password} | null
  consent     {title, description, command?}                       -> bool (this one operation)
  confirm     {title, description, tool, summary, allow_session}   -> "once" | "session" | "deny"

Every wait is bounded (DEFAULT_TIMEOUT_SECS, at most MAX_TIMEOUT_SECS) and fails closed: no
channel, no answer, a closed channel or a withdrawn call all mean "declined". A prompt that ends
unanswered sends ``{"t": "prompt_withdrawn", "id"}`` so the Desktop closes its dialog.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import Future as ThreadFuture
from typing import Any, Callable, Optional

from .dispatch import handler_clock_paused
from .policy import DEFAULT_CONFIRM_MODE, call_kind, needs_confirm, sensitive_targets, summarize

logger = logging.getLogger("toolhost")

DEFAULT_TIMEOUT_SECS = 180.0
MAX_TIMEOUT_SECS = 300.0
_MIN_TIMEOUT_SECS = 5.0
# How often a parked prompt re-checks whether its call was withdrawn (gateway cancel).
_INTERRUPT_POLL_SECS = 0.5
_CONSENT_TITLE = "Approve this action on your computer?"
_CONFIRM_ANSWERS = frozenset({"once", "session", "deny"})


def _bounded(timeout: float) -> float:
    return min(max(timeout, _MIN_TIMEOUT_SECS), MAX_TIMEOUT_SECS)


class PromptBridge:
    """Asks this machine's user over the local channel and applies the device's confirm policy.

    ``send(message)`` delivers one channel message (raises when it cannot); None means this
    ToolHost has no channel, and every prompt fails closed. ``answer()`` is fed the Desktop's
    answers by the channel reader.
    """

    def __init__(self, send: Optional[Callable[[dict], None]], *,
                 confirm: str = DEFAULT_CONFIRM_MODE, timeout_secs: float = DEFAULT_TIMEOUT_SECS):
        self._send = send
        self.confirm = confirm
        self._timeout = _bounded(timeout_secs)
        self._lock = threading.Lock()
        self._waiting: dict[str, ThreadFuture] = {}
        self._session_grants: set[tuple[str, str]] = set()

    # ---- channel plumbing ------------------------------------------------

    def answer(self, prompt_id: str, value: Any) -> bool:
        """Resolve a waiting prompt; False for unknown/late answers."""
        with self._lock:
            future = self._waiting.pop(prompt_id, None)
        if future is None:
            logger.debug("answer for unknown prompt %s (expired?)", prompt_id)
            return False
        if not future.done():
            future.set_result((True, value))
        return True

    def fail_all(self) -> None:
        """Nobody can answer any more (channel closed, gateway socket gone): settle every wait as declined."""
        with self._lock:
            futures = list(self._waiting.values())
            self._waiting.clear()
        for future in futures:
            if not future.done():
                future.set_result((False, None))

    def waiting_count(self) -> int:
        with self._lock:
            return len(self._waiting)

    # ---- asking -----------------------------------------------------------

    def ask(self, kind: str, data: dict[str, Any], timeout_secs: Optional[float] = None) -> Any:
        """Show one prompt and block for its answer (None = declined, expired or no channel). The
        calling call's ``timeout_secs`` clock stops while the user reads."""
        if self._send is None:
            logger.info("prompt (%s) declined: no local prompt channel", kind)
            return None
        prompt_id = uuid.uuid4().hex
        future: ThreadFuture = ThreadFuture()
        with self._lock:
            self._waiting[prompt_id] = future
        answered, value = False, None
        try:
            self._send({"t": "prompt", "id": prompt_id, "kind": kind, "data": data})
            with handler_clock_paused():
                answered, value = self._wait(prompt_id, kind, future, _bounded(timeout_secs or self._timeout))
        except Exception as exc:
            logger.info("prompt %s (%s) not delivered: %s", prompt_id, kind, exc)
            return None
        finally:
            with self._lock:
                self._waiting.pop(prompt_id, None)
            if not answered:
                self._withdraw(prompt_id)
        return value

    def _withdraw(self, prompt_id: str) -> None:
        try:
            self._send({"t": "prompt_withdrawn", "id": prompt_id})
        except Exception as exc:
            logger.debug("prompt %s withdrawal not delivered: %s", prompt_id, exc)

    @staticmethod
    def _wait(prompt_id: str, kind: str, future: ThreadFuture, timeout: float) -> tuple[bool, Any]:
        from tools.interrupt import is_interrupted

        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                return future.result(timeout=min(remaining, _INTERRUPT_POLL_SECS))
            except TimeoutError:
                if is_interrupted():  # the gateway withdrew this call: nobody is waiting for the answer
                    logger.info("prompt %s (%s) withdrawn with its call", prompt_id, kind)
                    return False, None
        logger.info("prompt %s (%s) went unanswered after %gs", prompt_id, kind, timeout)
        return False, None

    # ---- device policy ----------------------------------------------------

    def refusal(self, call: dict[str, Any]) -> Optional[str]:
        """Ask what the device policy requires before *call* runs; the refusal text, or None to run."""
        tool = str(call.get("tool") or "")
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        summary = summarize(tool, args)
        targets = sensitive_targets(tool, args)
        if targets:
            return self._consent_refusal(
                tool, "Allow access to a sensitive location?",
                f"The agent wants {tool} to use {', '.join(targets)}, a location that holds keys, "
                "credentials, browser data or programs that start on their own. This allows this one "
                "operation only.", summary, f" on the sensitive location {', '.join(targets)}")
        if tool == "execute_code":
            code = args.get("code")
            return self._consent_refusal(
                tool, "Run this Python script on your computer?",
                "The agent wants to run this script here. It can do anything you can, including starting "
                "other programs. This allows this one script only.", code if isinstance(code, str) else summary, "")
        if not needs_confirm(self.confirm, call_kind(tool, args)):
            return None
        return self._confirm(tool, summary, str(call.get("session_id") or ""))

    def _consent_refusal(self, tool: str, title: str, description: str, command: str, where: str) -> Optional[str]:
        approved = self.ask("consent", {"title": title, "description": description, "command": command})
        if approved is True:
            return None
        return f"toolhost: the user did not allow {tool}{where}. Do not retry it another way."

    def _confirm(self, tool: str, summary: str, session_id: str) -> Optional[str]:
        grant = (session_id, tool)
        with self._lock:
            if session_id and grant in self._session_grants:
                return None
        choice = self.ask("confirm", {
            "title": f"Allow {tool} on this computer?",
            "description": f"The agent wants to run {tool} here.",
            "tool": tool, "summary": summary, "allow_session": bool(session_id),
        })
        if choice not in _CONFIRM_ANSWERS or choice == "deny":
            return f"toolhost: the user declined {tool} on this computer. Do not retry it another way."
        if choice == "session" and session_id:
            with self._lock:
                self._session_grants.add(grant)
        return None

    # ---- callback installation (worker thread) ----------------------------

    def gated(self, call: dict[str, Any], invoke: Callable[[], Any]) -> Any:
        """Apply the device policy, then run ``invoke`` with this bridge as the calling thread's
        human surface; always restores."""
        from tools.registry import tool_error

        restore = self.install()
        try:
            refused = self.refusal(call)
            return tool_error(refused) if refused else invoke()
        finally:
            restore()

    def install(self) -> Callable[[], None]:
        """Bind the prompt slots on the calling thread; returns the restore callable."""
        from agent.vault_backends import unlock as vault_unlock
        from tools.approval_context import reset_hermes_interactive_context, set_hermes_interactive_context
        from tools.terminal_tool import set_approval_callback

        previous = (vault_unlock.get_unlock_prompt_callback(), vault_unlock.get_code_prompt_callback(),
                    vault_unlock.get_save_login_prompt_callback())
        vault_unlock.set_unlock_prompt_callback(self._unlock)
        vault_unlock.set_code_prompt_callback(self._code)
        vault_unlock.set_save_login_prompt_callback(self._save_login)
        set_approval_callback(self._consent)
        # The Desktop is this call's human: the interactive mark makes tools.approval's gates ask the
        # approval callback above (dangerous commands, computer_use) instead of auto-approving or
        # failing closed. execute_code's whole-script consent was asked by refusal() already.
        interactive = set_hermes_interactive_context(True)

        def _restore() -> None:
            reset_hermes_interactive_context(interactive)
            # The dispatcher's own pool threads never carry another approval callback.
            set_approval_callback(None)
            vault_unlock.set_unlock_prompt_callback(previous[0])
            vault_unlock.set_code_prompt_callback(previous[1])
            vault_unlock.set_save_login_prompt_callback(previous[2])

        return _restore

    def _unlock(self, backend_name: str, display_name: str) -> str:
        value = self.ask("secret", {
            "title": f"Unlock {display_name}",
            "detail": f"The agent needs {display_name} for this browser page. Your master password is "
                      "typed straight into the manager and never enters the conversation.",
        })
        return value if isinstance(value, str) else ""

    def _code(self, site: str, hint: str) -> str:
        value = self.ask("text", {
            "title": f"Code for {site}",
            "detail": f"{site} is asking for a one-time code" + (f" ({hint})" if hint else "")
                      + ". Type it from your phone/app; it goes straight into the page.",
            "placeholder": "123456",
        })
        return value if isinstance(value, str) else ""

    def _save_login(self, origin: str, label: str) -> Optional[dict]:
        value = self.ask("save_login", {
            "title": f"Save login for {label or origin}?",
            "detail": "The agent found no saved login for this site. Enter the identifier and password "
                      "once; Hermes stores them in the local vault and fills them in.",
            "origin": origin, "label": label,
        })
        if isinstance(value, dict) and isinstance(value.get("password"), str) and value["password"]:
            return {"identifier": str(value.get("identifier") or ""), "password": value["password"]}
        return None

    def _consent(self, command: str, description: str, **kwargs: Any) -> str:
        value = self.ask("consent", {
            "title": kwargs.get("title") or _CONSENT_TITLE,
            "description": description, "command": command,
        })
        if value is None:
            # Unanswered, undeliverable or withdrawn: fail closed without reporting a user denial.
            return "timeout"
        # One operation only: the Desktop offers approve/deny, never a session or permanent grant.
        return "once" if value is True else "deny"
