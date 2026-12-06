from __future__ import annotations

import base64
import json
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-admin-key")

from curl_cffi import CurlOpt, requests
from services.openai_backend_api import ChatRequirements, OpenAIBackendAPI
from services.protocol.conversation import iter_conversation_payloads
from utils.helper import UpstreamHTTPError


class WebImageProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 仅保留 HAR 的协议字段；提示词、消息标识和时间已替换，未保存凭据。
        cls.fixture = json.loads((Path(__file__).parent / "fixtures/web_image_har_request.json").read_text())

    def backend(self):
        backend = object.__new__(OpenAIBackendAPI)
        backend.access_token = "test-token"
        backend.image_transport = "conversation"
        backend.base_url = "https://chatgpt.com"
        backend.progress_callback = None
        backend.device_id = "fixture-device-id"
        backend.session_id = "fixture-session-id"
        backend.client_version = "fixture-version"
        backend.client_build_number = "fixture-build"
        backend.session = Mock()
        backend.session.headers = {}
        backend._timezone_fields = lambda: {"timezone": "Asia/Shanghai", "timezone_offset_min": -480}
        backend.session.curl_options = {}
        backend._headers = lambda _path, extra=None: dict(extra or {})
        backend._bootstrap = Mock()
        backend._get_chat_requirements = Mock(return_value=ChatRequirements(token="test-requirements"))
        return backend

    def response(self, payload):
        return Mock(status_code=200, json=Mock(return_value=payload), headers={}, text="")

    def test_voice_message_payload_keeps_har_shape_for_both_aliases(self):
        for model in ("gpt-image-2", "gpt-image-2.5"):
            with self.subTest(model=model):
                backend = self.backend()
                # 普通会话已迁移；此旧帮助函数仍供语音 relay_message 使用，保持原契约。
                actual = backend._image_generation_payload("测试小猫", model)
                actual["messages"][0].update(id="fixture-message-id", create_time=0)
                actual["browser_context"]["instance_id"] = "fixture-browser-id"
                self.assertEqual(self.fixture["conversation"], actual)

    def test_stream_prepares_and_forwards_conduit_for_both_aliases(self):
        for model in ("gpt-image-2", "gpt-image-2.5"):
            with self.subTest(model=model):
                backend = self.backend()
                stream = self.response({})
                stream.iter_lines.return_value = iter([b"data: [DONE]", b""])
                backend.session.post.side_effect = [self.response({"conduit_token": "test-conduit"}), stream]
                backend.session.curl_options[CurlOpt.TIMEOUT_MS] = 42
                self.assertEqual(["[DONE]"], list(backend._stream_picture_conversation("测试小猫", model, [])))
                calls = backend.session.post.call_args_list
                self.assertEqual(["https://chatgpt.com/backend-api/f/conversation/prepare",
                                  "https://chatgpt.com/backend-api/f/conversation"], [c.args[0] for c in calls])
                self.assertEqual("test-conduit", calls[1].kwargs["headers"]["X-Conduit-Token"])
                self.assertNotIn("X-OpenAI-Web-Frontend", calls[1].kwargs["headers"])
                self.assertTrue(calls[1].kwargs["headers"]["X-Oai-Turn-Trace-Id"])
                self.assertEqual("fixture-device-id", calls[1].kwargs["headers"]["OAI-Device-Id"])
                self.assertTrue(calls[1].kwargs["stream"])
                self.assertEqual(42, backend.session.curl_options[CurlOpt.TIMEOUT_MS])
                stream.close.assert_called_once()

    def test_missing_conduit_stops_before_generation(self):
        for value in (None, "", " ", 123):
            with self.subTest(value=value):
                backend = self.backend()
                backend.session.post.return_value = self.response({"conduit_token": value})
                with self.assertRaisesRegex(RuntimeError, "conduit token"):
                    list(backend._stream_picture_conversation("测试小猫", "gpt-image-2.5", []))
                self.assertEqual(1, backend.session.post.call_count)

    def test_every_new_image_request_starts_a_new_conversation(self):
        requests_sent = []
        for index in range(2):
            backend = self.backend()
            # 即使客户端对象保留了旧任务的读结果标识，创建请求也不能带上旧会话。
            backend.image_conversation_id = "old-conversation"
            backend.session.post.return_value = self.response({"conduit_token": "test-conduit"})
            backend._prepare_image_conversation("独立图片", ChatRequirements(token="test"), "gpt-image-2")
            prepare = backend.session.post.call_args.kwargs["json"]
            generation = backend._image_generation_payload("独立图片", "gpt-image-2")
            for body in (prepare, generation):
                self.assertNotIn("conversation_id", body)
                self.assertEqual("client-created-root", body["parent_message_id"])
            self.assertEqual(1, len(generation["messages"]))
            requests_sent.append(generation)
        self.assertNotEqual(requests_sent[0]["messages"][0]["id"], requests_sent[1]["messages"][0]["id"])
        self.assertNotEqual(requests_sent[0]["browser_context"], requests_sent[1]["browser_context"])

    def test_edit_keeps_uploaded_reference_metadata(self):
        reference = {"file_id": "file-input", "width": 64, "height": 32, "file_size": 100,
                     "mime_type": "image/png", "file_name": "input.png"}
        for model in ("gpt-image-2", "gpt-image-2.5"):
            message = self.backend()._image_generation_payload("编辑图片", model, [reference])["messages"][0]
            self.assertEqual("multimodal_text", message["content"]["content_type"])
            self.assertEqual("file-service://file-input", message["content"]["parts"][0]["asset_pointer"])
            self.assertEqual("file-input", message["metadata"]["attachments"][0]["id"])
            self.assertNotIn("system_hints", message["metadata"])
            self.assertEqual("image/png", message["metadata"]["attachments"][0]["mime_type"])

    def test_download_uses_har_path_and_rejects_path_injection(self):
        backend = self.backend()
        backend.session.get.return_value = self.response({"download_url": "https://chatgpt.com/backend-api/estuary/content"})
        self.assertTrue(backend._get_file_download_url("file_" + "0" * 32).endswith("/estuary/content"))
        self.assertEqual("https://chatgpt.com/backend-api/files/download/file_" + "0" * 32,
                         backend.session.get.call_args.args[0])
        for value in ("../file-x", "file-x?other=1", "file-x/extra", "file-" + "x" * 201, None):
            with self.assertRaises(ValueError):
                backend._get_file_download_url(value)
        self.assertEqual(1, backend.session.get.call_count)

    def test_shared_headers_do_not_change_other_protocols(self):
        headers = self.backend()._image_headers("/backend-api/f/conversation", ChatRequirements(token="test"))
        self.assertNotIn("Originator", headers)
        self.assertNotIn("X-OpenAI-Web-Frontend", headers)

    def test_web_account_header_comes_only_from_valid_current_token_claim(self):
        valid = "12345678-1234-1234-1234-123456789abc"
        for claim in (valid, "bad\r\nInjected: header", "x" * 1000, 123, None):
            with self.subTest(claim_type=type(claim).__name__):
                backend = self.backend()
                payload = {"https://api.openai.com/auth": {"chatgpt_account_id": claim}}
                encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
                backend.access_token = f"test.{encoded}.test"
                headers = backend._image_headers("/backend-api/f/conversation", ChatRequirements(token="test"),
                                                 web_image=True)
                self.assertEqual(valid if claim == valid else None, headers.get("ChatGPT-Account-Id"))
        backend.access_token = "opaque-token"
        headers = backend._image_headers("/backend-api/f/conversation", ChatRequirements(token="test"), web_image=True)
        self.assertNotIn("ChatGPT-Account-Id", headers)

    def test_stream_http_error_reads_bounded_body_and_closes_response(self):
        for chunks in ([b'{"detail":', b'"Model not found"}'], [b"x" * 70000, b"must not read"]):
            with self.subTest(json_error=chunks[0].startswith(b"{")):
                backend = self.backend()
                response = requests.Response()
                response.status_code = 404
                response.iter_content = Mock(return_value=iter(chunks))
                response.close = Mock()
                backend.session.post.return_value = response
                with self.assertRaises(UpstreamHTTPError) as raised:
                    backend._post_image_conversation({}, ChatRequirements(token="test"), "test-conduit", 30)
                self.assertEqual(404, raised.exception.status_code)
                if chunks[0].startswith(b"{"):
                    self.assertEqual({"detail": "Model not found"}, raised.exception.body)
                else:
                    self.assertEqual(65536, len(response.content))
                response.close.assert_called_once()

    def test_image_result_survives_false_tool_invoked_metadata(self):
        # HAR 中图片先于统计元数据到达，tool_invoked=false 不能覆盖已收到的图片。
        file_id = "file_" + "0" * 32
        payloads = [json.dumps({"v": {"conversation_id": "test-conversation", "message": {
            "author": {"role": "tool"}, "content": {"content_type": "multimodal_text", "parts": [
                {"content_type": "image_asset_pointer", "asset_pointer": "sediment://" + file_id}
            ]}}}}), json.dumps({"type": "server_ste_metadata", "metadata": {
                "tool_invoked": False, "turn_use_case": "image gen"}}), "[DONE]"]
        result = list(iter_conversation_payloads(iter(payloads)))[-1]
        self.assertEqual([file_id], result["file_ids"])
        self.assertEqual([file_id], result["sediment_ids"])
        self.assertTrue(result["done"])


if __name__ == "__main__":
    unittest.main()
