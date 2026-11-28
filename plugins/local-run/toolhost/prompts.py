"""Vault/approval prompts answered on the user's Desktop pane, over the WS channel.

The browser-vault tools ask their surface three questions through per-thread TLS
callbacks (``agent.vault_backends.unlock``) and one through the approval-callback
slot (``tools.terminal_tool.set_approval_callback`` → payment-card consent). On a
gateway those callbacks belong to the CLI/TUI; in a ToolHost the human is looking at
the Desktop pane, not this headless process. So the bridge installs callbacks that
turn each question into an ``event`` frame (``kind: "prompt_request"``), waits for the
gateway's ``prompt_answer`` frame, and hands the answer back through the same callback
contract.

Answer shapes per prompt kind (the pane renders one form per kind):
  secret      {title, detail}                 -> str master password ("" = declined)
  text        {title, detail, placeholder}    -> str one-time code ("" = declined)
  save_login  {origin, label}                 -> {identifier, password} | null
  consent     {title, message, description}   -> bool (card-fill approval)

Every wait is bounded (DEFAULT_TIMEOUT_SECS): a pane that never answers fails the
prompt closed exactly like the headless-session refusals the tools already have.
"""
from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import Future as ThreadFuture
from typing import Any, Callable, Optional

logger = logging.getLogger("toolhost")

DEFAULT_TIMEOUT_SECS = 180.0
MAX_TIMEOUT_SECS = 300.0

# Tools whose handlers may ask the human something; the bridge's TLS callbacks are
# installed around their invocation only (terminal's dangerous-command approvals
# keep their existing device-local semantics until P7 routes them here too).
PROMPT_TOOLS = frozenset({"browser_exec", "browser_vault", "browser_cdp", "browser_dialog"})


class PromptBridge:
    """Turns surface callbacks into prompt_request/prompt_answer frame round-trips.

    ``send(frame)`` is the client's thread-safe frame sender (raises when the socket
    is down — an unanswered prompt then fails closed). ``answer()`` is called from the
    client's recv loop with the gateway's ``prompt_answer`` frame fields.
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
            return future.result(timeout=timeout)
        except TimeoutError:
            logger.info("prompt %s (%s) went unanswered after %gs", prompt_id, kind, timeout)
            return None
        finally:
            with self._lock:
                self._waiting.pop(prompt_id, None)

    # ---- callback installation (worker thread) ----------------------------

    def gated(self, tool_name: str, invoke: Callable[[], Any]) -> Any:
        """Run ``invoke`` with this bridge installed as the thread's prompt surface
        (browser tools only); always restores the thread's prior callbacks."""
        if tool_name not in PROMPT_TOOLS:
            return invoke()
        restore = self.install()
        try:
            return invoke()
        finally:
            restore()

    def install(self) -> Callable[[], None]:
        """Bind the four prompt slots on the calling thread; returns the restore callable."""
        from agent.vault_backends import unlock as vault_unlock
        from tools.terminal_tool import _get_approval_callback, set_approval_callback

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

        def _consent(command: str, description: str, **_kwargs) -> str:
            value = bridge.ask("consent", {
                "title": command, "message": command, "description": description,
            })
            return "once" if value is True else "deny"

        previous = (vault_unlock.get_unlock_prompt_callback(), vault_unlock.get_code_prompt_callback(),
                    vault_unlock.get_save_login_prompt_callback(), _get_approval_callback())
        vault_unlock.set_unlock_prompt_callback(_unlock)
        vault_unlock.set_code_prompt_callback(_code)
        vault_unlock.set_save_login_prompt_callback(_save_login)
        set_approval_callback(_consent)

        def _restore() -> None:
            vault_unlock.set_unlock_prompt_callback(previous[0])
            vault_unlock.set_code_prompt_callback(previous[1])
            vault_unlock.set_save_login_prompt_callback(previous[2])
            set_approval_callback(previous[3])

        return _restore
