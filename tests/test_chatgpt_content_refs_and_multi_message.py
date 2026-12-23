"""Regression tests for ChatGPT content_references safety and multi-message turns.

Covers:
1. ``client_defined_widget`` (e.g. ``category="code_block"``, ``alt=None``,
   ``safe_urls=[]``) must not erase fenced code blocks during streaming or in
   full message snapshots.
2. Whitespace-only ``matched_text`` entries (such as ``sources_footnote`` with
   ``matched_text=" "`` and ``alt=""``) must not strip spaces across the reply.
3. Unknown non-``hidden`` references without private PUA markers whose
   replacement is empty must leave plain text intact, while ``hidden`` refs and
   PUA-delimited inline/entity references still resolve normally.
4. Internal tool-call messages (e.g. ``recipient="web.run"``) and their
   subsequent patches/appends must be ignored without clobbering visible state.
5. Switching visible ``message.id`` mid-turn must flush any un-emitted tail of
   the previous message, reset per-message refs/dedupe state, separate messages
   cleanly, suppress replayed duplicate segments, and prevent delivered-suffix
   baseline collapse.
"""
from __future__ import annotations

import json
from typing import Any, Dict

from app.core.parsers.chatgpt_parser import ChatGPTParser


def _sse(event: str, payload: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def test_client_defined_widget_code_block_preserved_in_stream():
    parser = ChatGPTParser()
    code_block = (
        "```powershell\n"
        "$PSVersionTable.PSVersion\n"
        "Get-ChildItem -File\n"
        "```"
    )
    prefix = "Inspecting environment first.\n\nRun:\n\n"
    suffix = "\n\nWaiting for output."

    raw = _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": prefix})
    out1 = parser.parse_chunk(raw)["content"]

    raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": code_block})
    out2 = parser.parse_chunk(raw)["content"]

    raw += _sse(
        "delta",
        {
            "p": "/message/metadata/content_references",
            "o": "replace",
            "v": [
                {
                    "type": "client_defined_widget",
                    "category": "code_block",
                    "matched_text": code_block,
                    "alt": None,
                    "prompt_text": None,
                    "safe_urls": [],
                    "data": {
                        "language": "powershell",
                        "widget_type": "code_block",
                        "content": code_block,
                    },
                }
            ],
        },
    )
    out3 = parser.parse_chunk(raw)["content"]

    raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": suffix})
    out4 = parser.parse_chunk(raw)["content"]

    assert out1 + out2 + out3 + out4 == prefix + code_block + suffix
    assert parser._rewrite_gap == 0


def test_multiple_code_block_widgets_preserved_in_snapshot():
    parser = ChatGPTParser()
    block1 = "```python\nprint('one')\n```"
    block2 = "```python\nprint('two')\n```"
    text = f"First:\n\n{block1}\n\nSecond:\n\n{block2}\n\nDone."
    raw = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "m1",
                    "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": [text]},
                    "metadata": {
                        "content_references": [
                            {
                                "type": "client_defined_widget",
                                "category": "code_block",
                                "matched_text": block1,
                                "alt": None,
                                "safe_urls": [],
                            },
                            {
                                "type": "client_defined_widget",
                                "category": "code_block",
                                "matched_text": block2,
                                "alt": None,
                                "safe_urls": [],
                            },
                        ]
                    },
                }
            }
        },
    )
    out = parser.parse_chunk(raw)["content"]
    assert out == text
    assert block1 in out
    assert block2 in out


def test_sources_footnote_space_does_not_strip_spaces():
    parser = ChatGPTParser()
    text = "Get-ChildItem src -Recurse -File | Where-Object { $_.Name -match 'fill' }"
    raw = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "m-space",
                    "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": [text]},
                    "metadata": {
                        "content_references": [
                            {"type": "sources_footnote", "matched_text": " ", "alt": ""},
                        ]
                    },
                }
            }
        },
    )
    assert parser.parse_chunk(raw)["content"] == text


def test_hidden_and_pua_entity_refs_still_replaced():
    parser = ChatGPTParser()
    pua_cite = "\ue200cite\ue202turn0search0\ue201"
    pua_entity = '\ue200entity\ue202["type","Infinite Painter","alt"]\ue201'
    text = f"See {pua_entity}.{pua_cite}HIDDEN_MARKER"
    raw = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "m-ref",
                    "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": [text]},
                    "metadata": {
                        "content_references": [
                            {"type": "hidden", "matched_text": "HIDDEN_MARKER"},
                            {
                                "type": "webpage",
                                "matched_text": pua_cite,
                                "alt": "Docs",
                                "safe_urls": ["https://example.com"],
                            },
                        ]
                    },
                }
            }
        },
    )
    assert parser.parse_chunk(raw)["content"] == "See Infinite Painter.Docs (https://example.com)"


def test_unknown_empty_ref_without_pua_preserves_plain_text():
    parser = ChatGPTParser()
    text = "Preserve this plain phrase."
    raw = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "m-unk",
                    "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": [text]},
                    "metadata": {
                        "content_references": [
                            {
                                "type": "future_widget",
                                "matched_text": "plain phrase",
                                "alt": None,
                                "safe_urls": [],
                            },
                        ]
                    },
                }
            }
        },
    )
    assert parser.parse_chunk(raw)["content"] == text


def test_switching_message_id_clears_stale_refs_and_dedupe():
    parser = ChatGPTParser()
    raw = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-1",
                    "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": ["First ABC"]},
                    "metadata": {
                        "content_references": [
                            {"type": "hidden", "matched_text": "SECRET"},
                        ]
                    },
                }
            }
        },
    )
    assert parser.parse_chunk(raw)["content"] == "First ABC"
    raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": "X"})
    parser.parse_chunk(raw)
    assert parser._last_part_append.get(0) == "X"

    raw += _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-2",
                    "author": {"role": "assistant"},
                    "content": {"content_type": "text", "parts": ["Second "]},
                }
            }
        },
    )
    parser.parse_chunk(raw)
    assert parser._content_references == []
    assert parser._last_part_append == {}

    raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": "X"})
    parser.parse_chunk(raw)
    assert parser._message_parts.get(0) == "Second X"


def test_top_level_parts_snapshot_payload_applies_and_clears_dedupe():
    parser = ChatGPTParser()
    raw = _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": "X"})
    assert parser.parse_chunk(raw)["content"] == "X"
    assert parser._last_part_append.get(0) == "X"

    raw += _sse("delta", {"p": "/message/content/parts", "o": "replace", "v": ["Replaced "]} )
    assert parser.parse_chunk(raw)["content"] == ""
    assert parser._last_part_append == {}

    raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": "X"})
    assert parser.parse_chunk(raw)["content"] == "X"
    assert parser._message_parts.get(0) == "Replaced X"


def test_web_run_multi_message_turn_preserves_subsequent_reply():
    parser = ChatGPTParser()
    m1 = (
        "## Phase 3: Initial findings\n\n"
        "Switching to native shell commands without external dependencies.\n\n"
    )
    m2 = (
        "## Phase 4: Read implementation\n\n"
        "```powershell\n"
        "$files = @('src/engine/fill.ts', 'src/stores/tool.ts')\n"
        "Get-Content $files\n"
        "```\n\n"
        "Read-only check."
    )
    outputs = []
    raw = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-a",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "channel": "final",
                    "content": {"content_type": "text", "parts": [""]},
                }
            }
        },
    )
    outputs.append(parser.parse_chunk(raw)["content"])

    raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": m1})
    outputs.append(parser.parse_chunk(raw)["content"])

    # Internal tool-call message and its subsequent deltas must be ignored.
    raw += _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-tool",
                    "author": {"role": "assistant"},
                    "recipient": "web.run",
                    "content": {"content_type": "text", "parts": [""]},
                }
            }
        },
    )
    raw += _sse("delta", {"v": "INTERNAL_SEARCH_QUERY"})
    raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": "INTERNAL_PATCH"})
    outputs.append(parser.parse_chunk(raw)["content"])

    raw += _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-b",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "channel": "final",
                    "content": {"content_type": "text", "parts": [""]},
                }
            }
        },
    )
    outputs.append(parser.parse_chunk(raw)["content"])

    step = 25
    for i in range(0, len(m2), step):
        chunk = m2[i : i + step]
        raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": chunk})
        outputs.append(parser.parse_chunk(raw)["content"])

    full = "".join(outputs)
    assert full == m1 + m2
    assert "INTERNAL_SEARCH_QUERY" not in full
    assert "INTERNAL_PATCH" not in full
    assert parser._rewrite_gap == 0


def test_diverged_second_response_with_new_message_id_emits_full_message():
    parser = ChatGPTParser()
    m1 = "Phase 1 finished.\n\n"
    m2 = "## Phase 4\n\n```python\nprint('ok')\n```"
    body1 = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-a",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "channel": "final",
                    "content": {"content_type": "text", "parts": [m1]},
                }
            }
        },
    )
    out1 = parser.parse_chunk(body1)["content"]

    body2 = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-b",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "channel": "final",
                    "content": {"content_type": "text", "parts": [m2]},
                }
            }
        },
    )
    out2 = parser.parse_chunk(body2)["content"]
    assert out1 + out2 == m1 + m2
    assert parser._rewrite_gap == 0


def test_same_chunk_message_switch_flushes_previous_tail():
    parser = ChatGPTParser()
    raw = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-1",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "content": {"content_type": "text", "parts": ["First half."]},
                }
            }
        },
    )
    out1 = parser.parse_chunk(raw)["content"]
    raw += _sse("delta", {"p": "/message/content/parts/0", "o": "append", "v": " Tail."})
    raw += _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-2",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "content": {"content_type": "text", "parts": ["Second body."]},
                }
            }
        },
    )
    out2 = parser.parse_chunk(raw)["content"]
    assert out1 + out2 == "First half. Tail.\n\nSecond body."


def test_replayed_duplicate_message_suppressed():
    parser = ChatGPTParser()
    repeated = "This is a delivered segment longer than twenty-four characters to avoid filtering short titles."
    raw = _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-1",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "content": {"content_type": "text", "parts": [repeated]},
                }
            }
        },
    )
    out1 = parser.parse_chunk(raw)["content"]
    raw += _sse(
        "delta",
        {
            "v": {
                "message": {
                    "id": "msg-2",
                    "author": {"role": "assistant"},
                    "recipient": "all",
                    "content": {"content_type": "text", "parts": [repeated]},
                }
            }
        },
    )
    out2 = parser.parse_chunk(raw)["content"]
    assert out1 == repeated
    assert out2 == ""


def test_already_delivered_suffix_does_not_collapse_baseline():
    parser = ChatGPTParser()
    full = "Phase one explanation.\n\nNext:\n```python\nprint('hello')\n```\nDone."
    suffix = full[full.index("Next:"):]
    assert parser._compute_delta("", full) == full
    assert parser._compute_delta(full, suffix) == ""
    assert parser._delivered_content == full
    assert parser._compute_delta(full, suffix[:18]) == ""
    assert parser._delivered_content == full


def test_reset_clears_multi_message_state():
    parser = ChatGPTParser()
    parser._committed_delivered = "prev"
    parser._pending_flushed_delta = "tail"
    parser._active_message_id = "msg-1"
    parser._ignore_active_message = True
    parser._rewrite_gap = 2
    parser.reset()
    assert parser._committed_delivered == ""
    assert parser._pending_flushed_delta == ""
    assert parser._active_message_id == ""
    assert parser._ignore_active_message is False
    assert parser._rewrite_gap == 0