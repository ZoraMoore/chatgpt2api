"""隔离实验：用 WebRTC 保持静音语音会话，通过数据通道提交文字。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import ipaddress
import json
import re
import time
import traceback
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from aiortc import AudioStreamTrack, RTCBundlePolicy, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.sdp import SessionDescription
from curl_cffi import CurlMime, requests
from PIL import Image

from delta_decoder import DeltaDecoder

BASE = "https://chatgpt.com"
ACCOUNT_PATH = Path("/run/secrets/account.json")
RESULTS = Path("/results")
FILE_ID = re.compile(r"file[-_][A-Za-z0-9_-]{1,160}")


def sdp_summary(sdp: str) -> dict:
    """仅保留协商结构，排除 ICE 密码、证书指纹和地址。"""
    lines = sdp.splitlines()
    candidates = []
    for line in lines:
        fields = line.split()
        if not line.startswith("a=candidate:") or len(fields) < 8:
            continue
        try:
            global_address = ipaddress.ip_address(fields[4]).is_global
        except ValueError:
            global_address = None
        candidates.append({"transport": fields[2].lower(), "public_address": global_address,
                           "port": fields[5], "type": fields[7]})
    return {"media": [line.split()[:4] for line in lines if line.startswith("m=")],
            "directions": [line[2:] for line in lines if line in {"a=sendrecv", "a=sendonly", "a=recvonly", "a=inactive"}],
            "candidate_count": sum(line.startswith("a=candidate:") for line in lines),
            "candidates": candidates,
            "ice_lite": "a=ice-lite" in lines,
            "setup": [line[8:] for line in lines if line.startswith("a=setup:")],
            "bundle": [line[2:] for line in lines if line.startswith("a=group:BUNDLE")],
            "sctp": [line for line in lines if line.startswith(("a=sctp-port:", "a=max-message-size:"))]}


def normalize_bundle_candidates(answer: str) -> tuple[str, list[dict], int]:
    """兼容只在 BUNDLE 主媒体段声明候选的 SDP，保留原始属性与凭据。"""
    description = SessionDescription.parse(answer)
    summary = [{"mid": media.rtp.muxId, "kind": media.kind, "candidates": len(media.ice_candidates),
                "end_of_candidates": media.ice_candidates_complete} for media in description.media]
    bundle = next((group for group in description.group if group.semantic == "BUNDLE" and group.items), None)
    if not bundle:
        return answer, summary, 0
    primary = next((media for media in description.media if media.rtp.muxId == bundle.items[0]), None)
    if not primary or not primary.ice_candidates or not primary.ice.usernameFragment or not primary.ice.password:
        return answer, summary, 0
    missing = {media.rtp.muxId for media in description.media
               if media.rtp.muxId in bundle.items and not media.ice_candidates
               and media.ice.usernameFragment == primary.ice.usernameFragment
               and media.ice.password == primary.ice.password}
    if not missing:
        return answer, summary, 0
    sections: list[list[str]] = [[]]
    for line in answer.splitlines():
        if line.startswith("m="):
            sections.append([])
        sections[-1].append(line)
    source = next((section for section in sections if "a=mid:" + primary.rtp.muxId in section), [])
    candidates = [line for line in source if line.startswith("a=candidate:")]
    if not candidates:
        return answer, summary, 0
    for section in sections:
        if any("a=mid:" + mid in section for mid in missing):
            section.extend(candidates)
    return "\r\n".join(line for section in sections for line in section) + "\r\n", summary, len(missing)


class VoiceFailure(RuntimeError):
    """只返回固定错误码，不把上游凭据、SDP 或原始错误写进日志。"""


def unpack_event(raw: object) -> dict:
    if not isinstance(raw, str) or len(raw) > 1024 * 1024:
        return {}
    try:
        outer = json.loads(raw)
        value = json.loads(outer["data"]) if isinstance(outer, dict) and outer.get("type") == "data_message" else outer
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError, KeyError):
        return {}


def pack_event(kind: str, payload: dict) -> str:
    return json.dumps({"type": "data_message", "data": json.dumps({"type": kind, "payload": payload}, separators=(",", ":"))}, separators=(",", ":"))


def user_message(text: str) -> dict:
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 4000 or "\x00" in text:
        raise ValueError("invalid_prompt")
    return {"id": str(uuid.uuid4()), "author": {"role": "user"}, "content": {"content_type": "text", "parts": [text]}, "metadata": {}}


def visible_text(content: dict) -> str:
    """语音文本可能是 multimodal_text 中的文本片段，只读取面向用户的文本。"""
    if not isinstance(content, dict) or content.get("content_type") not in {"text", "multimodal_text"}:
        return ""
    parts = content.get("parts") or []
    values = []
    for part in parts:
        if isinstance(part, str):
            values.append(part)
        elif isinstance(part, dict) and part.get("content_type") in {"text", "audio_transcription"} and isinstance(part.get("text"), str):
            values.append(part["text"])
    if not values and isinstance(content.get("text"), str):
        values.append(content["text"])
    return "".join(values)


def session_payload(route: str, model: str, session_id: str) -> dict:
    if route not in {"vp", "wm"} or model not in {"gpt-6-thinking", "gpt-6", "auto", "gpt-4o"}:
        raise ValueError("invalid_voice_mode")
    # 按网页 Fei 构造器区分普通 advanced 与 wingman，不能把 bidi 元数据当作模型名。
    offset = -int(datetime.now(ZoneInfo("America/Los_Angeles")).utcoffset().total_seconds() / 60)
    value = {"voice": "maple", "voice_session_id": session_id, "voice_status_request_id": session_id,
             "timezone": "America/Los_Angeles", "timezone_offset_min": offset, "user_locale": "zh-CN",
             "voice_mode": "advanced" if route == "vp" else "wingman", "model_slug": model if route == "vp" else "",
             "requested_default_model": model if route == "vp" else "", "client_tools": [],
             "history_and_training_disabled": False, "conversation_mode": {"kind": "primary_assistant"},
             "chat_mode": "chat", "backend_model": model, "backend_thinking_effort": "standard",
             "enable_message_streaming": True, "model_speaks_first": False, "deprecate_celsius": False}
    if route == "vp":
        value["thinking_effort"] = "standard"
    else:
        value["backend_reasoning_effort"] = "instant"
        value["model_slug_advanced"] = ""
    return value


class VoiceClient:
    def __init__(self, report: dict, *, route: str, model: str):
        account = json.loads(ACCOUNT_PATH.read_text())
        token = account.get("access_token")
        cookie = account.get("web_session_token")
        if not isinstance(token, str) or not 32 <= len(token) <= 32768 or not isinstance(cookie, str) or not 32 <= len(cookie) <= 16384:
            raise VoiceFailure("invalid_test_account")
        try:
            claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
            account_id = claims["https://api.openai.com/auth"]["chatgpt_account_id"]
            uuid.UUID(account_id)
        except (ValueError, KeyError, IndexError, TypeError):
            raise VoiceFailure("invalid_account_context") from None
        self.report, self.route, self.model = report, route, model
        self.sid = str(uuid.uuid4())
        device = str(uuid.uuid5(uuid.NAMESPACE_URL, "api-voice-lab/" + account_id))
        self.http = requests.Session(impersonate="chrome146")
        self.http.headers.update({"Authorization": "Bearer " + token, "ChatGPT-Account-Id": account_id,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
            "Origin": BASE, "Referer": BASE + "/", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,en-US;q=0.7",
            "Sec-Ch-Ua": '"Chromium";v="146", "Google Chrome";v="146", "Not_A Brand";v="99"',
            "Sec-Ch-Ua-Mobile": "?0", "Sec-Ch-Ua-Platform": '"Windows"', "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty", "Oai-Did": device, "OAI-Device-Id": device,
            "OAI-Language": "zh-CN", "x-openai-web-frontend": "codex_webview",
            "OAI-Client-Version": "prod-a194cd50d4416d3c0b47c740f206b12ce60f5887"})
        self.http.cookies.set("oai-did", device, domain=".chatgpt.com", path="/")
        parts = [cookie[i:i + 3933] for i in range(0, len(cookie), 3933)]
        for i, part in enumerate(parts):
            self.http.cookies.set("__Secure-next-auth.session-token" + ("" if len(parts) == 1 else f".{i}"), part, domain="chatgpt.com", path="/")
        self.pc = RTCPeerConnection(RTCConfiguration(bundlePolicy=RTCBundlePolicy.MAX_BUNDLE))
        # AudioStreamTrack 的默认实现生成零 PCM，保留音频 m-line，但不读取任何设备。
        self.audio = AudioStreamTrack()
        self.pc.addTransceiver(self.audio, direction="sendrecv")
        self.pc.addTransceiver("video", direction="sendonly")
        # aiortc 先建 SCTP 再加音轨会在处理 BUNDLE answer 时误停共享 transport；
        # 先建立主音频 transport，保持与 SDP 的 BUNDLE 主 mid 顺序一致。
        self.channel = self.pc.createDataChannel("", negotiated=True, id=0)
        self.ready, self.changed = asyncio.Event(), asyncio.Event()
        self.events = Counter()
        self.messages: dict[str, dict] = {}
        self.decoder = DeltaDecoder()
        self.conversation_id = ""
        self.tasks: set[asyncio.Task] = set()
        self.sent = False
        self.fatal = ""
        self._attach_events()

    def _attach_events(self):
        @self.pc.on("iceconnectionstatechange")
        async def ice_changed():
            self.report["ice_state"] = self.pc.iceConnectionState

        @self.pc.on("connectionstatechange")
        async def connected():
            self.report["peer_state"] = self.pc.connectionState
            if self.pc.connectionState in {"failed", "closed"}:
                self.fatal = "voice_connection_closed"
                self.changed.set()

        @self.pc.on("track")
        def track_received(track):
            async def discard():
                try:
                    while True:
                        await track.recv()
                except Exception:
                    return
            task = asyncio.create_task(discard())
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

        @self.channel.on("open")
        def opened():
            self.report["data_channel_open"] = True
            self.channel.send(pack_event("track_state", {"type": "track_state", "track_id": "microphone",
                "media_type": "audio", "media_source": "microphone", "state": "muted"}))
            self.report["muted_state_sent"] = True

        @self.channel.on("message")
        def received(raw):
            event = unpack_event(raw)
            kind = event.get("type")
            if not isinstance(kind, str) or not re.fullmatch(r"[a-z_]{1,80}", kind):
                return
            self.events[kind] += 1
            self.report["event_counts"] = dict(self.events)
            payload = event.get("payload") or {}
            if not isinstance(payload, dict):
                payload = {}
            cid = payload.get("conversation_id")
            if isinstance(cid, str) and re.fullmatch(r"[a-f0-9-]{36}", cid):
                self.conversation_id = cid
                self.report["conversation_observed"] = True
            if kind == "state_update":
                state = payload.get("new_state")
                if state in {"listening", "thinking", "speaking", "idle"}:
                    self.report["voice_state"] = state
                    if state == "listening":
                        self.ready.set()
            if kind == "startup_telemetry":
                for key in ("model_slug", "virtual_model", "voice_backend"):
                    value = payload.get(key)
                    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,100}", value):
                        self.report[key] = value
            if kind == "spawn_update":
                self.report["spawn_updates"] = self.report.get("spawn_updates", [])[-15:] + [
                    {key: payload[key] for key in ("kind", "state") if isinstance(payload.get(key), str)
                     and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", payload[key])}]
            message = payload.get("message")
            if kind == "chat_message_delta":
                try:
                    assembled = self.decoder.apply(payload.get("delta"))
                    if isinstance(assembled, dict):
                        message = assembled.get("message")
                except (ValueError, TypeError, KeyError, IndexError):
                    self.fatal = "voice_delta_decode_failed"
            if kind == "full_chat_message" and isinstance(message, dict):
                self.messages[str(message.get("id") or len(self.messages))] = message
            elif kind == "chat_message_delta" and isinstance(message, dict):
                self.messages[str(message.get("id") or len(self.messages))] = message
            if kind in {"goodbye", "error"}:
                self.fatal = "upstream_voice_" + kind
            self.changed.set()

    def _connect_http(self, sdp: str):
        mime = CurlMime()
        try:
            mime.addpart(name="sdp", data=sdp)
            mime.addpart(name="session", data=json.dumps(session_payload(self.route, self.model, self.sid)))
            response = self.http.post(BASE + f"/realtime/{self.route}?dcid=0", multipart=mime, timeout=35)
            self.report["handshake_http_status"] = response.status_code
            if response.status_code not in {200, 201}:
                try:
                    error = response.json()
                    code = (error.get("error") or {}).get("code") if isinstance(error, dict) else None
                    if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,80}", code):
                        self.report["upstream_error_code"] = code
                except (ValueError, AttributeError):
                    pass
                raise VoiceFailure("voice_handshake_rejected")
            answer = response.text
            if len(answer) > 262144 or not answer.startswith("v=0"):
                raise VoiceFailure("invalid_sdp_answer")
            self.report["answer_structure"] = sdp_summary(answer)
            return answer
        finally:
            mime.close()

    async def connect(self):
        self.report["stage"] = "connecting"
        offer = await self.pc.createOffer()
        await self.pc.setLocalDescription(offer)
        self.report["offer_structure"] = sdp_summary(self.pc.localDescription.sdp)
        answer = await asyncio.to_thread(self._connect_http, self.pc.localDescription.sdp)
        answer, media_summary, restored = normalize_bundle_candidates(answer)
        self.report["parsed_answer_media"] = media_summary
        if restored:
            self.report["bundled_candidate_sections_restored"] = restored
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
        self.report["sdp_answer_accepted"] = True
        await asyncio.wait_for(self.ready.wait(), timeout=45)
        if self.pc.connectionState != "connected" or self.channel.readyState != "open":
            raise VoiceFailure("voice_not_ready")
        self.report["stage"] = "ready"

    def send(self, prompt: str):
        if self.sent or self.fatal or not self.ready.is_set() or self.channel.readyState != "open" or self.pc.connectionState != "connected":
            raise VoiceFailure("unsafe_relay_state")
        message = user_message(prompt)
        # send 抛错时交付状态可能未知，不能再次发送同一生成请求。
        self.sent = True
        self.channel.send(pack_event("relay_message", {"type": "relay_message", "message": message}))
        self.report["text_submissions"] = 1
        self.report["stage"] = "waiting_result"

    def _poll_messages(self):
        if not self.conversation_id:
            return []
        response = self.http.get(BASE + "/backend-api/conversations/" + self.conversation_id, timeout=15)
        if response.status_code != 200:
            return []
        data = response.json()
        messages = data.get("messages")
        if isinstance(messages, list):
            return [m for m in messages if isinstance(m, dict)]
        return [n["message"] for n in (data.get("mapping") or {}).values() if isinstance(n, dict) and isinstance(n.get("message"), dict)]

    def _download_file(self, file_id: str, task_id: str):
        if not FILE_ID.fullmatch(file_id):
            raise VoiceFailure("invalid_image_id")
        query = urlencode({"conversation_id": self.conversation_id})
        response = self.http.get(BASE + "/backend-api/files/download/" + file_id + "?" + query, timeout=15)
        if response.status_code != 200:
            return None
        url = response.json().get("download_url")
        parsed = urlsplit(url or "")
        if parsed.scheme != "https" or parsed.hostname != "chatgpt.com" or parsed.username or parsed.password or parsed.port not in {None, 443}:
            raise VoiceFailure("unexpected_image_host")
        response = self.http.get(url, timeout=30, stream=True, allow_redirects=False)
        try:
            if response.status_code != 200:
                return None
            raw = bytearray()
            for chunk in response.iter_content():
                raw.extend(chunk)
                if len(raw) > 32 * 1024 * 1024:
                    raise VoiceFailure("image_too_large")
        finally:
            response.close()
        image = Image.open(io.BytesIO(raw))
        image.verify()
        image = Image.open(io.BytesIO(raw))
        image.load()
        if image.format != "PNG":
            raise VoiceFailure("unexpected_image_format")
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / (task_id + ".png")).write_bytes(raw)
        return {"format": "PNG", "width": image.width, "height": image.height, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}

    async def wait_result(self, task_id: str, image_requested: bool):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if self.fatal:
                raise VoiceFailure(self.fatal)
            for message in await asyncio.to_thread(self._poll_messages):
                self.messages[str(message.get("id") or len(self.messages))] = message
            candidates = []
            final_seen = False
            for message in self.messages.values():
                role = (message.get("author") or {}).get("role")
                if role == "system" or role == "user":
                    continue
                finished = message.get("status") == "finished_successfully"
                content_value = message.get("content") or {}
                # 语音会话持续开放，已完成的文字消息允许 end_turn=null；不能套用 SSE 的终止条件。
                visible_final = (role == "assistant" and finished and message.get("channel") != "analysis"
                                 and content_value.get("content_type") in {"text", "multimodal_text"})
                if visible_final:
                    final_seen = True
                    if not image_requested:
                        text = visible_text(content_value)
                        if isinstance(text, str) and text.strip():
                            self.report["text_response_received"] = True
                            self.report["text_response_characters"] = len(text)
                            self.report["text_response_contains_ok"] = "OK" in text
                            self.report["text_response"] = text[:200]
                            return
                if finished:
                    content = json.dumps(message.get("content") or {})
                    candidates.extend(re.findall(r"(?:sediment|file-service)://(file[-_][A-Za-z0-9_-]+)", content))
            self.report["message_summary"] = [{"role": (m.get("author") or {}).get("role"),
                "content_type": (m.get("content") or {}).get("content_type"), "status": m.get("status"),
                "end_turn": m.get("end_turn")} for m in list(self.messages.values())[-12:]]
            # 语音工具的结束信号仍需实测；初版仅在明确结束时读取文件，避免交付预览图。
            if image_requested and candidates and final_seen:
                for candidate in dict.fromkeys(candidates):
                    result = await asyncio.to_thread(self._download_file, candidate, task_id)
                    if result:
                        self.report["image"] = result
                        return
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=3)
            except TimeoutError:
                pass
        raise VoiceFailure("voice_result_timeout")

    async def close(self):
        if self.channel.readyState != "closed":
            self.channel.close()
        self.audio.stop()
        await self.pc.close()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.http.close()
        self.report["connection_closed"] = True


async def run_test(report: dict, *, prompt: str, route: str, model: str, image_requested: bool, connect_only: bool = False):
    started = time.monotonic()
    client = None
    RESULTS.mkdir(exist_ok=True)
    result_path = RESULTS / (report["id"] + ".json")

    async def publish_progress():
        while True:
            temporary = result_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(dict(report), ensure_ascii=False, indent=2))
            temporary.replace(result_path)
            await asyncio.sleep(2)

    publisher = asyncio.create_task(publish_progress())
    try:
        client = VoiceClient(report, route=route, model=model)
        async with asyncio.timeout(240):
            await client.connect()
            if not connect_only:
                client.send(prompt)
                await client.wait_result(report["id"], image_requested)
            report["successful"] = True
    except Exception as exc:
        report["error_code"] = str(exc) if isinstance(exc, VoiceFailure) else type(exc).__name__
        report["successful"] = False
        report["error_locations"] = [{"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                                     for frame in traceback.extract_tb(exc.__traceback__)[-3:]]
        if client:
            report["failure_states"] = {"peer": client.pc.connectionState, "ice": client.pc.iceConnectionState,
                                        "signaling": client.pc.signalingState, "channel": client.channel.readyState}
            ice = client.pc.sctp.transport.transport if client.pc.sctp else None
            if ice:
                report["ice_remote_candidates"] = [{"protocol": c.protocol, "type": c.type, "port": c.port,
                                                       "public_address": ipaddress.ip_address(c.ip).is_global}
                                                      for c in ice.getRemoteCandidates()]
                # 仅实验诊断：观察实际候选对状态，不记录地址或 ICE 凭据。
                report["ice_pair_states"] = [pair.state.name for pair in ice._connection._check_list]
    finally:
        if client:
            await client.close()
        publisher.cancel()
        await asyncio.gather(publisher, return_exceptions=True)
        report["stage"] = "complete" if report.get("successful") else "failed"
        report["seconds"] = round(time.monotonic() - started, 3)
        result_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
