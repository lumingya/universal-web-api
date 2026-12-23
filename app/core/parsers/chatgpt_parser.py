"""
chatgpt_parser.py - ChatGPT 响应解析器

响应格式特征：
- SSE (Server-Sent Events) 流式响应
- 使用 v1 delta 编码
- 增量文本通过 event: delta 事件传递
- 结束标志: data: [DONE]
"""

import json
import re
from typing import Dict, Any, List, Optional

from app.core.config import logger
from .base import ResponseParser


class ChatGPTParser(ResponseParser):
    """
    ChatGPT API 响应解析器

    URL 特征: /backend-api/f/conversation
    响应格式: SSE (text/event-stream) with v1 delta encoding
    """

    def __init__(self):
        self._accumulated_content = ""
        self._last_raw_length = 0
        self._last_raw_response = ""
        self._rendered_content = ""
        # Text actually handed to the consumer. SSE is append-only, so the
        # increment must be measured against what was delivered, not
        # against the previous snapshot -- snapshots get rewritten in place.
        self._delivered_content = ""
        # Previously committed assistant messages in a multi-message turn (e.g.
        # before/after internal tool calls); used for cross-message deduplication.
        self._committed_delivered = ""
        self._pending_flushed_delta = ""
        self._active_message_id = ""
        self._ignore_active_message = False
        # 流内改写次数（基线重同步计数，供日志与收尾观测）。
        self._rewrite_gap = 0
        self._message_parts: Dict[int, str] = {}
        self._message_parts_joined = ""
        self._message_parts_dirty = False
        self._content_references: List[Dict[str, Any]] = []
        self._content_references_sorted: List[Dict[str, Any]] = []
        self._content_references_dirty = False
        self._active_part_index: Optional[int] = None
        # Raw text of the last append delivered to each part. The site
        # re-sends the same append patch (overlapping SSE frames or a
        # retry); taking it verbatim appends the same sentence twice --
        # the UI then shows ``X X`` for a single phrase.
        self._last_part_append: Dict[int, str] = {}
        self._pending_sse_chunk = ""
        self._ref_start = "\ue200"
        self._ref_end = "\ue201"
        self._ref_sep = "\ue202"
        self._media_generation_state: Dict[str, Any] = {}
        self._inline_ref_pattern = re.compile(
            rf"{re.escape(self._ref_start)}([^{re.escape(self._ref_sep)}{re.escape(self._ref_end)}]+)"
            rf"{re.escape(self._ref_sep)}(.*?){re.escape(self._ref_end)}",
            re.DOTALL,
        )
        self._dangling_ref_pattern = re.compile(
            rf"{re.escape(self._ref_start)}[^{re.escape(self._ref_end)}]*$",
            re.DOTALL,
        )

    def parse_chunk(self, raw_response: str) -> Dict[str, Any]:
        """
        解析SSE响应流（返回增量）
        """
        result = {
            "content": "",
            "images": [],
            "done": False,
            "error": None
        }

        try:
            # 确保是字符串
            if isinstance(raw_response, bytes):
                raw_response = raw_response.decode('utf-8', errors='ignore')

            if not isinstance(raw_response, str):
                raw_response = str(raw_response)

            # 只处理新增部分；非前缀新快照会在 helper 内重置解析状态。
            new_data = self._prepare_incremental_raw_response(raw_response)
            if getattr(self, "_snapshot_diverged", False):
                # 全量快照重放前重建 parts 状态，防止 append 操作被二次应用。
                self._snapshot_diverged = False
                self._reset_parts_for_replay()
            if not new_data:
                return result

            # 解析新增的SSE事件
            delta_content, done = self._parse_sse_chunk(new_data)

            if delta_content:
                result["content"] = delta_content
                self._accumulated_content += delta_content

            # 检测结束标志
            if done:
                result["done"] = True

        except Exception as e:
            logger.debug(f"[ChatGPTParser] 解析异常: {e}")
            result["error"] = str(e)

        return result

    def _parse_sse_chunk(self, chunk: str) -> tuple[str, bool]:
        """解析SSE数据块，提取文本增量"""
        chunk = self._extract_complete_sse_chunk(chunk)
        if not chunk:
            return "", False

        previous_content = self._rendered_content
        done = False

        for current_event, data in self._iter_sse_json_events(chunk):
            if not isinstance(data, dict):
                continue
            self._consume_event(current_event, data)

        for raw_line in str(chunk or "").split('\n'):
            line = raw_line.strip()
            if line.startswith("data:") and line[5:].strip() == "[DONE]":
                done = True
                break

        current_content = self._render_visible_text()
        self._rendered_content = current_content
        flushed = getattr(self, "_pending_flushed_delta", "")
        if flushed:
            self._pending_flushed_delta = ""
        delta = self._compute_delta(previous_content, current_content)
        return f"{flushed}{delta}", done

    def _extract_complete_sse_chunk(self, chunk: str) -> str:
        """Buffer partial SSE frames until a blank line terminates the event."""
        combined = f"{self._pending_sse_chunk}{str(chunk or '')}"
        if not combined:
            return ""

        normalized = combined.replace("\r\n", "\n").replace("\r", "\n")
        parts = normalized.split("\n\n")
        if normalized.endswith("\n\n"):
            self._pending_sse_chunk = ""
            complete_parts = parts[:-1]
        elif normalized.rstrip("\n").endswith("data: [DONE]"):
            self._pending_sse_chunk = ""
            complete_parts = [normalized.rstrip("\n")]
        else:
            tail = parts.pop() if parts else normalized
            # DeepSeek and Qwen both have a final flush point; ChatGPT did not.
            # When the last frame of a stream never receives its blank-line
            # terminator it stayed in ``_pending_sse_chunk`` forever, so the
            # whole tail disappeared once the stream ended. Observed as replies
            # stopping mid-tag at ``[/wait`` or ``[waitForCompletion``, which
            # made the downstream tool parser report
            # "waitForCompletion must be a boolean".
            #
            # If the tail block already holds only complete ``data:`` payloads,
            # it is a settled frame -- emit it instead of buffering it.
            if self._is_settled_sse_frame(tail):
                self._pending_sse_chunk = ""
                complete_parts = parts + [tail]
            else:
                self._pending_sse_chunk = tail
                complete_parts = parts

        if not complete_parts:
            return ""
        return "\n\n".join(complete_parts) + "\n\n"

    @staticmethod
    def _is_settled_sse_frame(block: str) -> bool:
        """Whether ``block`` is a complete SSE frame with no partial payload.

        Returns True only when every non-empty ``data:`` line parses as JSON
        (or is the ``[DONE]`` sentinel) and at least one such line exists.
        A frame that is still growing will fail ``json.loads`` on its last
        line and be buffered as before.
        """
        text = str(block or "").strip()
        if not text:
            return False
        saw_payload = False
        for raw_line in text.split("\n"):
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == "[DONE]":
                saw_payload = True
                continue
            try:
                json.loads(payload)
            except Exception:
                return False
            saw_payload = True
        return saw_payload

    def _iter_sse_json_events(self, chunk: str):
        """遍历 SSE 中可解析为 JSON 的事件。"""
        current_event = None

        for raw_line in str(chunk or "").split('\n'):
            line = raw_line.strip()

            if not line:
                current_event = None
                continue

            if line.startswith('event:'):
                current_event = line[6:].strip()
                continue

            if not line.startswith('data:'):
                continue

            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue

            try:
                payload = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            yield current_event, payload

    def _consume_event(self, event_name: Optional[str], data: Dict[str, Any]) -> None:
        self._update_media_generation_state(event_name, data)
        if event_name != "delta":
            return

        operations: List[Dict[str, Any]] = []
        if data.get("o") == "patch" and isinstance(data.get("v"), list):
            operations = [item for item in data.get("v", []) if isinstance(item, dict)]
        elif isinstance(data.get("v"), list):
            operations = [item for item in data.get("v", []) if isinstance(item, dict)]
        elif isinstance(data.get("p"), str) and data.get("o") is not None:
            operations = [data]

        if operations:
            if getattr(self, "_ignore_active_message", False):
                return
            for operation in operations:
                self._apply_operation(operation)
            return

        # Top-level parts snapshot payload (v is a list of strings, not an op list).
        if isinstance(data.get("v"), list) and data.get("p") and data.get("o"):
            if getattr(self, "_ignore_active_message", False):
                return
            self._apply_operation(data)
            return

        value = data.get("v")
        if isinstance(value, str) and self._active_part_index is not None:
            if getattr(self, "_ignore_active_message", False):
                return
            self._append_message_part(self._active_part_index, value)
            return

        self._sync_message_snapshot_from_payload(data)

    def _sync_message_snapshot_from_payload(self, payload: Dict[str, Any]) -> None:
        message = None
        value = payload.get("v")
        if isinstance(value, dict) and isinstance(value.get("message"), dict):
            message = value.get("message") or {}
        elif isinstance(payload.get("message"), dict):
            message = payload.get("message") or {}

        if not isinstance(message, dict):
            return

        author = message.get("author") or {}
        if str(author.get("role") or "").strip().lower() != "assistant":
            return

        content = message.get("content") or {}
        if not isinstance(content, dict):
            return

        if str(content.get("content_type") or "").strip().lower() != "text":
            return

        # Internal tool-call messages (e.g. recipient="web.run") are not
        # user-visible replies; ignore them and their subsequent deltas so they
        # do not overwrite the active visible message state.
        recipient = str(message.get("recipient") or "").strip().lower()
        if recipient and recipient != "all":
            self._ignore_active_message = True
            return
        self._ignore_active_message = False

        # When switching to a new visible message.id (common after a tool-call
        # message mid-turn), flush any undelivered tail of the previous message,
        # commit it to _committed_delivered, and reset per-message state so the
        # new message grows from its own baseline rather than colliding with
        # the previous message's delivered text.
        msg_id = str(message.get("id") or "").strip()
        prev_msg_id = getattr(self, "_active_message_id", "")
        if msg_id and prev_msg_id and msg_id != prev_msg_id:
            if self._message_parts:
                prev_rendered = self._render_visible_text()
                prev_delivered = self._delivered_content or ""
                if prev_rendered and prev_rendered.startswith(prev_delivered):
                    tail = prev_rendered[len(prev_delivered):]
                    if tail:
                        self._pending_flushed_delta = getattr(self, "_pending_flushed_delta", "") + tail
                    self._delivered_content = prev_rendered
            if self._delivered_content:
                self._committed_delivered = getattr(self, "_committed_delivered", "") + self._delivered_content
            self._delivered_content = ""
            self._rendered_content = ""
            self._content_references = []
            self._content_references_sorted = []
            self._mark_content_references_dirty()
            self._clear_message_parts()
            self._last_part_append = {}
        if msg_id:
            self._active_message_id = msg_id

        parts = content.get("parts")
        if isinstance(parts, list):
            self._set_message_parts(parts)
            self._active_part_index = max(self._message_parts.keys(), default=0)

        metadata = message.get("metadata") or {}
        refs = metadata.get("content_references")
        if isinstance(refs, list):
            self._content_references = [
                dict(item) for item in refs if isinstance(item, dict)
            ]
            self._mark_content_references_dirty()

    def _apply_operation(self, operation: Dict[str, Any]) -> None:
        path = str(operation.get("p") or "")
        action = str(operation.get("o") or "").strip().lower()
        value = operation.get("v")

        if self._apply_content_part_operation(path, action, value):
            return

        if self._apply_content_reference_operation(path, action, value):
            return

    def _apply_content_part_operation(self, path: str, action: str, value: Any) -> bool:
        if not path.startswith("/message/content/parts"):
            return False

        if path == "/message/content/parts":
            if action in {"add", "replace"} and isinstance(value, list):
                self._set_message_parts(value)
                self._active_part_index = max(self._message_parts.keys(), default=0)
            elif action == "append" and isinstance(value, list):
                start_index = max(self._message_parts.keys(), default=-1) + 1
                for offset, part in enumerate(value):
                    if isinstance(part, str):
                        self._set_message_part(start_index + offset, part)
                self._active_part_index = max(self._message_parts.keys(), default=0)
            elif action == "remove":
                self._clear_message_parts()
                self._active_part_index = None
            return True

        match = re.match(r"^/message/content/parts/(\d+)$", path)
        if not match:
            return True

        index = int(match.group(1))
        if action == "append" and isinstance(value, str):
            self._append_message_part(index, value)
            self._active_part_index = index
        elif action in {"add", "replace"}:
            if isinstance(value, str):
                self._set_message_part(index, value)
                self._active_part_index = index
            elif value is None:
                self._set_message_part(index, "")
                self._active_part_index = index
        elif action == "remove":
            self._remove_message_part(index)
            if self._active_part_index == index:
                self._active_part_index = max(self._message_parts.keys(), default=None)
        return True

    def _apply_content_reference_operation(self, path: str, action: str, value: Any) -> bool:
        if not path.startswith("/message/metadata/content_references"):
            return False

        match = re.match(r"^/message/metadata/content_references(?:/(\d+)(?:/(.+))?)?$", path)
        if not match:
            return True

        index_text, subpath = match.groups()
        if index_text is None:
            if action in {"add", "replace"} and isinstance(value, list):
                self._content_references = [
                    dict(item) for item in value if isinstance(item, dict)
                ]
                self._mark_content_references_dirty()
            elif action == "append":
                changed = False
                items = value if isinstance(value, list) else [value]
                for item in items:
                    if isinstance(item, dict):
                        self._content_references.append(dict(item))
                        changed = True
                if changed:
                    self._mark_content_references_dirty()
            elif action == "remove":
                self._clear_content_references()
            return True

        index = int(index_text)
        if self._ensure_reference_index(index):
            self._mark_content_references_dirty()

        if not subpath:
            if action == "remove":
                if 0 <= index < len(self._content_references):
                    self._content_references.pop(index)
                    self._mark_content_references_dirty()
            elif action in {"add", "replace"} and isinstance(value, dict):
                self._content_references[index] = dict(value)
                self._mark_content_references_dirty()
            elif action == "append" and isinstance(value, dict):
                self._content_references[index].update(value)
                self._mark_content_references_dirty()
            return True

        target = self._content_references[index]
        self._apply_nested_patch(target, subpath.split("/"), action, value)
        self._mark_content_references_dirty()
        return True

    def _ensure_reference_index(self, index: int) -> bool:
        changed = False
        while len(self._content_references) <= index:
            self._content_references.append({})
            changed = True
        return changed

    def _apply_nested_patch(
        self,
        container: Dict[str, Any],
        path_segments: List[str],
        action: str,
        value: Any,
    ) -> None:
        current = container
        for segment in path_segments[:-1]:
            next_value = current.get(segment)
            if not isinstance(next_value, dict):
                next_value = {}
                current[segment] = next_value
            current = next_value

        key = path_segments[-1]
        existing = current.get(key)
        if action == "append":
            if isinstance(existing, str) and isinstance(value, str):
                current[key] = existing + value
            elif isinstance(existing, list) and isinstance(value, list):
                current[key] = existing + value
            elif isinstance(existing, dict) and isinstance(value, dict):
                merged = dict(existing)
                merged.update(value)
                current[key] = merged
            elif existing is None:
                current[key] = value
            else:
                current[key] = value
        elif action in {"add", "replace"}:
            current[key] = value
        elif action == "remove":
            current.pop(key, None)

    def _render_visible_text(self) -> str:
        if not self._message_parts:
            return self._rendered_content

        text = self._render_message_parts()
        text = self._replace_content_references(text)
        text = self._strip_private_markup(text)
        return text

    def _set_message_parts(self, parts: List[Any]) -> None:
        self._message_parts = {
            index: str(part)
            for index, part in enumerate(parts)
            if isinstance(part, str)
        }
        # Wholesale parts replacement invalidates per-part append dedupe state.
        self._last_part_append = {}
        self._mark_message_parts_dirty()

    def _set_message_part(self, index: int, value: str) -> None:
        self._message_parts[index] = str(value)
        # The part was replaced wholesale, so the dedupe memory for it is stale.
        self._last_part_append.pop(index, None)
        self._mark_message_parts_dirty()

    def _append_message_part(self, index: int, value: str) -> None:
        if not value:
            return
        text = str(value)
        # Skip a verbatim repeat of the previous append to this part. Only the
        # immediately preceding segment is compared, so a word or punctuation
        # mark the model genuinely repeats is still delivered.
        if self._last_part_append.get(index) == text:
            return
        self._last_part_append[index] = text
        self._message_parts[index] = self._message_parts.get(index, "") + text
        self._mark_message_parts_dirty()

    def _remove_message_part(self, index: int) -> None:
        if index in self._message_parts:
            self._message_parts.pop(index, None)
            self._mark_message_parts_dirty()

    def _clear_message_parts(self) -> None:
        if self._message_parts or self._message_parts_joined:
            self._message_parts = {}
            self._message_parts_joined = ""
            self._message_parts_dirty = False

    def _reset_parts_for_replay(self) -> None:
        """全量快照重放前重建 parts/引用状态，防止 append 操作被二次应用。

        快照分叉时基类把整份快照重新喂进事件流；事件里的 append 型补丁若在
        已有状态上重放，part 文本会翻倍。清空后从头重建是幂等的；已交付基线
        （``_delivered_content`` / ``_accumulated_content``）不动，重建不会重发。
        """
        self._clear_message_parts()
        self._last_part_append = {}
        self._content_references = []
        self._content_references_sorted = []
        self._mark_content_references_dirty()

    def _mark_message_parts_dirty(self) -> None:
        self._message_parts_dirty = True

    def _render_message_parts(self) -> str:
        if self._message_parts_dirty:
            self._message_parts_joined = "".join(
                self._message_parts[index] for index in sorted(self._message_parts)
            )
            self._message_parts_dirty = False
        return self._message_parts_joined

    def _mark_content_references_dirty(self) -> None:
        self._content_references_dirty = True

    def _clear_content_references(self) -> None:
        if self._content_references or self._content_references_sorted:
            self._content_references = []
            self._content_references_sorted = []
            self._content_references_dirty = False

    def _sorted_content_references(self) -> List[Dict[str, Any]]:
        if self._content_references_dirty:
            self._content_references_sorted = sorted(
                (
                    ref for ref in self._content_references
                    if isinstance(ref, dict) and str(ref.get("matched_text") or "")
                ),
                key=lambda ref: len(str(ref.get("matched_text") or "")),
                reverse=True,
            )
            self._content_references_dirty = False
        return self._content_references_sorted

    def _replace_content_references(self, text: str) -> str:
        rendered = text

        for ref in self._sorted_content_references():
            matched_text = str(ref.get("matched_text") or "")
            if not matched_text or matched_text not in rendered:
                continue
            ref_type = str(ref.get("type") or "").strip().lower()
            has_private_markup = (
                self._ref_start in matched_text
                or self._ref_sep in matched_text
                or self._ref_end in matched_text
            )
            # ChatGPT (DIL) wraps fenced code blocks in content_references as
            # type="client_defined_widget" (category="code_block", alt=None,
            # safe_urls=[]). Replacing matched_text with "" wipes out the
            # entire code block from the streamed output.
            if ref_type == "client_defined_widget" and not has_private_markup:
                continue
            # sources_footnote entries can carry matched_text=" " and alt="";
            # running str.replace(" ", "") would strip every space in the reply.
            if not matched_text.strip() and not has_private_markup:
                continue
            replacement = self._build_reference_replacement(ref)
            if not replacement and ref_type != "hidden" and not has_private_markup:
                continue
            rendered = rendered.replace(matched_text, replacement)

        rendered = self._inline_ref_pattern.sub(
            lambda match: self._decode_inline_reference(match.group(1), match.group(2)),
            rendered,
        )
        return rendered

    def _build_reference_replacement(self, ref: Dict[str, Any]) -> str:
        ref_type = str(ref.get("type") or "").strip().lower()
        if ref_type == "hidden":
            return ""

        label = ""
        for key in ("alt", "prompt_text", "name"):
            value = str(ref.get(key) or "").strip()
            if value:
                label = value
                break

        if not label:
            matched_text = str(ref.get("matched_text") or "")
            if matched_text:
                label = self._decode_inline_reference_from_text(matched_text)

        safe_urls = ref.get("safe_urls")
        first_url = ""
        if isinstance(safe_urls, list):
            for item in safe_urls:
                candidate = str(item or "").strip()
                if candidate:
                    first_url = candidate
                    break

        if first_url and label:
            if first_url in label or "](" in label or label.startswith("http://") or label.startswith("https://"):
                return label
            return f"{label} ({first_url})"
        if label:
            return label
        if first_url:
            return first_url
        return ""

    def _decode_inline_reference_from_text(self, text: str) -> str:
        match = self._inline_ref_pattern.search(str(text or ""))
        if not match:
            return ""
        return self._decode_inline_reference(match.group(1), match.group(2))

    def _decode_inline_reference(self, ref_kind: str, payload: str) -> str:
        kind = str(ref_kind or "").strip().lower()
        payload_text = str(payload or "")

        if kind == "entity":
            try:
                decoded = json.loads(payload_text)
                if isinstance(decoded, list):
                    for index in (1, 0, 2):
                        if index < len(decoded):
                            value = str(decoded[index] or "").strip()
                            if value:
                                return value
            except Exception:
                return ""

        return ""

    def _strip_private_markup(self, text: str) -> str:
        cleaned = self._dangling_ref_pattern.sub("", text)
        cleaned = cleaned.replace(self._ref_start, "")
        cleaned = cleaned.replace(self._ref_sep, "")
        cleaned = cleaned.replace(self._ref_end, "")
        return cleaned

    def _update_media_generation_state(self, event_name: Optional[str], payload: Dict[str, Any]) -> None:
        pending = False
        media_type = str(self._media_generation_state.get("media_type") or "")
        hint_parts = [
            item for item in str(self._media_generation_state.get("hint_text") or "").split("\n\n")
            if item
        ]
        wait_timeout_seconds = self._media_generation_state.get("wait_timeout_seconds")

        payload_type = str(payload.get("type") or "").strip().lower()
        if payload_type == "server_ste_metadata":
            metadata = payload.get("metadata") or {}
            if str(metadata.get("turn_use_case") or "").strip().lower() == "image gen":
                pending = True
                media_type = media_type or "image"
                wait_timeout_seconds = max(float(wait_timeout_seconds or 0), 90.0)

        message = None
        if event_name == "delta":
            value = payload.get("v")
            if isinstance(value, dict) and isinstance(value.get("message"), dict):
                message = value.get("message") or {}
        elif isinstance(payload.get("message"), dict):
            message = payload.get("message") or {}

        if isinstance(message, dict):
            metadata = message.get("metadata") or {}
            content = message.get("content") or {}

            if str(metadata.get("image_gen_task_id") or "").strip():
                pending = True
                media_type = media_type or "image"
                wait_timeout_seconds = max(float(wait_timeout_seconds or 0), 90.0)

            if bool(metadata.get("image_gen_multi_stream")):
                pending = True
                media_type = media_type or "image"
                wait_timeout_seconds = max(float(wait_timeout_seconds or 0), 90.0)

            for field in ("ui_card_title", "ui_card_description"):
                value = str(metadata.get(field) or "").strip()
                if value and value not in hint_parts:
                    hint_parts.append(value)

            if isinstance(content, dict):
                parts = content.get("parts")
                if isinstance(parts, list):
                    for item in parts:
                        value = str(item or "").strip() if isinstance(item, str) else ""
                        if value and value not in hint_parts:
                            hint_parts.append(value)

        if pending and media_type:
            self._media_generation_state = {
                "pending": True,
                "media_type": media_type,
                "hint_text": "\n\n".join(hint_parts[:3]),
                "wait_timeout_seconds": wait_timeout_seconds,
            }

    def _compute_delta(self, previous: str, current: str) -> str:
        """Return only the text the consumer does not have yet.

        The SSE consumer is append-only: whatever is emitted is permanent. So
        the baseline must be *what has actually been delivered*, not the
        previous snapshot. This site rewrites streaming parts in place, which
        means ``current`` is frequently not an extension of ``previous`` -- it
        can have a different middle, or even be shorter.

        Comparing against ``previous`` and returning everything after the
        longest common prefix re-sends every character after the edit point, so
        whole commands appeared twice in the UI (``A B`` followed by ``A' B``
        again).

        Emit only when ``current`` extends what the consumer already holds. A
        rewrite that cannot be expressed as an append is not re-sent: the
        consumer cannot retract. The baseline is then resynchronised to the
        rewritten render so later growth keeps streaming (the rewritten middle
        is lost from the live stream but never duplicated); consumers with a
        wrap-up DOM reconciliation recover the rewritten span there.
        """
        if not current or current == self._delivered_content:
            return ""
        if not self._delivered_content:
            committed = getattr(self, "_committed_delivered", "")
            # Suppress a new message that merely replays a previously delivered
            # segment (length threshold avoids filtering short headings).
            if committed and len(current) >= 24 and current in committed:
                return ""
            self._delivered_content = current
            if committed and not committed.endswith("\n") and not current.startswith("\n"):
                return f"\n\n{current}"
            return current
        if current.startswith(self._delivered_content):
            delta = current[len(self._delivered_content):]
            self._delivered_content = current
            return delta
        # Continuation messages whose snapshot equals a pure suffix of already
        # delivered content must not collapse the baseline back onto that
        # suffix, or subsequent appends would replay already-delivered tails.
        delivered_len = len(self._delivered_content or "")
        if len(current) < delivered_len and current in self._delivered_content:
            return ""
        # 流内改写（如「再度思考」触发 parts 就地替换）无法表达为追加。这里不再
        # 永久静默：把基线重同步到当前渲染，只牺牲改写中段，其后的新成长照常
        # 直播。重同步（而不是按最长公共前缀切片补发）保证已交付文本不会重发。
        self._rewrite_gap = getattr(self, "_rewrite_gap", 0) + 1
        logger.warning(
            "[ChatGPTParser] 流内改写：基线重同步 (delivered=%d -> rendered=%d, gap#%d)",
            len(self._delivered_content or ""),
            len(current or ""),
            self._rewrite_gap,
        )
        self._delivered_content = current
        return ""

    def reset(self):
        """重置状态"""
        self._accumulated_content = ""
        self._last_raw_length = 0
        self._last_raw_response = ""
        self._rendered_content = ""
        self._delivered_content = ""
        self._committed_delivered = ""
        self._pending_flushed_delta = ""
        self._rewrite_gap = 0
        self._active_message_id = ""
        self._ignore_active_message = False
        self._message_parts = {}
        self._message_parts_joined = ""
        self._message_parts_dirty = False
        self._content_references = []
        self._content_references_sorted = []
        self._content_references_dirty = False
        self._active_part_index = None
        self._last_part_append = {}
        self._pending_sse_chunk = ""
        self._media_generation_state = {}

    def get_media_generation_state(
        self,
        raw_response: str = "",
        parse_result: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return dict(self._media_generation_state or {})

    @classmethod
    def get_id(cls) -> str:
        return "chatgpt"

    @classmethod
    def get_name(cls) -> str:
        return "ChatGPT API"

    @classmethod
    def get_description(cls) -> str:
        return "解析 ChatGPT 的 API 响应（SSE流式，v1 delta编码）"

    @classmethod
    def get_supported_patterns(cls) -> List[str]:
        return ["**/backend-api/f/conversation**"]


__all__ = ['ChatGPTParser']
