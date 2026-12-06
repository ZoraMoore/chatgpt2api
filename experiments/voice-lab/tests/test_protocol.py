"""仅验证关键线协议和提交边界；不读取测试账号、不建立网络连接。"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from voice_client import VoiceClient, VoiceFailure, pack_event, session_payload, unpack_event


class ProtocolTests(unittest.TestCase):
    def test_outbound_frame_matches_browser_double_json_contract(self):
        # 服务端要求 data 是 JSON 字符串，直接嵌套对象会导致 relay 无法解析。
        message = {"id": "message-1", "author": {"role": "user"},
                   "content": {"content_type": "text", "parts": ["小猫\n\"白背景\""]}, "metadata": {}}
        payload = {"type": "relay_message", "message": message}
        outer = json.loads(pack_event("relay_message", payload))
        self.assertEqual(outer["type"], "data_message")
        self.assertIsInstance(outer["data"], str)
        self.assertEqual(json.loads(outer["data"]), {"type": "relay_message", "payload": payload})

    def test_inbound_frames_accept_wrapped_events_and_top_level_errors(self):
        event = {"type": "state_update", "payload": {"new_state": "listening"}}
        self.assertEqual(unpack_event(json.dumps({"type": "data_message", "data": json.dumps(event)})), event)
        error = {"type": "error", "error": {"code": "session_expired"}}
        self.assertEqual(unpack_event(json.dumps(error)), error)

    def test_malformed_or_oversized_frames_do_not_reach_event_handler(self):
        for raw in (None, b"{}", "{", "[]", "null", "1", "x" * (1024 * 1024 + 1),
                    '{"type":"data_message"}', '{"type":"data_message","data":{}}',
                    '{"type":"data_message","data":"[]"}'):
            with self.subTest(raw_type=type(raw).__name__, size=len(raw) if isinstance(raw, (str, bytes)) else None):
                self.assertEqual(unpack_event(raw), {})

    def test_session_route_preserves_backend_model_and_voice_session_identity(self):
        session_id = "73f4c715-57dd-4d05-b204-25d1345d485f"
        for route in ("vp", "wm"):
            with self.subTest(route=route):
                session = session_payload(route, "gpt-6-thinking", session_id)
                self.assertEqual(session["voice_session_id"], session_id)
                self.assertEqual(session["voice_status_request_id"], session_id)
                self.assertEqual(session["backend_model"], "gpt-6-thinking")
                self.assertEqual(session["timezone"], "America/Los_Angeles")
                self.assertIn(session["timezone_offset_min"], (420, 480))
                self.assertEqual(session["conversation_mode"], {"kind": "primary_assistant"})
                self.assertTrue(session["enable_message_streaming"])
                self.assertFalse(session["model_speaks_first"])
                self.assertNotIn("conversation_id", session)
                if route == "vp":
                    self.assertEqual(session["voice_mode"], "advanced")
                    self.assertEqual(session["model_slug"], "gpt-6-thinking")
                    self.assertEqual(session["requested_default_model"], "gpt-6-thinking")
                else:
                    self.assertEqual(session["voice_mode"], "wingman")
                    for key in ("model_slug", "model_slug_advanced", "requested_default_model"):
                        self.assertEqual(session[key], "")

    def test_unsupported_route_or_metadata_model_is_rejected(self):
        for route, model in (("unknown", "gpt-6"), ("wm", "bidi")):
            with self.subTest(route=route, model=model), self.assertRaises(ValueError):
                session_payload(route, model, "unused")


class RelayStateTests(unittest.TestCase):
    def client(self, *, ready=True, channel_state="open", peer_state="connected", fatal=""):
        # 绕过 __init__，保证此组测试不接触凭据、HTTP Session 或 RTC 资源。
        client = VoiceClient.__new__(VoiceClient)
        client.report = {"text_submissions": 0}
        client.sent = False
        client.fatal = fatal
        client.ready = asyncio.Event()
        if ready:
            client.ready.set()
        client.pc = SimpleNamespace(connectionState=peer_state)
        client.channel = SimpleNamespace(readyState=channel_state, send=Mock())
        return client

    def test_text_is_submitted_once_with_user_message_contract(self):
        client = self.client()
        client.send("画一只小猫")
        client.channel.send.assert_called_once()
        event = unpack_event(client.channel.send.call_args.args[0])
        self.assertEqual(event["type"], "relay_message")
        self.assertEqual(event["payload"]["type"], "relay_message")
        message = event["payload"]["message"]
        self.assertEqual(message["author"], {"role": "user"})
        self.assertEqual(message["content"], {"content_type": "text", "parts": ["画一只小猫"]})
        self.assertNotIn("model", message)
        self.assertEqual(client.report["text_submissions"], 1)
        with self.assertRaises(VoiceFailure):
            client.send("第二次请求")
        client.channel.send.assert_called_once()

    def test_not_ready_closed_disconnected_or_failed_session_never_submits(self):
        for kwargs in ({"ready": False}, {"channel_state": "closed"},
                       {"peer_state": "disconnected"}, {"fatal": "upstream_voice_error"}):
            with self.subTest(**kwargs):
                client = self.client(**kwargs)
                with self.assertRaises(VoiceFailure):
                    client.send("画一只小猫")
                client.channel.send.assert_not_called()
                self.assertEqual(client.report["text_submissions"], 0)

    def test_invalid_prompt_never_reaches_transport(self):
        for prompt in ("", "  ", "bad\x00prompt", "x" * 4001):
            with self.subTest(length=len(prompt)):
                client = self.client()
                with self.assertRaises(ValueError):
                    client.send(prompt)
                client.channel.send.assert_not_called()

    def test_ambiguous_transport_failure_does_not_allow_resubmission(self):
        client = self.client()
        # send 抛错时无法认定对端未收到；守住单次提交，避免重复计费/生图。
        client.channel.send.side_effect = RuntimeError("transport_failed")
        with self.assertRaises(RuntimeError):
            client.send("画一只小猫")
        with self.assertRaises(VoiceFailure):
            client.send("画一只小猫")
        client.channel.send.assert_called_once()


class TransportConstructionTests(unittest.IsolatedAsyncioTestCase):
    async def test_sctp_reuses_primary_audio_transport_as_already_bundled(self):
        claims = {"https://api.openai.com/auth": {"chatgpt_account_id": "73f4c715-57dd-4d05-b204-25d1345d485f"}}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        fake_account = {"access_token": "test-header." + encoded + ".test-signature",
                        "web_session_token": "test-cookie-never-sent-to-network"}
        with patch("voice_client.ACCOUNT_PATH") as account_path, patch("voice_client.requests.Session"):
            account_path.read_text.return_value = json.dumps(fake_account)
            client = VoiceClient({}, route="wm", model="gpt-6-thinking")
        try:
            audio = next(t for t in client.pc.getTransceivers() if t.kind == "audio")
            self.assertIs(client.pc.sctp.transport, audio.receiver.transport)
            # aiortc 1.15 的兼容性回归：先建 SCTP 时 _bundled 为 False，
            # 处理 BUNDLE answer 会误关停与主音轨共享的 transport。升级库时需复核此私有属性。
            self.assertTrue(client.pc.sctp._bundled)
            self.assertTrue(client.channel.negotiated)
            self.assertEqual(client.channel.id, 0)
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
