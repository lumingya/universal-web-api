from contextlib import contextmanager

import pytest

from app.core.config import WorkflowError
from app.core.workflow.executor import WorkflowExecutor
from app.core.workflow.executor_actions import WorkflowExecutorActionMixin
from app.core.workflow.executor_send import WorkflowExecutorSendMixin
from app.core.page_lifecycle import BACKGROUND_WAKE_CDP_TIMEOUT


class _StrictRunJsTab:
    def __init__(self):
        self.payload = None

    def run_js(self, script, argument, timeout):
        assert isinstance(argument, dict)
        assert "payload.probes" in script
        assert timeout == 1.0
        self.payload = argument
        return [
            {
                "target": probe["target"],
                "state": probe["state"],
                "present": False,
                "visible": False,
                "matched": probe["state"] == "absent",
            }
            for probe in argument["probes"]
        ]


def test_click_verification_wraps_probe_list_for_drissionpage():
    executor = WorkflowExecutorActionMixin.__new__(WorkflowExecutorActionMixin)
    executor.tab = _StrictRunJsTab()
    executor._selectors = {"retry button": "button.retry"}

    result = executor._probe_click_verification_conditions(
        [{"target": "retry button", "state": "absent"}]
    )

    assert executor.tab.payload == {
        "probes": [
            {
                "target": "retry button",
                "selector": "button.retry",
                "state": "absent",
            }
        ]
    }
    assert result == [
        {
            "target": "retry button",
            "state": "absent",
            "present": False,
            "visible": False,
            "matched": True,
        }
    ]


class _RectUnavailableElement:
    _backend_id = 4225

    @property
    def rect(self):
        raise RuntimeError("rect unavailable")


class _BoxModelTab:
    def __init__(self):
        self.calls = []

    def run_cdp(self, method, **kwargs):
        self.calls.append((method, kwargs))
        return {
            "model": {
                "content": [10, 20, 110, 20, 110, 60, 10, 60],
            }
        }


def test_element_position_falls_back_to_native_cdp_box_model():
    executor = WorkflowExecutorActionMixin.__new__(WorkflowExecutorActionMixin)
    executor.tab = _BoxModelTab()

    position = executor._get_element_viewport_pos(_RectUnavailableElement())

    assert position == (60, 40)
    assert executor.tab.calls == [
        (
            "DOM.getBoxModel",
            {
                "backendNodeId": 4225,
                "_timeout": BACKGROUND_WAKE_CDP_TIMEOUT,
            },
        )
    ]


def test_box_model_skips_degenerate_content_quad():
    executor = WorkflowExecutorActionMixin.__new__(WorkflowExecutorActionMixin)

    class _BorderBoxModelTab:
        @staticmethod
        def run_cdp(_method, **_kwargs):
            return {
                "model": {
                    "content": [20, 30, 20, 30, 20, 30, 20, 30],
                    "border": [15, 25, 125, 25, 125, 65, 15, 65],
                }
            }

    executor.tab = _BorderBoxModelTab()

    assert executor._get_element_viewport_pos(_RectUnavailableElement()) == (70, 45)


class _StopOnlyFinder:
    _last_send_btn_blocked_by_stop = True

    @staticmethod
    def find_with_fallback(_selector, _target_key):
        return None


def test_send_click_reports_not_dispatched_when_only_stop_button_exists():
    executor = WorkflowExecutorActionMixin.__new__(WorkflowExecutorActionMixin)
    executor.finder = _StopOnlyFinder()
    executor._check_cancelled = lambda: False
    pressed_keys = []
    executor._execute_keypress = pressed_keys.append

    @contextmanager
    def interaction_slot(_action, _target_key):
        yield True

    executor._page_interaction_slot = interaction_slot

    dispatched = executor._execute_click("button.send", "send_btn", optional=False)

    assert dispatched is False
    assert pressed_keys == []


def test_preexisting_generation_is_waited_out_before_send():
    executor = WorkflowExecutorSendMixin.__new__(WorkflowExecutorSendMixin)
    states = iter(
        [
            {"generating": True, "sendLooksLikeStop": True},
            {"generating": False, "sendLooksLikeStop": False},
        ]
    )
    executor._probe_send_post_click_state = lambda _selector: next(states)
    executor._get_send_confirmation_window = lambda *_args, **_kwargs: 0.02
    executor._check_cancelled = lambda: False

    assert executor._wait_for_send_idle_before_action("button.send") is True


def test_send_state_probe_does_not_match_stop_text_in_unrelated_aria_labels():
    executor = WorkflowExecutorSendMixin.__new__(WorkflowExecutorSendMixin)
    captured = {}

    class _ProbeTab:
        @staticmethod
        def run_js(script):
            captured["script"] = script
            return {}

    executor.tab = _ProbeTab()
    executor._selectors = {
        "stop_btn": 'ms-run-button button[type="button"]',
        "generating_indicator": 'ms-run-button button[type="button"], ms-run-button span.spin',
    }

    executor._probe_send_post_click_state("button.send")

    script = captured["script"]
    assert 'button[aria-label*="Stop"]' not in script
    assert 'button[aria-label*="stop"]' not in script
    assert 'button[aria-label*="停止"]' not in script
    assert 'button[aria-label="Stop generating" i]' in script


def test_stealth_send_does_not_confirm_when_click_was_skipped():
    executor = WorkflowExecutorSendMixin.__new__(WorkflowExecutorSendMixin)
    executor._context = {"images": []}
    executor._network_monitor = None
    executor._get_send_confirmation_flag = lambda *_args, **_kwargs: True
    executor._read_stable_send_input_len = lambda *_args, **_kwargs: 12
    executor._wait_for_send_idle_before_action = lambda _selector: True
    executor._execute_click = lambda *_args, **_kwargs: False

    with pytest.raises(WorkflowError, match="send_action_not_dispatched"):
        executor._execute_click_send_stealth("button.send", "send_btn", optional=False)


def test_click_verification_passes_in_battle_mode_when_other_retry_button_present():
    """测试在 Battle 模式下，页面存在两个 retry button，点击后 stop_btn 出现，通过 match=any 成功确认"""
    executor = WorkflowExecutorActionMixin.__new__(WorkflowExecutorActionMixin)
    executor._check_cancelled = lambda: False

    # 模拟 DOM 状态探测结果：retry button 仍然存在 (present=True, visible=True)，但 stop_btn 出现 (visible=True)
    class _BattleDomTab:
        @staticmethod
        def run_js(script, argument, timeout):
            return [
                {
                    "target": "retry button",
                    "state": "absent",
                    "present": True,
                    "visible": True,
                    "matched": False,
                },
                {
                    "target": "stop_btn",
                    "state": "visible",
                    "present": True,
                    "visible": True,
                    "matched": True,
                },
            ]

    executor.tab = _BattleDomTab()
    executor._selectors = {
        "retry button": "button.retry",
        "stop_btn": "button.stop",
    }

    verification = {
        "match": "any",
        "timeout": 1.0,
        "poll_interval": 0.05,
        "conditions": [
            {"target": "retry button", "state": "absent"},
            {"target": "stop_btn", "state": "visible"},
        ],
    }

    confirmed = executor._wait_for_click_verification(verification)
    assert confirmed is True


def test_optional_click_skips_verification_when_target_not_found():
    """测试当步骤为 optional 且未找到元素时，直接跳过 verification 轮询"""
    executor = WorkflowExecutor.__new__(WorkflowExecutor)
    executor._current_step_execution = {
        "retry": {"enabled": True, "max_attempts": 2, "interval": 0.1},
        "verification": {
            "enabled": True,
            "match": "all",
            "conditions": [{"target": "retry button", "state": "absent"}],
        },
    }
    verification_called = False

    def mock_wait_verification(_ver):
        nonlocal verification_called
        verification_called = True
        return True

    executor._wait_for_click_verification = mock_wait_verification
    executor._execute_click = lambda _s, _k, _o: False  # 未找到元素返回 False

    executor._execute_click_with_step_policy("button.retry", "retry button", optional=True)

    assert verification_called is False


def test_optional_click_does_not_raise_error_when_verification_fails():
    """测试可选步骤若点击发生但 verification 超时未通过，不抛出硬异常"""
    executor = WorkflowExecutor.__new__(WorkflowExecutor)
    executor._current_step_execution = {
        "retry": {"enabled": False},
        "verification": {
            "enabled": True,
            "conditions": [{"target": "some_btn", "state": "absent"}],
        },
    }
    executor._wait_for_click_verification = lambda _v: False
    executor._execute_click = lambda _s, _k, _o: True

    # 应该正常结束，不抛出 WorkflowError("click_verification_failed")
    executor._execute_click_with_step_policy("button.some", "some_btn", optional=True)

def test_arena_pre_send_interrupts_existing_generation():
    executor = WorkflowExecutorSendMixin.__new__(WorkflowExecutorSendMixin)
    states = iter([
        {"generating": True, "stopBtnFound": True},
        {"generating": False, "stopBtnFound": False},
    ])
    executor._probe_send_post_click_state = lambda _s: next(states)
    executor._is_arena_page = lambda: True
    executor._get_send_confirmation_flag = lambda _k, _default, **_kw: True
    interrupted_called = False
    def mock_interrupt():
        nonlocal interrupted_called
        interrupted_called = True
        return True
    executor._interrupt_arena_existing_generation = mock_interrupt
    executor._get_send_confirmation_window = lambda _k, _default, **_kw: 0.01
    executor._check_cancelled = lambda: False

    res = executor._wait_for_send_idle_before_action("button.send")
    assert res is True
    assert interrupted_called is True


def test_non_arena_page_skips_pre_send_interrupt():
    executor = WorkflowExecutorSendMixin.__new__(WorkflowExecutorSendMixin)
    states = iter([
        {"generating": True, "stopBtnFound": True},
        {"generating": False, "stopBtnFound": False},
    ])
    executor._probe_send_post_click_state = lambda _s: next(states)
    executor._is_arena_page = lambda: False
    interrupted_called = False
    def mock_interrupt():
        nonlocal interrupted_called
        interrupted_called = True
        return True
    executor._interrupt_arena_existing_generation = mock_interrupt
    executor._get_send_confirmation_window = lambda _k, _default, **_kw: 0.01
    executor._check_cancelled = lambda: False

    res = executor._wait_for_send_idle_before_action("button.send")
    assert res is True
    assert interrupted_called is False

def test_arena_pre_send_interrupt_aborts_when_cancelled_during_cooldown():
    executor = WorkflowExecutorSendMixin.__new__(WorkflowExecutorSendMixin)
    executor._probe_send_post_click_state = lambda _s: {"generating": True, "stopBtnFound": True}
    executor._is_arena_page = lambda: True
    executor._get_send_confirmation_flag = lambda _k, _default, **_kw: True
    executor._interrupt_arena_existing_generation = lambda: True
    executor._get_send_confirmation_window = lambda _k, _default, **_kw: 0.01
    # 模拟在冷却后变为取消态
    cancelled_states = iter([False, True])
    executor._check_cancelled = lambda: next(cancelled_states)

    res = executor._wait_for_send_idle_before_action("button.send")
    assert res is False


def test_click_verification_probe_supports_xpath_and_css_prefixes():
    executor = WorkflowExecutorActionMixin.__new__(WorkflowExecutorActionMixin)
    recorded = {}

    class _CaptureScriptTab:
        @staticmethod
        def run_js(script, argument, timeout):
            recorded["script"] = script
            recorded["argument"] = argument
            return [
                {"target": p["target"], "state": p["state"], "present": True, "visible": True, "matched": True}
                for p in argument["probes"]
            ]

    executor.tab = _CaptureScriptTab()
    executor._selectors = {
        "xpath_target": "//gem-menu-item[contains(., '3.8 Flash')]",
        "css_target": "css:button[aria-label='发送']",
    }

    result = executor._probe_click_verification_conditions([
        {"target": "xpath_target", "state": "visible"},
        {"target": "css_target", "state": "visible"},
        {"target": "//direct/xpath", "state": "present"},
    ])

    assert len(result) == 3
    assert all(r["matched"] for r in result)
    assert "document.evaluate" in recorded["script"]
    assert "lower.startsWith('xpath:')" in recorded["script"]
    assert "element.ownerElement" in recorded["script"]
    assert "if (!raw)" in recorded["script"]
    assert recorded["argument"]["probes"] == [
        {"target": "xpath_target", "selector": "//gem-menu-item[contains(., '3.8 Flash')]", "state": "visible"},
        {"target": "css_target", "selector": "css:button[aria-label='发送']", "state": "visible"},
        {"target": "//direct/xpath", "selector": "//direct/xpath", "state": "present"},
    ]


def test_click_verification_probe_handles_empty_prefixed_selectors():
    executor = WorkflowExecutorActionMixin.__new__(WorkflowExecutorActionMixin)
    recorded = {}

    class _CaptureTab:
        @staticmethod
        def run_js(script, argument, timeout):
            recorded["script"] = script
            recorded["argument"] = argument
            return []

    executor.tab = _CaptureTab()
    executor._selectors = {
        "empty_xpath": "xpath:   ",
        "empty_css": "CSS:   ",
    }
    executor._probe_click_verification_conditions([
        {"target": "empty_xpath", "state": "absent"},
        {"target": "empty_css", "state": "hidden"},
    ])
    assert "if (!raw)" in recorded["script"]
    assert "reason: 'missing_selector'" in recorded["script"]
    assert recorded["argument"]["probes"] == [
        {"target": "empty_xpath", "selector": "xpath:", "state": "absent"},
        {"target": "empty_css", "selector": "CSS:", "state": "hidden"},
    ]


def test_wait_for_element_interactable_fast_path():
    from app.core.workflow.executor_interaction import WorkflowExecutorInteractionMixin

    class _DummyExecutor(WorkflowExecutorInteractionMixin):
        def __init__(self):
            self._refreshed = False

        def _get_page_interaction_settings(self):
            return {
                "ready_timeout": 5.0,
                "stable_samples": 2,
                "sample_interval": 0.05,
                "rect_tolerance": 3,
            }

        def _get_recent_fill_send_wait_timeout(self, target_key, base_timeout):
            return 5.0

        def _check_cancelled(self):
            return False

        def _sample_element_interactable_state(self, ele):
            return {
                "interactable": True,
                "connected": True,
                "rect": {"x": 100, "y": 200, "width": 32, "height": 32},
            }

        def _refresh_target_element(self, selector, target_key, *, timeout=0.3):
            self._refreshed = True
            return None

    executor = _DummyExecutor()
    dummy_element = object()
    import time
    start = time.perf_counter()
    result = executor._wait_for_element_interactable(dummy_element, "button.send", "send_btn")
    elapsed = time.perf_counter() - start

    assert result is dummy_element
    assert not executor._refreshed, "可交互元素不应触发多余的 _refresh_target_element"
    assert elapsed < 0.3, f"快速通行应在极短时间内完成，实际耗时 {elapsed:.2f}s"


def test_wait_for_element_interactable_refreshes_when_disconnected():
    from app.core.workflow.executor_interaction import WorkflowExecutorInteractionMixin

    class _DummyExecutor(WorkflowExecutorInteractionMixin):
        def __init__(self):
            self.refresh_count = 0
            self.calls = 0

        def _get_page_interaction_settings(self):
            return {
                "ready_timeout": 1.0,
                "stable_samples": 2,
                "sample_interval": 0.02,
                "rect_tolerance": 3,
            }

        def _get_recent_fill_send_wait_timeout(self, target_key, base_timeout):
            return 1.0

        def _check_cancelled(self):
            return False

        def _sample_element_interactable_state(self, ele):
            self.calls += 1
            if ele == "initial":
                return {"interactable": False, "connected": False}
            return {
                "interactable": True,
                "connected": True,
                "rect": {"x": 100, "y": 200, "width": 32, "height": 32},
            }

        def _refresh_target_element(self, selector, target_key, *, timeout=0.3):
            self.refresh_count += 1
            return "new_element"

    executor = _DummyExecutor()
    result = executor._wait_for_element_interactable("initial", "button.send", "send_btn")

    assert result == "new_element"
    assert executor.refresh_count >= 1, "初始节点失效时应触发刷新"


