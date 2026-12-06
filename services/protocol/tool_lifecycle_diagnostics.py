"""有界的工具生命周期旁路诊断；输出永不参与最终图片判定。"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from itertools import islice


_SOURCES = {"raw_upstream", "transport_stream", "auxiliary_readback", "readback", "resume_snapshot"}
_STATUSES = {"in_progress", "finished_successfully", "finished_partial_completion", "failed", "error",
             "cancelled", "canceled", "pending", "completed"}
_TOOLS = {"image_gen", "image_gen.text2im", "dalle.text2im", "python", "python.exec",
          "container", "container.exec", "container.open_image", "open_image", "all"}
_ID_KEYS = ("parent_id", "parent_message_id", "call_id", "tool_call_id", "request_id",
            "turn_exchange_id", "working_turn_id", "replaces_message_id", "replaced_by_message_id")
_BOOL_KEYS = ("is_complete", "deleted", "is_deleted", "cancelled", "canceled")
_SIGNALS = {"message_stream_complete", "message_deleted", "message_removed", "message_replaced",
            "message_cancelled", "message_canceled", "done"}
_PATCH_FIELDS = {"/message": "message", "/message/id": "message_id", "/message/status": "status",
                 "/message/recipient": "recipient", "/message/end_turn": "end_turn",
                 **{f"/message/metadata/{key}": f"metadata_{key}" for key in (*_ID_KEYS, *_BOOL_KEYS)}}


def _identifier(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        return ""
    # 仅协议常见 UUID/十六进制 ID 原样输出。其余有界 ID 哈希关联，避免秘密被塞入 ID 字段。
    if re.fullmatch(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})", value):
        return value
    return "sha256:" + hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:24]


def _enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else "other"


def _tool(value):
    return value if isinstance(value, str) and value in _TOOLS else _identifier(value)


class ToolLifecycleDiagnostics:
    MAX_RECORDS = 128
    MAX_BYTES = 49152
    MAX_SNAPSHOT_NODES = 128
    MAX_MANIFEST_IDS = 64

    def __init__(self, emit, *, generation_id=""):
        self._emit = emit
        self.generation_id = _identifier(generation_id)
        self.diagnostic_id = uuid.uuid4().hex
        self.conversation_id = ""
        self._seen = set()
        self._last = {}
        self._pending = []
        self._bytes = 0
        self._sequence = 0
        self._started = time.monotonic()
        self._limited = False
        self._disabled = False
        self._current = {}
        self._patch_context = {}
        self._snapshot_scans = 0

    def _bind(self, value):
        cid = _identifier(value)
        if cid and not self.conversation_id:
            self.conversation_id = cid
        return cid or self.conversation_id

    def _record(self, record):
        if self._disabled or self._limited:
            return
        encoded = json.dumps(record, sort_keys=True, separators=(",", ":"))
        key = tuple(record.get(k, "") for k in ("kind", "source", "message_id", "signal", "field", "before_message_id"))
        # 只去重连续相同状态；A→B→A 必须保留，否则会漏掉上游回退/节点重新出现。
        if self._last.get(key) == encoded:
            return
        if self._sequence >= self.MAX_RECORDS or self._bytes + len(encoded) > self.MAX_BYTES:
            self._limit()
            return
        self._seen.add(encoded)
        self._last[key] = encoded
        self._bytes += len(encoded)
        self._sequence += 1
        self._pending.append({"sequence": self._sequence, "elapsed_ms": max(0, int((time.monotonic() - self._started) * 1000)), **record})

    def _limit(self):
        if not self._limited:
            self._limited = True
            self._sequence += 1
            self._pending.append({"sequence": self._sequence, "kind": "limit", "reason": "diagnostic_budget"})

    def _message(self, message, *, source, node=None, conversation_id=""):
        if not isinstance(message, dict):
            return
        author = message.get("author")
        if not isinstance(author, dict) or author.get("role") not in ("assistant", "tool"):
            return
        mid = _identifier(message.get("id"))
        if not mid:
            return
        metadata = message.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        record = {"kind": "message", "source": source, "message_id": mid, "role": author["role"],
                  "status": _enum(message.get("status"), _STATUSES), "conversation_id": conversation_id}
        tool = _tool(message.get("recipient") if author["role"] == "assistant" else author.get("name"))
        if tool:
            record["tool"] = tool
        if "channel" in message:
            record["channel"] = _enum(message["channel"], {"analysis", "final", "commentary", "summary", "justify", "confidence"})
        if type(message.get("end_turn")) is bool:
            record["end_turn"] = message["end_turn"]
        for key in _BOOL_KEYS:
            if type(metadata.get(key)) is bool:
                record[key] = metadata[key]
        for key in _ID_KEYS:
            for prefix, source_data in (("message_", message), ("metadata_", metadata)):
                value = _identifier(source_data.get(key))
                if value:
                    record[prefix + key] = value
        finish = metadata.get("finish_details")
        if isinstance(finish, dict) and "type" in finish:
            record["finish_type"] = _enum(finish["type"], {"stop", "max_tokens", "interrupted", "tool_calls"})
        if isinstance(node, dict):
            parent = _identifier(node.get("parent"))
            if parent:
                record["node_parent_id"] = parent
            children = node.get("children")
            if isinstance(children, list):
                record["node_children_ids"] = [mid for item in children[:16] if (mid := _identifier(item))]
                record["node_children_truncated"] = len(children) > 16
        self._record(record)

    def _patch(self, raw, source, before_id, *, depth=0):
        if not isinstance(raw, dict) or depth > 2 or self._limited:
            return before_id
        previous_path, previous_op = self._patch_context.get((source, depth), ("", ""))
        path, operation = raw.get("p", previous_path), raw.get("o", previous_op)
        value = raw.get("v")
        if (not operation and "p" not in raw and isinstance(value, list) and value
                and all(isinstance(item, dict) and isinstance(item.get("p"), str)
                        and item.get("o") in ("append", "add", "replace", "remove") for item in value[:32])):
            operation = "patch"
        if not isinstance(path, str) or len(path) > 160:
            return before_id
        if not isinstance(operation, str) or operation not in {"patch", "replace", "remove", "add", "append"}:
            return before_id
        self._patch_context[source, depth] = (path, operation)
        if operation == "patch" and isinstance(value, list):
            for item in value[:32]:
                before_id = self._patch(item, source, before_id, depth=depth + 1)
            if len(value) > 32:
                self._limit()
            return before_id
        field = _PATCH_FIELDS.get(path)
        if not field:
            return before_id
        record = {"kind": "patch", "source": source, "operation": operation, "field": field}
        if before_id:
            record["before_message_id"] = before_id
        if field == "message" and isinstance(value, dict):
            mid = _identifier(value.get("id"))
            if mid:
                record["value_message_id"] = mid
        elif field in {"status", "recipient"}:
            record["value"] = _enum(value, _STATUSES) if field == "status" else _tool(value)
        elif field == "message_id" or field.startswith("metadata_") and field[9:] in _ID_KEYS:
            record["value"] = _identifier(value)
        elif type(value) is bool:
            record["value"] = value
        # replace 只证明协议字段被替换；绝不能由此推断旧工具调用已取消或已被替代。
        self._record(record)
        if field in {"message", "message_id"}:
            if operation == "remove":
                return ""
            if operation in {"replace", "add"}:
                return record.get("value_message_id") or record.get("value") or before_id
        return before_id

    def observe_stream(self, raw, current_message=None, *, source="transport_stream", conversation_id=""):
        if self._disabled or self._limited or not isinstance(raw, dict) or source not in _SOURCES:
            return
        nested = raw.get("v")
        nested = nested if isinstance(nested, dict) else {}
        cid = self._bind(raw.get("conversation_id") or nested.get("conversation_id") or conversation_id)
        message = raw.get("message") or nested.get("message")
        if isinstance(message, dict):
            for depth in range(3):
                self._patch_context.pop((source, depth), None)
        else:
            self._patch(raw, source, self._current.get(source, ""))
        kind = raw.get("type")
        if isinstance(kind, str) and kind in _SIGNALS:
            signal = {"kind": "signal", "source": source, "signal": kind, "conversation_id": cid}
            for key in ("message_id", "replaced_by_message_id"):
                value = _identifier(raw.get(key))
                if value:
                    signal[key] = value
            self._record(signal)
        effective = current_message if isinstance(current_message, dict) else message
        self._message(effective, source=source, conversation_id=cid)
        if isinstance(effective, dict) and (mid := _identifier(effective.get("id"))):
            self._current[source] = mid

    def observe_snapshot(self, document, *, source="readback"):
        if self._disabled or self._limited or not isinstance(document, dict) or source not in _SOURCES:
            return
        cid = self._bind(document.get("conversation_id") or document.get("id"))
        messages, mapping = document.get("messages"), document.get("mapping")
        if isinstance(messages, list):
            count, shape = len(messages), "messages"
            entries = ((None, row) for row in islice(messages, self.MAX_SNAPSHOT_NODES))
        elif isinstance(mapping, dict):
            count, shape = len(mapping), "mapping"
            entries = ((node, node.get("message") if isinstance(node, dict) else None)
                       for node in islice(mapping.values(), self.MAX_SNAPSHOT_NODES))
        else:
            return
        self._snapshot_scans += min(count, self.MAX_SNAPSHOT_NODES)
        if self._snapshot_scans > 8192:
            self._limit()
            return
        rows = list(entries)
        mids = [_identifier(row.get("id")) for _, row in rows if isinstance(row, dict)]
        mids = [mid for mid in mids if mid]
        record = {"kind": "snapshot", "source": source, "document_conversation_id": cid,
                  "shape": shape, "node_count": min(count, 10001), "scanned_nodes": len(rows),
                  "complete_scan": count <= self.MAX_SNAPSHOT_NODES,
                  "message_ids": mids[:self.MAX_MANIFEST_IDS], "ids_truncated": len(mids) > self.MAX_MANIFEST_IDS}
        current = _identifier(document.get("current_node"))
        if current:
            record["current_node"] = current
        status = document.get("async_status")
        if type(status) is int and 0 <= status <= 16:
            record["async_status"] = status
        self._record(record)
        for node, row in rows:
            if self._limited:
                break
            self._message(row, source=source, node=node, conversation_id=cid)

    def flush(self, phase):
        if self._disabled or not self._pending:
            return
        phase = _enum(phase, {"stream_end", "readback", "resume_snapshot", "terminal", "stream_batch"})
        pending, self._pending = self._pending, []
        try:
            for start in range(0, len(pending), 16):
                self._emit({"event": "image_tool_lifecycle", "version": 1, "phase": phase,
                            "diagnostic_id": self.diagnostic_id, "generation_id": self.generation_id,
                            "conversation_id": self.conversation_id, "records": pending[start:start + 16]})
        except Exception:
            # 日志 IO 故障只关闭本请求诊断，不能改变生成、结算或交付结果。
            self._disabled = True
            self._seen.clear()
            self._last.clear()
