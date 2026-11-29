"""Vault and approval prompts answered on the user's Desktop pane, over the device channel.

The ToolHost is headless: the human for every call it runs is looking at the Desktop,
not this process. Tools ask their surface through per-thread slots: three browser-vault
callbacks (``agent.vault_backends.unlock``) and the approval callback
(``tools.terminal_tool.set_approval_callback``). That one covers dangerous terminal and
execute_code commands, computer_use actions and payment-card consent. The bridge binds
all four around each call and turns each question into an ``event`` frame
(``kind: "prompt_request"``). It waits for the gateway's ``prompt_answer`` frame and
hands the answer back through the same callback contract.

Answer shapes per prompt kind (the pane renders one form per kind):
  secret      {title, detail}                  -> str master password ("" = declined)
  text        {title, detail, placeholder}     -> str one-time code ("" = declined)
  save_login  {title, detail, origin, label}   -> {identifier, password} | null
  consent     {title, description, command}    -> bool (approve this one operation)

Every wait is bounded (DEFAULT_TIMEOUT_SECS) and fails closed: no answer, a dropped
connection, or a withdrawn call all mean "declined".
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import Future as ThreadFuture
from typing import Any, Callable, Optional

logger = logging.getLogger("toolhost")

DEFAULT_TIMEOUT_SECS = 180.0
MAX_TIMEOUT_SECS = 300.0
# How often a parked prompt re-checks whether its call was withdrawn (gateway cancel).
_INTERRUPT_POLL_SECS = 0.5
_CONSENT_TITLE = "Approve this action on your computer?"


class PromptBridge:
    """Turns surface callbacks into prompt_request/prompt_answer frame round-trips.

    ``send(frame)`` is the client's thread-safe frame sender (raises when the frame
    cannot be delivered, and an unanswered prompt then fails closed). ``answer()`` is
    called from the client's recv loop with the gateway's ``prompt_answer`` frame fields.
    """

    def __init__(self, send: Callable[[dict], None], timeout_secs: float = DEFAULT_TIMEOUT_SECS):
        self._send = send
        self._timeout = min(max(timeout_secs, 5.0), MAX_TIMEOUT_SECS)
        self._lock = threading.Lock()
        self._waiting: dict[str, ThreadFuture] = {}

    # ---- frame plumbing (client side) ------------------------------------

    def answer(self, prompt_id: str, value: Any) -> bool:
        """Resolve a waiting prompt from the recv loop; False for unknown/late answers."""
        with self._lock:
            future = self._waiting.pop(prompt_id, None)
        if future is None:
            logger.debug("prompt_answer for unknown prompt %s (expired?)", prompt_id)
            return False
        if not future.done():
            future.set_result(value)
        return True

    def fail_all(self) -> None:
        """A dead socket means nobody can answer: settle every wait as declined."""
        with self._lock:
            futures = list(self._waiting.values())
            self._waiting.clear()
        for future in futures:
            if not future.done():
                future.set_result(None)

    def waiting_count(self) -> int:
        with self._lock:
            return len(self._waiting)

    # ---- asking -----------------------------------------------------------

    def ask(self, kind: str, data: dict[str, Any], timeout_secs: Optional[float] = None) -> Any:
        """Send one prompt_request and block for the pane's answer (None = declined/expired)."""
        prompt_id = uuid.uuid4().hex
        future: ThreadFuture = ThreadFuture()
        with self._lock:
            self._waiting[prompt_id] = future
        timeout = min(max(timeout_secs or self._timeout, 5.0), MAX_TIMEOUT_SECS)
        frame = {"t": "event", "kind": "prompt_request", "id": prompt_id,
                 "data": {"prompt_kind": kind, "timeout_secs": timeout, **data}}
        try:
            self._send(frame)
        except Exception as exc:
            with self._lock:
                self._waiting.pop(prompt_id, None)
            logger.info("prompt %s (%s) not delivered: %s", prompt_id, kind, exc, exc_info=True)
            return None
        try:
            return self._wait(prompt_id, kind, future, timeout)
        finally:
            with self._lock:
                self._waiting.pop(prompt_id, None)

    @staticmethod
    def _wait(prompt_id: str, kind: str, future: ThreadFuture, timeout: float) -> Any:
        from tools.interrupt import is_interrupted

        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                return future.result(timeout=min(remaining, _INTERRUPT_POLL_SECS))
            except TimeoutError:
                if is_interrupted():  # the gateway withdrew this call: nobody is waiting for the answer
                    logger.info("prompt %s (%s) withdrawn with its call", prompt_id, kind)
                    return None
        logger.info("prompt %s (%s) went unanswered after %gs", prompt_id, kind, timeout)
        return None

    # ---- callback installation (worker thread) ----------------------------

    def gated(self, invoke: Callable[[], Any]) -> Any:
        """Run ``invoke`` with this bridge as the calling thread's human surface; always restores."""
        restore = self.install()
        try:
            return invoke()
        finally:
            restore()

    def install(self) -> Callable[[], None]:
        """Bind the prompt slots on the calling thread; returns the restore callable."""
        from agent.vault_backends import unlock as vault_unlock
        from tools.approval_context import reset_hermes_interactive_context, set_hermes_interactive_context
        from tools.terminal_tool import set_approval_callback

        bridge = self

        def _unlock(backend_name: str, display_name: str) -> str:
            value = bridge.ask("secret", {
                "title": f"Unlock {display_name}",
                "detail": f"The agent needs {display_name} for this browser page. "
                          "Your master password is typed straight into the manager and "
                          "never enters the conversation.",
            })
            return value if isinstance(value, str) else ""

        def _code(site: str, hint: str) -> str:
            value = bridge.ask("text", {
                "title": f"Code for {site}",
                "detail": f"{site} is asking for a one-time code" + (f" ({hint})" if hint else "")
                          + ". Type it from your phone/app; it goes straight into the page.",
                "placeholder": "123456",
            })
            return value if isinstance(value, str) else ""

        def _save_login(origin: str, label: str) -> Optional[dict]:
            value = bridge.ask("save_login", {
                "title": f"Save login for {label or origin}?",
                "detail": "The agent found no saved login for this site. Enter the "
                          "identifier and password once; Hermes stores them in the "
                          "local vault and fills them in.",
                "origin": origin, "label": label,
            })
            if isinstance(value, dict) and isinstance(value.get("password"), str) and value["password"]:
                return {"identifier": str(value.get("identifier") or ""), "password": value["password"]}
            return None

        def _consent(command: str, description: str, **kwargs: Any) -> str:
            value = bridge.ask("consent", {
                "title": kwargs.get("title") or _CONSENT_TITLE,
                "description": description, "command": command,
            })
            if value is None:
                # Unanswered, undeliverable or withdrawn: fail closed without reporting a user denial.
                return "timeout"
            # One operation only: the pane offers approve/deny, never a session or permanent grant.
            return "once" if value is True else "deny"

        previous = (vault_unlock.get_unlock_prompt_callback(), vault_unlock.get_code_prompt_callback(),
                    vault_unlock.get_save_login_prompt_callback())
        vault_unlock.set_unlock_prompt_callback(_unlock)
        vault_unlock.set_code_prompt_callback(_code)
        vault_unlock.set_save_login_prompt_callback(_save_login)
        set_approval_callback(_consent)
        # The pane is this call's human. Marking the call interactive makes tools.approval's
        # gate ask the approval callback above. Otherwise, with no human present, it
        # auto-approves dangerous commands and blocks fail-closed tools such as computer_use.
        interactive = set_hermes_interactive_context(True)

        def _restore() -> None:
            reset_hermes_interactive_context(interactive)
            # The dispatcher's own pool threads never carry another approval callback.
            set_approval_callback(None)
            vault_unlock.set_unlock_prompt_callback(previous[0])
            vault_unlock.set_code_prompt_callback(previous[1])
            vault_unlock.set_save_login_prompt_callback(previous[2])

        return _restore
