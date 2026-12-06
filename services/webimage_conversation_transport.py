"""WebImage 普通会话图片协议；不依赖语音消息、上传流程或 WebRTC。

协议参考 239573049/WebImage@c414463237e172796a62f82b521410b1023520df。
2.6 具名型号参考 a7c926ced41820af30a1d22ca5c79096f0a36d92。
原项目 MIT 许可及版权声明见 third_party/webimage/LICENSE。
保留本地 Sentinel 求解、出口时区和终态交付，不引入参考项目的生成 POST 重试。
"""
from __future__ import annotations

import json
import math
import re
import time
from io import BytesIO
from urllib.parse import urlsplit

from curl_cffi.requests.exceptions import RequestException, Timeout
from PIL import Image

from services.config import config
from utils.helper import MAX_JSON_IMAGE_BYTES, WEB_IMAGE_26_MODELS, WEB_IMAGE_MODELS, ensure_ok, new_uuid, split_image_model
from utils.log import logger


_CODEX_HEADERS = {"originator", "x-openai-codex-window-type", "x-openai-web-frontend",
                  "x-oai-mcp-form-version", "chatgpt-account-id", "oai-did"}
_CHOICE_BUFFER_BYTES = 256 * 1024
_CHOICE_BUFFER_EVENTS = 256


def _conduit_token(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 65536
            or not value.isascii() or any(ord(char) < 33 or ord(char) == 127 for char in value)):
        raise RuntimeError("image conversation prepare returned invalid conduit token")
    return value


class WebImageConversationTransport:
    def __init__(self, backend):
        if backend.image_transport != "conversation" or getattr(backend, "_voice_image_session", None) is not None:
            raise RuntimeError("WebImage transport requires an independent conversation backend")
        self.backend = backend
        self.session = backend.session
        # 后端实例由每个图片任务独占；只清理本实例的网页头，不能修改配置或语音实例。
        for name in list(self.session.headers):
            if name.lower() in _CODEX_HEADERS:
                self.session.headers.pop(name)
        self.session.headers.update({"OAI-Device-Id": backend.device_id, "OAI-Session-Id": backend.session_id,
                                     "OAI-Client-Version": backend.client_version,
                                     "OAI-Client-Build-Number": backend.client_build_number})
        self.parent_id = new_uuid()
        self.message_id = new_uuid()
        self.turn_id = new_uuid()
        self.conversation_id = ""

    def _continue_from(self, conversation_id, parent_message_id):
        if conversation_id == "" and parent_message_id == "":
            return
        from services.protocol.terminal_image_delivery import _valid_id
        if not _valid_id(conversation_id) or not _valid_id(parent_message_id):
            raise ValueError("invalid image continuation identity")
        self.conversation_id = conversation_id
        self.parent_id = parent_message_id

    def headers(self, path, requirements=None, conduit="", *, stream=False):
        headers = dict(self.session.headers)
        headers.update({"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "*/*",
                        "X-OpenAI-Target-Path": path, "X-OpenAI-Target-Route": path})
        if requirements:
            headers["OpenAI-Sentinel-Chat-Requirements-Token"] = requirements.token
            if requirements.proof_token:
                headers["OpenAI-Sentinel-Proof-Token"] = requirements.proof_token
        if conduit:
            headers["X-Conduit-Token"] = conduit
        if stream:
            headers["X-Oai-Turn-Trace-Id"] = self.turn_id
        return headers

    @staticmethod
    def model_settings(model):
        _, base = split_image_model(model)
        # 旧别名保持自动路由；2.6 是上游具名型号，不能降级为 auto 或文本模型。
        if base not in WEB_IMAGE_MODELS:
            raise ValueError("unsupported WebImage conversation model")
        effort = str(config.data.get("default_thinking_effort") or "").strip().lower()
        return base if base in WEB_IMAGE_26_MODELS else "auto", effort if effort in {"standard", "extended", "max"} else ""

    def upload(self, value, filename):
        if not isinstance(value, str) or len(value) > MAX_JSON_IMAGE_BYTES * 4 // 3 + 1024:
            raise ValueError("invalid reference image")
        data = self.backend._decode_image_base64(value)
        if not data or len(data) > MAX_JSON_IMAGE_BYTES:
            raise ValueError("invalid reference image size")
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            mime = Image.MIME.get(image.format)
            if mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"} or width < 1 or height < 1:
                raise ValueError("unsupported reference image")
            image.verify()
        path = "/backend-api/files"
        response = self.session.post(self.backend.base_url + path, headers=self.headers(path),
                                     json={"file_name": filename, "file_size": len(data), "use_case": "multimodal",
                                           "width": width, "height": height}, timeout=60)
        try:
            ensure_ok(response, path)
            meta = response.json()
        finally:
            response.close()
        file_id = meta.get("file_id") if isinstance(meta, dict) else None
        if not isinstance(file_id, str) or not re.fullmatch(r"file[-_][A-Za-z0-9_-]{1,200}", file_id):
            raise RuntimeError("invalid uploaded image id")
        upload_url = meta.get("upload_url")
        if not isinstance(upload_url, str) or len(upload_url) > 8192 or any(ord(c) < 33 for c in upload_url):
            raise RuntimeError("invalid image upload URL")
        parsed = urlsplit(upload_url)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
                or not (host == "files.oaiusercontent.com" or host.endswith(".oaiusercontent.com")
                        or host.endswith(".blob.core.windows.net"))):
            raise RuntimeError("invalid image upload URL")
        # 文件 PUT 使用签名 URL；不要让 Session 默认 Bearer 泄露给存储域名。
        private_headers = {name: self.session.headers.pop(name) for name in list(self.session.headers)
                           if name.lower() in {"authorization", "cookie", "chatgpt-account-id"}}
        try:
            transfer = self.backend._request_image_transfer(
                "PUT", upload_url, "image_upload", allow_redirects=False,
                headers={"Content-Type": mime, "x-ms-blob-type": "BlockBlob", "x-ms-version": "2020-04-08",
                         "Origin": self.backend.base_url, "Referer": self.backend.base_url + "/",
                         "User-Agent": self.backend.user_agent}, data=data)
            try:
                if not 200 <= transfer.status_code < 300:
                    raise RuntimeError("image upload did not complete")
            finally:
                transfer.close()
        finally:
            self.session.headers.update(private_headers)
        path = f"/backend-api/files/{file_id}/uploaded"
        response = self.session.post(self.backend.base_url + path, headers=self.headers(path), data="{}", timeout=60)
        try:
            ensure_ok(response, path)
        finally:
            response.close()
        return {"file_id": file_id, "file_name": filename, "file_size": len(data), "mime_type": mime,
                "width": width, "height": height}

    def prepare(self, prompt, requirements, model, *, conversation_id="", parent_message_id="", timeout=60):
        self._continue_from(conversation_id, parent_message_id)
        upstream_model, effort = self.model_settings(model)
        if upstream_model in WEB_IMAGE_26_MODELS and not self.conversation_id:
            self.parent_id = "client-created-root"
        path = "/backend-api/f/conversation/prepare"
        payload = {"action": "next", "fork_from_shared_post": False, "parent_message_id": self.parent_id,
                   "model": upstream_model, "client_prepare_state": "success", **self.backend._timezone_fields(),
                   "conversation_mode": {"kind": "primary_assistant"}, "system_hints": ["picture_v2"],
                   "partial_query": {"id": self.message_id, "author": {"role": "user"},
                                     "content": {"content_type": "text", "parts": [prompt]}},
                   "supports_buffering": True, "supported_encodings": ["v1"],
                   "client_contextual_info": {"app_name": "chatgpt.com"}}
        if effort:
            payload["thinking_effort"] = effort
        if self.conversation_id:
            payload["conversation_id"] = self.conversation_id
        response = self.session.post(self.backend.base_url + path, headers=self.headers(path, requirements),
                                     json=payload, timeout=timeout)
        try:
            ensure_ok(response, path)
            body = response.json()
            # 上游对具名 2.6 返回 ok/null，WebImage 在此分支省略 conduit 头继续请求。
            # 只接受明确的成功与 null；缺字段、错误状态、空白或非法令牌仍在生成前失败。
            if (upstream_model in WEB_IMAGE_26_MODELS and isinstance(body, dict)
                    and body.get("status") == "ok" and "conduit_token" in body and body["conduit_token"] is None):
                logger.info({"event": "image_prepare_without_conduit", "model": upstream_model,
                             "prepare_status": "ok", "conduit_token_present": False})
                return ""
            return _conduit_token(body.get("conduit_token") if isinstance(body, dict) else None)
        finally:
            response.close()

    def payload(self, prompt, model, references, *, conversation_id="", parent_message_id=""):
        self._continue_from(conversation_id, parent_message_id)
        upstream_model, effort = self.model_settings(model)
        named_model = upstream_model in WEB_IMAGE_26_MODELS
        if named_model and not self.conversation_id:
            self.parent_id = "client-created-root"
        parts = [{"content_type": "image_asset_pointer", "asset_pointer": f"file-service://{item['file_id']}",
                  "width": item["width"], "height": item["height"], "size_bytes": item["file_size"]}
                 for item in references] + [prompt]
        metadata = {"developer_mode_connector_ids": [], "selected_github_repos": [],
                    "selected_all_github_repos": False, "system_hints": ["picture_v2"],
                    "serialization_metadata": {"custom_symbol_offsets": []}}
        if named_model:
            metadata["serialization_metadata"]["render_format"] = "markdown"
        if references:
            metadata["attachments"] = [{"id": item["file_id"], "mimeType": item["mime_type"], "name": item["file_name"],
                                        "size": item["file_size"], "width": item["width"], "height": item["height"]}
                                       for item in references]
        payload = {"action": "next", "messages": [{"id": self.message_id, "author": {"role": "user"},
                    "create_time": time.time(), "content": {"content_type": "multimodal_text" if references else "text",
                                                            "parts": parts}, "metadata": metadata}],
                   "parent_message_id": self.parent_id, "model": upstream_model,
                   "client_prepare_state": "success" if named_model else "sent",
                   **self.backend._timezone_fields(), "conversation_mode": {"kind": "primary_assistant"},
                   "enable_message_followups": True, "system_hints": ["picture_v2"], "supports_buffering": True,
                   "supported_encodings": ["v1"], "client_contextual_info": {"is_dark_mode": False,
                       "time_since_loaded": 1200, "page_height": 1072, "page_width": 1724, "pixel_ratio": 1.2,
                       "screen_height": 1440, "screen_width": 2560, "app_name": "chatgpt.com"},
                   "paragen_cot_summary_display_override": "allow", "force_parallel_switch": "auto"}
        if effort:
            payload["thinking_effort"] = effort
        if self.conversation_id:
            payload["conversation_id"] = self.conversation_id
        return payload

    def generate(self, payload, requirements, conduit, timeout):
        from services.image_generation_stream import stream_image_generation

        path = "/backend-api/f/conversation"
        conversation_id = getattr(self, "conversation_id", "")
        # 在调用网络之前置位：发送异常不能证明远端未接单，账号层也不得换号重发。
        from services.image_submission import guard_image_submission
        if conversation_id:
            continuation_guard = getattr(self.backend, "_image_continuation_guard", None)
            if not callable(continuation_guard):
                raise RuntimeError("image continuation guard unavailable")
            # prepare期间账号可能进入冷却；复核同一已提交租约，不能再次submit或预占。
            continuation_guard(conversation_id)
        guard_image_submission(self.backend)
        self.backend._webimage_generation_sent = True
        self.backend._image_submitted_message_id = self.message_id
        self.backend.image_conversation_id = conversation_id
        yield from stream_image_generation(
            self.backend, payload, self.headers(path, requirements, conduit, stream=True), timeout,
        )


def _choice_work_started(message):
    from services.image_choice import contains_image_choice_asset
    from services.protocol.terminal_image_delivery import _failed
    author = message.get("author") or {}
    role = author.get("role")
    if role in {"user", "system", "developer"}:
        return False
    recipient = message.get("recipient", "all")
    return (contains_image_choice_asset(message) or _failed(message) or _failed(message.get("metadata") or {})
            or role == "tool" and author.get("name") != "web.run"
            or role == "assistant" and recipient not in {"all", "web.run"}
            or role == "assistant" and (message.get("content") or {}).get("content_type") == "code"
            and recipient != "web.run")


def _buffer_choice_turn(backend, payloads):
    """只在尚未开始生产的首轮暂存少量事件；正常生图立即恢复原始流。"""
    from services.protocol.final_image import FinalImageTracker
    from services.protocol.image_delivery import ImageDeliveryEvidence

    tracker, evidence = FinalImageTracker(), ImageDeliveryEvidence()
    buffered, total = [], 0
    active, done = True, False
    encoding_preamble = False
    try:
        for value in payloads:
            if not active:
                yield value
                continue
            buffered.append(value)
            total += len(value.encode("utf-8"))
            reason = ""
            if total > _CHOICE_BUFFER_BYTES or len(buffered) > _CHOICE_BUFFER_EVENTS:
                active = False
                reason = "buffer_limit"
            elif value == "[DONE]":
                done = True
            elif value in ("v1", '"v1"'):
                # supported_encodings=v1的声明帧不是消息，不能使已完成选择题失去续答资格。
                encoding_preamble = True
            else:
                try:
                    event = json.loads(value)
                    if not isinstance(event, dict):
                        raise ValueError("invalid event")
                    tracker.update(event)
                    evidence.observe(tracker.current, tracker.conversation_id)
                    if _choice_work_started(tracker.current) or event.get("type") == "image_review_started":
                        active = False
                        reason = "production_or_failure_seen"
                except (ValueError, TypeError):
                    active = False
                    reason = "unsupported_frame"
            if evidence.invalid:
                active = False
                reason = "invalid_evidence"
            if not active:
                logger.info({"event": "image_choice_buffer_bypassed", "reason": reason,
                             "event_count": len(buffered), "buffer_bytes": total,
                             "v1_preamble_seen": encoding_preamble})
                yield from buffered
                buffered.clear()
                # 后续不再保留任何首轮解析状态，常规大图流没有额外累积。
                tracker, evidence = None, None
    except Exception:
        yield from buffered
        raise
    finally:
        close = getattr(payloads, "close", None)
        if callable(close):
            close()
    if active and done:
        logger.info({"event": "image_choice_buffer_completed", "event_count": len(buffered),
                     "buffer_bytes": total, "v1_preamble_seen": encoding_preamble})
        return buffered, {"conversation_id": evidence.conversation_id,
                          "messages": list(evidence.messages.values())}
    yield from buffered
    return None


def _verified_choice_parent(backend, document):
    from services.image_choice import image_choice_parent, looks_like_image_choice
    from services.image_quota import ImageQuotaExceeded
    from services.protocol.image_delivery import semantic_message
    from services.protocol.terminal_image_delivery import _branch, _valid_id

    cid, submitted = document.get("conversation_id"), backend._image_submitted_message_id
    if not _valid_id(cid) or getattr(backend, "_image_readback_limit_error", None) is not None:
        return None
    messages = document.get("messages", [])
    parent = image_choice_parent(document, cid, submitted)
    if parent:
        return parent
    # 不伪造SSE里没有的user；仅针对明确终态选择题读取一次同CID核实。
    if (not messages or any(m.get("author", {}).get("role") == "user" for m in messages)
            or not looks_like_image_choice(messages[-1])):
        return None
    remaining = backend._image_delivery_deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        snapshot = backend._get_conversation(cid, timeout_secs=min(3.0, remaining))
        parent = image_choice_parent(snapshot, cid, submitted)
        branch = _branch(snapshot) if parent else None
        actual = {m["id"]: m for m in branch or []}
        if parent and all(m["id"] in actual and semantic_message(actual[m["id"]]) == semantic_message(m)
                          for m in messages):
            return parent
    except ImageQuotaExceeded as exc:
        # 将本次GET冷却传回既有读回流程，避免它在身份核实失败后立即再次查询。
        backend._image_readback_limit_error = exc
        return None
    except Exception:
        # 429、超时及未知快照都只能保持原轮次，不得追加有副作用的POST。
        return None
    return None


def stream_webimage_conversation(backend, prompt, model, images):
    from services.openai_backend_api import ImageGenerationTimeoutError

    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
        raise ValueError("invalid image prompt")
    if not isinstance(images, list) or len(images) > 10:
        raise ValueError("invalid reference images")
    timeout = config.image_edit_generation_timeout_secs if images else config.image_generation_timeout_secs
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid image generation timeout")
    transport = WebImageConversationTransport(backend)
    transport.model_settings(model)
    backend._webimage_generation_sent = False
    backend._report_progress("uploading")
    references = [transport.upload(image, f"image_{index}.png") for index, image in enumerate(images, 1)]
    # 上传资产永远是输入，即使后续assistant工具参数再次引用也不能作为输出。
    backend._image_input_asset_ids = [item["file_id"] for item in references]
    backend._report_progress("bootstrapping")
    # 此路径仅需要当前账号 Bearer，不能被旧浏览器实验开关强制要求 sessionToken。
    backend._native_image_sentinel = False
    backend._bootstrap()
    backend._report_progress("getting_token")
    requirements = backend._get_chat_requirements()
    backend._report_progress("preparing_conversation")
    conduit = transport.prepare(prompt, requirements, model)
    backend._report_progress("starting_generation")
    try:
        backend._report_progress("generating")
        backend._image_delivery_deadline = time.monotonic() + timeout
        initial = transport.generate(transport.payload(prompt, model, references), requirements, conduit, timeout)
        candidate = yield from _buffer_choice_turn(backend, initial)
        if candidate is None:
            return
        buffered, document = candidate
        parent = _verified_choice_parent(backend, document)
        continuation_guard = getattr(backend, "_image_continuation_guard", None)
        if (not parent or getattr(backend, "_webimage_auto_choice_attempted", False) is True
                or not callable(continuation_guard)):
            reason = "no_verified_choice" if not parent else "already_attempted" if getattr(backend, "_webimage_auto_choice_attempted", False) is True else "guard_unavailable"
            logger.info({"event": "image_choice_not_continued", "reason": reason})
            yield from buffered
            return
        from services.image_choice import IMAGE_AUTO_CHOICE_PROMPT
        # 首轮已经提交；从这里起任何失败都不能向外伪装成可换号的生成前失败。
        backend._webimage_auto_choice_attempted = True
        cid = document["conversation_id"]
        continuation_guard(cid)
        remaining = backend._image_delivery_deadline - time.monotonic()
        if remaining <= 0:
            raise ImageGenerationTimeoutError("图片自动选择已超过原请求期限，未追加生成请求。")
        continuation = WebImageConversationTransport(backend)
        # 续答是新的用户消息，必须重新取得本轮Sentinel凭证，不能复用已提交首轮的握手。
        continuation_requirements = backend._get_chat_requirements()
        remaining = backend._image_delivery_deadline - time.monotonic()
        if remaining <= 0:
            raise ImageGenerationTimeoutError("图片自动选择握手已超过原请求期限，未追加生成请求。")
        conduit = continuation.prepare(IMAGE_AUTO_CHOICE_PROMPT, continuation_requirements, model,
                                       conversation_id=cid, parent_message_id=parent, timeout=min(60.0, remaining))
        remaining = backend._image_delivery_deadline - time.monotonic()
        if remaining <= 0:
            raise ImageGenerationTimeoutError("图片自动选择已超过原请求期限，未追加生成请求。")
        for attr in ("_image_observed_evidence", "_image_completion_receipt", "_image_checkpoint_context"):
            if hasattr(backend, attr):
                delattr(backend, attr)
        backend._image_quota_prompt = IMAGE_AUTO_CHOICE_PROMPT
        logger.info({"event": "image_choice_auto_continuation", "conversation_id": cid})
        yield from continuation.generate(continuation.payload(IMAGE_AUTO_CHOICE_PROMPT, model, references),
                                         continuation_requirements, conduit, remaining)
    except RequestException as exc:
        if (getattr(backend, "_webimage_generation_sent", False) is True
                and getattr(exc, "before_generation_submit", False) is True):
            exc.before_generation_submit = False
        # SSE 队列里的墙钟超时是通用 RequestException(code=28)，不总是 Timeout 子类。
        if isinstance(exc, Timeout) or getattr(exc, "code", None) == 28:
            raise ImageGenerationTimeoutError(f"ChatGPT 普通会话生图超时（{timeout} 秒），未重复提交生成请求。") from exc
        raise
    except Exception as exc:
        if (getattr(backend, "_webimage_generation_sent", False) is True
                and getattr(exc, "before_generation_submit", False) is True):
            exc.before_generation_submit = False
        raise
