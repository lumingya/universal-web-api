from collections import deque
from types import SimpleNamespace
import time

import pytest

from app.core.network_monitor import NetworkMonitor, NetworkMonitorTimeout

STREAM_URL = "https://example.com/async/stream?session=1"


def _make_harness(monkeypatch, *, inflight_value, grace=0.2, max_wait=30.0):
    monkeypatch.setattr(NetworkMonitor, "UNLOCKED_STREAM_POLL_SLICE", 0.02)
    wait_timeouts = []

    mon = NetworkMonitor.__new__(NetworkMonitor)
    mon.tab = None
    mon._event_handler = None
    mon._hard_timeout = 30.0
    mon._first_response_timeout = 30.0
    mon._first_stream_max_wait = max_wait
    mon._first_stream_inflight_grace = grace
    mon._response_interval = 0.02
    mon._prefetched_responses = deque()
    mon._stream_match_pattern = r"/async/stream(?:[/?#]|$)"
    mon._stream_match_mode = "regex"
    mon._stream_exclude_patterns = ()
    mon.parser = SimpleNamespace(get_id=lambda: "mock_parser")

    def _wait(timeout):
        wait_timeouts.append(timeout)
        time.sleep(min(float(timeout), 0.03))
        return False

    mon._wait_for_response = _wait
    mon._should_stop = lambda: False
    mon._append_network_debug_trace = lambda *a, **kw: None
    mon._inspect_inflight_stream_targets = lambda: inflight_value
    return mon, wait_timeouts


def test_no_inflight_and_empty_queue_falls_back_before_first_response_timeout(monkeypatch):
    mon, wait_timeouts = _make_harness(
        monkeypatch, inflight_value=0, grace=0.15, max_wait=30.0
    )
    t0 = time.perf_counter()
    with pytest.raises(NetworkMonitorTimeout) as excinfo:
        next(mon._stream_output_phase("cid-test"))
    elapsed = time.perf_counter() - t0
    assert "无在途目标流" in str(excinfo.value)
    assert elapsed < 3.0
    assert wait_timeouts and all(t <= 0.02 + 1e-6 for t in wait_timeouts)


def test_inflight_stream_in_progress_is_not_killed_by_short_inflight_grace(monkeypatch):
    mon, _ = _make_harness(
        monkeypatch,
        inflight_value=1,
        grace=0.1,
        max_wait=0.5,
    )
    t0 = time.perf_counter()
    with pytest.raises(NetworkMonitorTimeout) as excinfo:
        list(mon._stream_output_phase("cid-inflight"))
    elapsed = time.perf_counter() - t0
    assert "无在途目标流" not in str(excinfo.value)
    assert elapsed >= 0.4


def test_inflight_unknown_falls_back_to_bounded_max_wait(monkeypatch):
    mon, _ = _make_harness(
        monkeypatch,
        inflight_value=None,
        grace=0.1,
        max_wait=0.3,
    )
    t0 = time.perf_counter()
    with pytest.raises(NetworkMonitorTimeout):
        list(mon._stream_output_phase("cid-unknown"))
    assert time.perf_counter() - t0 < 3.0


def test_inspect_inflight_stream_targets_reads_request_ids_and_fallback():
    mon = NetworkMonitor.__new__(NetworkMonitor)
    mon._stream_match_pattern = r"/async/stream(?:[/?#]|$)"
    mon._stream_match_mode = "regex"
    mon._stream_exclude_patterns = ()

    p1 = SimpleNamespace(_raw_request={"request": {"url": STREAM_URL}})
    p2 = SimpleNamespace(_raw_request={"request": {"url": "https://example.com/other"}})
    raw_listener = SimpleNamespace(_request_ids={"a": p1, "b": p2})
    mon._listener = lambda: SimpleNamespace(raw=raw_listener)
    assert mon._inspect_inflight_stream_targets() == 1

    mon._listener = lambda: SimpleNamespace(
        raw=None, counters=lambda: {"running_targets": 3, "queued_packets": 0}
    )
    assert mon._inspect_inflight_stream_targets() == 3

    # Exceptions or missing listener degrade gracefully to None (never break the loop)
    mon._listener = lambda: None
    assert mon._inspect_inflight_stream_targets() is None
