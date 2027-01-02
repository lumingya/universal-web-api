"""网络流超时回退 DOM 时的偏移坐标系对齐回归测试。

现场问题（通用机制，不依赖特定站点解析器）：
- 网络流按 Markdown 交付（含 ``` 围栏、行内反引号、** 粗体等语法字符），超时回退 DOM 时
  executor 只把「网络已发字符数」传给 StreamMonitor；
- DOM 快照文本（SNAPSHOT_JS / 自定义读取器）与网络 Markdown 的排版不同：例如代码块语言标签
  被渲染在围栏外、反引号被吞掉、额外带出工具栏按钮文本；
- StreamContext.apply_network_sent_offset 直接把这个字符数当成 DOM 文本下标硬切，导致：
  - DOM 坐标偏后时切在已交付内容甚至参数中间（如把命令切进半个单词里），丢掉工具调用头；
  - DOM 坐标偏前时 network_sent_offset_pending 一直挂起，直到 DOM 变长后才切，吞掉一段未交付的新内容。
"""

from __future__ import annotations

from app.core.network_monitor import NetworkMonitor
from app.core.stream_monitor import StreamContext, StreamMonitor
from app.core.workflow.executor import WorkflowExecutor


# 通用工具块示例：网络 Markdown 与 DOM 快照文本在工具块头部字符数不一致，
# 使得按网络长度切 DOM 文本时正好落进命令词 "Get-Content" 中间。
SENT_MD = (
    "Preparing command (`config.json` and **bold**).\n\n"
    "```tool\n"
    "function_call\n"
    "  run_terminal_command\n"
    "  [command]\n"
    "Get-Con"
)

# DOM 快照文本：行内反引号/粗体被剥掉，代码块语言标签放在围栏外，且已渲染到完整命令末尾。
DOM_RAW_TEXT = (
    "Preparing command (config.json and bold).\n\n"
    "tool\n\n```\n"
    "function_call\n"
    "  run_terminal_command\n"
    "  [command]\n"
    "Get-Content -Path config.json -Raw\n"
    "  [/command]\n"
    ");\n"
    "```\n\nUse code with caution."
)

# 与网络流同一份 Markdown 渲染规则的 DOM 读取器产出的完整正文。
CLEAN_MD = (
    "Preparing command (`config.json` and **bold**).\n\n"
    "```tool\n"
    "function_call\n"
    "  run_terminal_command\n"
    "  [command]\n"
    "Get-Content -Path config.json -Raw\n"
    "  [/command]\n"
    ");\n"
    "```"
)


def test_legacy_length_offset_corrupts_tool_block_boundary() -> None:
    """证明未对齐长度硬切的问题在夹具上确实存在（旧逻辑会把正文切坏）。"""
    assert len(SENT_MD) != DOM_RAW_TEXT.index("Get-Content")
    legacy_ctx = StreamContext()
    legacy_ctx.active_turn_baseline_len = 0
    assert legacy_ctx.apply_network_sent_offset(len(SENT_MD), DOM_RAW_TEXT)
    legacy_slice, _, _ = legacy_ctx.calculate_diff(DOM_RAW_TEXT)
    combined = SENT_MD + legacy_slice
    assert combined != DOM_RAW_TEXT and combined != CLEAN_MD
    assert "Get-Content -Path config.json -Raw" not in combined
    assert "Use code with caution." in combined


def test_apply_network_sent_offset_aligns_exact_delivered_text() -> None:
    ctx = StreamContext()
    ctx.active_turn_baseline_len = 0
    ok = ctx.apply_network_sent_offset(len(SENT_MD), CLEAN_MD, sent_text=SENT_MD)
    assert ok is True
    assert ctx.network_sent_offset_pending is False

    diff, use_history, reason = ctx.calculate_diff(CLEAN_MD)
    assert use_history is False
    assert reason is None
    combined = SENT_MD + diff
    assert combined == CLEAN_MD
    expected_open = "```tool\nfunction_call\n  run_terminal_command\n  [command]\nGet-Content"
    assert expected_open in combined
    assert "Use code with caution." not in combined

    ctx.update_after_send(diff, CLEAN_MD)
    grown = CLEAN_MD + "\nnext section"
    diff2, _, _ = ctx.calculate_diff(grown)
    assert diff2 == "\nnext section"


def test_apply_network_sent_offset_keeps_legacy_fallback_without_matching_text() -> None:
    ctx = StreamContext()
    ctx.active_turn_baseline_len = 0
    current = "0123456789abcdef"
    ok = ctx.apply_network_sent_offset(10, current, sent_text="unrelated prefix text")
    assert ok is True
    assert ctx.sent_content_length == 10


def _make_monitor_with_raw_snapshot(raw_text: str) -> StreamMonitor:
    monitor = StreamMonitor.__new__(StreamMonitor)
    monitor._dom_text_reader = None
    raw_snap = {
        "groups_count": 1,
        "anchor": "a1",
        "text": raw_text,
        "text_len": len(raw_text),
        "is_generating": False,
        "image_count": 0,
    }
    monitor._run_page_snapshot = lambda selector, anchor: {"ok": True}
    monitor._snapshot_from_page_data = lambda *a, **kw: dict(raw_snap)
    monitor._legacy_latest_message_snapshot = lambda selector: dict(raw_snap)
    monitor._legacy_snapshot_prefer_anchor = lambda selector, anchor: dict(raw_snap)
    monitor._select_candidate_element = lambda eles: (eles[0], None)
    monitor.extractor = type("Ex", (), {"extract_text": lambda self, el: raw_text})()
    monitor.finder = type("F", (), {"find_all": lambda self, s, timeout=1: [object()]})()
    return monitor


def test_bound_dom_text_reader_keeps_snapshot_coordinates_consistent() -> None:
    monitor = _make_monitor_with_raw_snapshot(DOM_RAW_TEXT)
    assert monitor._get_latest_message_snapshot("main")["text"] == DOM_RAW_TEXT

    monitor.bind_dom_text_reader(lambda sel: CLEAN_MD if sel == "main" else "")
    for got in (
        monitor._get_latest_message_snapshot("main"),
        monitor._get_snapshot_prefer_anchor("main", None),
        monitor._get_active_turn_text("main"),
    ):
        text = got if isinstance(got, str) else got["text"]
        assert text == CLEAN_MD
        assert "Get-Content -Path config.json -Raw" in text
        assert "Use code with caution." not in text

    # 绑定读取器后：用网络实际交付原文对齐，拼接结果严格等于干净 Markdown
    snap = monitor._get_snapshot_prefer_anchor("main", None)
    ctx = StreamContext()
    ctx.active_turn_baseline_len = 0
    assert ctx.apply_network_sent_offset(len(SENT_MD), snap["text"], sent_text=SENT_MD)
    diff, _, _ = ctx.calculate_diff(snap["text"])
    assert SENT_MD + diff == CLEAN_MD


def test_dom_text_reader_skips_unfound_target_and_clears_on_error() -> None:
    monitor = StreamMonitor.__new__(StreamMonitor)
    empty_snap = {"groups_count": 0, "text": "", "text_len": 0}
    monitor._run_page_snapshot = lambda s, a: {"ok": True}
    monitor._snapshot_from_page_data = lambda *a, **kw: dict(empty_snap)
    monitor.bind_dom_text_reader(lambda sel: "previous turn text")
    assert monitor._get_latest_message_snapshot("main")["text"] == ""

    monitor2 = _make_monitor_with_raw_snapshot(DOM_RAW_TEXT)

    def _boom(sel: str) -> str:
        raise RuntimeError("cdp timeout")

    monitor2.bind_dom_text_reader(_boom)
    assert monitor2._get_latest_message_snapshot("main")["text"] == ""


def test_executor_dom_fallback_kwargs_pass_matching_delivered_text() -> None:
    executor = WorkflowExecutor.__new__(WorkflowExecutor)
    executor._stream_monitor = None
    executor._page_fetch_capture = None
    executor._network_monitor = type(
        "NM",
        (),
        {
            "get_total_content_chars": lambda self: len(SENT_MD),
            "get_delivered_text": lambda self: SENT_MD,
        },
    )()
    kwargs = executor._build_dom_fallback_kwargs()
    assert kwargs["sent_content_length"] == len(SENT_MD)
    assert kwargs["sent_content_text"] == SENT_MD

    # page capture 把已发长度推高后与原文长度不再相等，撤掉原文防止错误前缀对齐
    executor._page_fetch_capture = type(
        "PF", (), {"get_sent_content_length": lambda self: len(SENT_MD) + 50}
    )()
    kwargs2 = executor._build_dom_fallback_kwargs()
    assert kwargs2["sent_content_length"] == len(SENT_MD) + 50
    assert "sent_content_text" not in kwargs2

    # 未提供 get_delivered_text 的旧式监听器 mock 不会炸
    executor._page_fetch_capture = None
    executor._network_monitor = type(
        "OldNM", (), {"get_total_content_chars": lambda self: 20}
    )()
    kwargs3 = executor._build_dom_fallback_kwargs()
    assert kwargs3 == {"sent_content_length": 20}


def test_network_monitor_exposes_delivered_text() -> None:
    nm = NetworkMonitor.__new__(NetworkMonitor)
    nm._delivered_stream_text = SENT_MD
    assert nm.get_delivered_text() == SENT_MD
