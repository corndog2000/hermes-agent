"""Reconnect backoff growth/cap (pure function; jitter is injected)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "local-run"


@pytest.fixture()
def next_backoff():
    sys.path.insert(0, str(PLUGIN_DIR))
    try:
        from toolhost.client import next_backoff
        yield next_backoff
    finally:
        sys.path.remove(str(PLUGIN_DIR))
        for key in [k for k in sys.modules if k == "toolhost" or k.startswith("toolhost.")]:
            del sys.modules[key]


def test_backoff_doubles_then_caps(next_backoff):
    no_jitter = lambda: 0.0  # noqa: E731
    assert [next_backoff(n, no_jitter) for n in range(7)] == [
        1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_backoff_jitter_bounds(next_backoff):
    for attempt in range(8):
        low = next_backoff(attempt, lambda: 0.0)  # noqa: ARG005
        high = next_backoff(attempt, lambda: 1.0)  # noqa: ARG005
        assert 0.0 <= high - low <= 0.5
        assert low <= 30.0


def test_backoff_is_monotonic_before_cap(next_backoff):
    no_jitter = lambda: 0.0  # noqa: E731
    delays = [next_backoff(n, no_jitter) for n in range(6)]
    assert delays == sorted(delays)
