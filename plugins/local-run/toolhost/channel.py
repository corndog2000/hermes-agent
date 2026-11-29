"""The local prompt channel between the ToolHost and the Desktop process that spawned it.

Prompts (vault unlock, 2FA codes, save-login, consent, confirm) never cross the gateway: they
travel over this child's own stdio to its parent Electron process, which shows them and writes
the answers back.

* ToolHost → Desktop, on stdout: one line per message, ``LOCALRUN1 <nonce> <json>\\n``. The
  nonce is the spawn's ``LOCALRUN_PROMPT_NONCE`` (32 hex chars, random per spawn); the Desktop
  drops every line whose nonce does not match, so stray output cannot pose as a prompt.
* Desktop → ToolHost, on stdin: plain JSON lines ``{"t": "answer", "id": str, "value": ...}``.

:func:`isolate_stdio` moves the real stdin/stdout onto private, non-inheritable descriptors and
points fd 0 at the null device and fd 1 at stderr. Tool children (terminal, execute_code, browsers)
therefore can neither read answers off stdin nor write into the channel, and stray prints in this
process land in the log instead of the channel.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from typing import Any, Callable, Optional, TextIO

logger = logging.getLogger("toolhost")

NONCE_ENV = "LOCALRUN_PROMPT_NONCE"
LINE_PREFIX = "LOCALRUN1"
_NONCE = re.compile(r"[0-9a-f]{32}")


def pop_nonce(environ: Optional[dict] = None) -> Optional[str]:
    """Remove the spawn's nonce from the environment (tool children never inherit it) and return it,
    or None when it is absent or malformed (no channel: every prompt then fails closed)."""
    env = os.environ if environ is None else environ
    nonce = env.pop(NONCE_ENV, "").strip()
    if _NONCE.fullmatch(nonce):
        return nonce
    if nonce:
        logger.warning("%s is not 32 hex characters; prompts will be declined", NONCE_ENV)
    return None


def isolate_stdio() -> tuple[TextIO, TextIO]:
    """``(reader, writer)`` on private copies of the process's real stdin/stdout; fds 0/1 are
    re-pointed at the null device and stderr, and ``sys.stdout`` at ``sys.stderr``."""
    sys.stdout.flush()
    reader = os.fdopen(os.dup(0), "r", encoding="utf-8", newline="\n")
    writer = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)
    sys.stdin = open(os.devnull, encoding="utf-8")
    sys.stdout = sys.stderr
    return reader, writer


def _line_writer(nonce: str, out: TextIO) -> Callable[[dict], None]:
    """The framed, thread-safe line sender; the nonce lives only in this closure."""
    lock = threading.Lock()

    def write(message: dict) -> None:
        line = f"{LINE_PREFIX} {nonce} {json.dumps(message, ensure_ascii=False, separators=(',', ':'))}\n"
        with lock:
            out.write(line)
            out.flush()

    return write


class LocalChannel:
    """Frames prompt messages to the Desktop and feeds its answers back.

    ``send(message)`` raises once the channel is closed (the Desktop went away), so the asking
    prompt fails closed at once instead of waiting out its timeout.
    """

    def __init__(self, nonce: str, out: TextIO, inp: TextIO):
        self._write = _line_writer(nonce, out)
        self._inp = inp
        self._closed = False

    def send(self, message: dict) -> None:
        if self._closed:
            raise ConnectionError("local prompt channel closed")
        try:
            self._write(message)
        except (OSError, ValueError) as exc:
            self._closed = True
            raise ConnectionError(f"local prompt channel write failed: {exc}") from exc

    def start(self, on_answer: Callable[[str, Any], Any], on_close: Callable[[], Any]) -> threading.Thread:
        """Read answers on a daemon thread until stdin closes, then ``on_close()``."""
        thread = threading.Thread(target=self._read_loop, args=(on_answer, on_close),
                                  name="localrun-prompt-channel", daemon=True)
        thread.start()
        return thread

    def _read_loop(self, on_answer: Callable[[str, Any], Any], on_close: Callable[[], Any]) -> None:
        try:
            for line in self._inp:
                answer = _parse_answer(line)
                if answer is not None:
                    on_answer(*answer)
        except (OSError, ValueError) as exc:
            logger.warning("local prompt channel read failed: %s", exc)
        finally:
            self._closed = True
            logger.info("local prompt channel closed; prompts are declined from now on")
            on_close()


def _parse_answer(line: str) -> Optional[tuple[str, Any]]:
    try:
        message = json.loads(line)
    except ValueError:
        logger.debug("ignoring a non-JSON line on the prompt channel")
        return None
    if not isinstance(message, dict) or message.get("t") != "answer" or not isinstance(message.get("id"), str):
        logger.debug("ignoring a non-answer message on the prompt channel")
        return None
    return message["id"], message.get("value")
