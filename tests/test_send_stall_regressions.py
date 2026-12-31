from __future__ import annotations

import time
from types import MethodType, SimpleNamespace

from app.core.elements import ElementFinder
from app.core.workflow.attachment_monitor import AttachmentMonitor
from app.core.workflow.executor_send import WorkflowExecutorSendMixin


def test_send_selectors_keep_all_comma_groups():
    sel = ".send-plate-primary button[type='submit'], .send-plate-secondary button[type='submit']"
    groups = AttachmentMonitor._to_query_selectors(sel)
    assert len(groups) == 2
    assert "send-plate-primary" in groups[0]
    assert "send-plate-secondary" in groups[1]
    assert AttachmentMonitor._to_query_selectors("xpath://button") == []


def _make_gate_host(*, confirmed: bool, snap: dict):
    calls = []

    class _Monitor:
        def snapshot(self, *a, **kw):
            return snap

        def wait_until_ready(self, *a, **kw):
            calls.append(kw)
            return {"success": True}

    host = SimpleNamespace(
        _attachment_monitor=_Monitor(),
        _text_handler=SimpleNamespace(
            has_recent_attachment_upload=lambda: True,
            has_confirmed_upload_signal=lambda: confirmed,
        ),
        _image_handler=SimpleNamespace(has_recent_attachment_upload=lambda: False),
        _context={},
        _recent_attachment_age_seconds=lambda: 1.0,
        _should_wait_for_attachments_before_send=lambda: True,
        _get_attachment_monitor_flag=lambda key, default: default,
    )
    host._wait_for_attachments_ready_before_send = MethodType(
        WorkflowExecutorSendMixin._wait_for_attachments_ready_before_send, host
    )
    return host, calls


def test_send_gate_fast_path_returns_immediately_for_confirmed_upload(monkeypatch):
    monkeypatch.setattr(
        "app.core.workflow.executor_send.BrowserConstants",
        type("BC", (), {"get": staticmethod(lambda k, d=None: 0.8)})(),
    )
    host, calls = _make_gate_host(
        confirmed=True,
        snap={"pendingCount": 0, "pendingText": False, "sendBusy": False},
    )
    t0 = time.perf_counter()
    host._wait_for_attachments_ready_before_send("")
    assert time.perf_counter() - t0 < 0.2
    assert calls == []


def test_send_gate_caps_idle_timeout_when_waiting_needed():
    host, calls = _make_gate_host(
        confirmed=False,
        snap={"pendingCount": 1, "pendingText": True, "sendBusy": False},
    )
    host._wait_for_attachments_ready_before_send("")
    assert len(calls) == 1
    assert calls[0]["idle_timeout"] == 3.0
    assert calls[0]["hard_max_wait"] <= 6.0


def test_send_reliably_returns_on_initial_network_probe(monkeypatch):
    observed = []

    host = SimpleNamespace(
        stealth_mode=False,
        _check_cancelled=lambda: False,
        _has_recent_attachment_upload=lambda: True,
        _get_attachment_send_confirmation_profile=lambda: {
            "level": "medium",
            "attachment_observe_window": 8.0,
            "trust_network_activity": True,
            "trust_generating_indicator": True,
            "trust_send_disabled_with_input_shrink": True,
        },
        _get_send_confirmation_int=lambda k, d, **kw: 2,
        _get_send_confirmation_window=lambda k, d, **kw: float(d),
        _get_send_confirmation_flag=lambda k, d=False, **kw: True,
        _get_send_retry_action_config=lambda: {"retry_action": "click_send_btn", "key_combo": "Enter"},
        _format_send_retry_action=lambda cfg=None: "CLICK(send_btn)",
        _read_stable_send_input_len=lambda k, **kw: 0,
        _probe_attachment_readiness=lambda s: {},
        _wait_for_send_idle_before_action=lambda s: True,
        _network_monitor=SimpleNamespace(
            mark_send_attempt=lambda: None,
            poll_send_activity=lambda timeout=0.3: {
                "matched": True,
                "source": "response_packet",
            },
        ),
        _execute_click=lambda s, t, o: True,
        _require_send_action_dispatched=lambda d: None,
        _is_send_success=lambda a, b: False,
        _probe_send_post_click_state=lambda s: {"generating": False},
        _is_send_post_click_confirmed=lambda s: False,
        _observe_send_without_retry=lambda *a, **kw: observed.append(1) or False,
        _probe_attachment_state_probe=lambda a, tag: {},
        _build_send_attempt_state=lambda **kw: {},
        _evaluate_attachment_retry_decision=lambda *a, **kw: {"should_retry": False, "reason": "x"},
    )
    host._execute_click_send_reliably = MethodType(
        WorkflowExecutorSendMixin._execute_click_send_reliably, host
    )
    monkeypatch.setattr(time, "sleep", lambda s: None)
    t0 = time.perf_counter()
    host._execute_click_send_reliably("", "send_btn", False)
    assert time.perf_counter() - t0 < 0.5
    assert observed == []


def test_send_btn_fallback_search_respects_time_budget(monkeypatch):
    monkeypatch.setattr(ElementFinder, "_find_with_syntax", lambda self, s, timeout: None)
    monkeypatch.setattr(ElementFinder, "_is_visible_enabled", lambda self, e: False)
    f = ElementFinder(tab=None)
    t0 = time.perf_counter()
    found = f._find_send_button_safely("button.nonexistent-submit", timeout=0.3)
    elapsed = time.perf_counter() - t0
    assert found is None
    assert elapsed < 3.0
