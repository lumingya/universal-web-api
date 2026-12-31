from __future__ import annotations

import time
from types import SimpleNamespace

from app.core.workflow.executor import WorkflowExecutor


def _bare_executor() -> WorkflowExecutor:
    ex = WorkflowExecutor.__new__(WorkflowExecutor)
    ex._selectors = {
        "input_box": "textarea",
        "send_btn": "button[type='submit']",
    }
    ex._network_monitor = None
    ex.tab = SimpleNamespace(url="https://example.com/chat?state=empty")
    ex._context = {}
    ex._current_step_execution = None
    ex.SUBMIT_CONFIRM_WINDOW_SECONDS = 0.08
    ex.SUBMIT_FALLBACK_CONFIRM_WINDOW_SECONDS = 0.15
    return ex


def test_keypress_submit_focuses_input_and_runs_post_submit_confirm():
    ex = _bare_executor()
    calls = []

    ex._check_cancelled = lambda: False
    ex._capture_arena_page_error_baseline = lambda *a, **kw: None
    ex._prepare_page_fetch_capture = lambda: None
    ex._attempt_request_transport_send = lambda: False
    ex._has_pending_request_transport_prompt = lambda: False
    ex._wait_for_attachments_ready_before_send = lambda *a, **kw: calls.append("attachments")
    ex._focus_input_for_submit = lambda: calls.append("focus")
    ex._wait_for_send_button_ready_before_submit = lambda max_wait=3.0: calls.append("btn_ready")
    ex._safe_get_input_len_by_key = lambda k: 38
    ex._execute_keypress_combo = lambda key: calls.append(("press", key))
    ex._confirm_submit_or_click_fallback = lambda before_len, before_url: calls.append(
        ("confirm", before_len, before_url)
    )

    list(ex.execute_step("KEY_PRESS", "", "Enter", "Enter", False, {}, None))

    press_idx = calls.index(("press", "Enter"))
    assert calls.index("focus") < press_idx
    assert calls.index("btn_ready") < press_idx
    assert ("confirm", 38, ex.tab.url) in calls[press_idx:]
    assert calls.count(("press", "Enter")) == 1  # never double-submit


def test_confirm_skips_fallback_when_input_cleared():
    ex = _bare_executor()
    clicked = []
    ex._safe_get_input_len_by_key = lambda k: 0
    ex.page_looks_generating = lambda *a: False
    ex._click_element_with_configured_mode = lambda *a, **kw: clicked.append(a)

    ex._confirm_submit_or_click_fallback(38, ex.tab.url)
    assert clicked == []


def test_confirm_clicks_send_btn_when_input_not_cleared():
    ex = _bare_executor()
    state = {"len": 38}
    clicked = []
    baselines = []

    ex._safe_get_input_len_by_key = lambda k: state["len"]
    ex.page_looks_generating = lambda *a: False
    ex._focus_input_for_submit = lambda: None
    ex._wait_for_send_button_ready_before_submit = lambda max_wait=3.0: None
    ex.finder = SimpleNamespace(find_with_fallback=lambda *a, **kw: SimpleNamespace())
    ex._capture_dom_send_baseline = lambda reason: baselines.append(reason)

    def _click(ele, target_key, selector):
        clicked.append((target_key, selector))
        state["len"] = 0  # button click dispatched -> input cleared

    ex._click_element_with_configured_mode = _click

    t0 = time.perf_counter()
    ex._confirm_submit_or_click_fallback(38, ex.tab.url)
    elapsed = time.perf_counter() - t0

    assert clicked == [("send_btn", ex._selectors["send_btn"])]
    assert "click" in baselines
    assert elapsed < 1.5


def test_confirm_never_clicks_for_empty_input():
    ex = _bare_executor()
    ex.finder = SimpleNamespace(
        find_with_fallback=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not search"))
    )
    ex._confirm_submit_or_click_fallback(0, ex.tab.url)


def test_focus_input_for_submit_calls_text_handler():
    ex = _bare_executor()
    ele = SimpleNamespace()
    focused = []
    ex.finder = SimpleNamespace(find_with_fallback=lambda sel, key, timeout=0.6: ele)
    ex._text_handler = SimpleNamespace(
        ensure_input_focus=lambda e, log_failure=True: focused.append((e, log_failure))
    )
    ex._focus_input_for_submit()
    assert focused == [(ele, False)]


