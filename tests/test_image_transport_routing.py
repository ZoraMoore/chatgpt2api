from __future__ import annotations

import concurrent.futures
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-admin-key")

from services.config import config
from services.image_execution import ImageWorkPool
from services.openai_backend_api import OpenAIBackendAPI
from services.protocol import conversation as conv
from services.protocol import openai_v1_chat_complete as chat
from services.protocol import openai_v1_image_edit as edits
from services.protocol import openai_v1_image_generations as generations
from services.protocol import openai_v1_response as responses
from services.voice_image_transport import VoiceImageError


class RequestCaptured(Exception):
    pass


class ImageTransportRoutingTests(unittest.TestCase):
    def setUp(self):
        self.mode = "voice"
        self.config_mode = patch.object(type(config), "image_transport", property(lambda _: self.mode), create=True)
        self.config_mode.start()
        self.addCleanup(self.config_mode.stop)

    def backend(self, mode):
        backend = object.__new__(OpenAIBackendAPI)
        backend.access_token = "synthetic-account"
        backend.image_transport = mode
        backend.progress_callback = None
        backend._web_session_token = ""
        backend._upload_image = Mock(return_value={"file_id": "file-reference"})
        backend._bootstrap = Mock()
        backend._get_chat_requirements = Mock()
        backend._prepare_image_conversation = Mock(return_value="synthetic-conduit")
        backend._start_image_generation = Mock(return_value=Mock())
        backend._start_image_generation.return_value.iter_lines.return_value = iter([])
        backend.session = Mock()
        self.addCleanup(backend.close)
        return backend

    def test_request_captures_mode_before_global_change(self):
        request = conv.ConversationRequest(model="gpt-image-2", n=3)
        self.mode = "conversation"
        self.assertEqual("voice", getattr(request, "image_transport", None))
        self.assertEqual("conversation", getattr(conv.ConversationRequest(), "image_transport", None))

    def test_backend_captures_mode_at_construction(self):
        with patch("services.openai_backend_api.requests.Session", return_value=Mock()):
            backend = OpenAIBackendAPI()
        self.addCleanup(backend.close)
        self.mode = "conversation"
        self.assertEqual("voice", getattr(backend, "image_transport", None))

    def test_conversation_generation_and_edit_never_start_voice(self):
        for images in ([], ["synthetic-reference"]):
            with self.subTest(images=bool(images)):
                backend = self.backend("conversation")
                with patch.dict(os.environ, {"CHATGPT2API_IMAGE_TRANSPORT": "voice"}), \
                     patch("services.webimage_conversation_transport.stream_webimage_conversation", return_value=iter(["[DONE]"])) as ordinary, \
                     patch("services.voice_image_transport.stream_voice_image", side_effect=AssertionError("conversation opened voice")):
                    self.assertEqual(["[DONE]"], list(backend._stream_picture_conversation("draw", "gpt-image-2", images)))
                ordinary.assert_called_once_with(backend, "draw", "gpt-image-2", images)
                backend._start_image_generation.assert_not_called()
                backend._upload_image.assert_not_called()

    def test_mixed_concurrent_modes_use_own_transport(self):
        barrier = threading.Barrier(2)
        voice = self.backend("voice")
        ordinary = self.backend("conversation")

        def voice_stream(*_):
            barrier.wait(timeout=3)
            yield "voice-result"

        def ordinary_stream(*_):
            barrier.wait(timeout=3)
            yield "conversation-result"
            yield "[DONE]"

        with patch.dict(os.environ, {"CHATGPT2API_IMAGE_TRANSPORT": "voice"}), \
             patch("services.voice_image_transport.stream_voice_image", side_effect=voice_stream) as stream, \
             patch("services.webimage_conversation_transport.stream_webimage_conversation", side_effect=ordinary_stream) as ordinary_call, \
             concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(list, voice._stream_picture_conversation("draw", "gpt-image-2", []))
            second = executor.submit(list, ordinary._stream_picture_conversation("draw", "gpt-image-2", []))
            self.assertEqual(["voice-result"], first.result(timeout=4))
            self.assertEqual(["conversation-result", "[DONE]"], second.result(timeout=4))
            self.assertEqual("voice", os.environ["CHATGPT2API_IMAGE_TRANSPORT"])
            stream.assert_called_once()
        voice._start_image_generation.assert_not_called()
        ordinary_call.assert_called_once_with(ordinary, "draw", "gpt-image-2", [])
        ordinary._start_image_generation.assert_not_called()

    def test_voice_failure_does_not_fall_back_when_global_mode_changed(self):
        self.mode = "conversation"
        backend = self.backend("voice")
        with patch.dict(os.environ, {"CHATGPT2API_IMAGE_TRANSPORT": "conversation"}), \
             patch("services.voice_image_transport.stream_voice_image", side_effect=VoiceImageError("connection_failed")):
            with self.assertRaises(VoiceImageError):
                list(backend._stream_picture_conversation("draw", "gpt-image-2", []))
        backend._bootstrap.assert_not_called()
        backend._start_image_generation.assert_not_called()

    def test_all_protocols_keep_internal_snapshot_and_ignore_public_override(self):
        cases = [
            (generations, {"prompt": "draw"}),
            (edits, {"prompt": "draw", "images": [(b"reference", "ref.png", "image/png")]}),
            (chat, {"messages": [{"role": "user", "content": "draw"}]}),
            (responses, {"input": "draw", "tools": [{"type": "image_generation"}]}),
        ]
        for module, payload in cases:
            for streaming in (False, True):
                for captured_mode in (None, "conversation"):
                    with self.subTest(protocol=module.__name__, stream=streaming, mode=captured_mode):
                        captured = []

                        def capture(request):
                            captured.append(request)
                            raise RequestCaptured()

                        body = {"model": "gpt-image-2", "stream": streaming, "image_transport": "conversation", **payload}
                        if captured_mode:
                            body["_image_transport"] = captured_mode
                        with patch.object(module, "stream_image_outputs_with_pool", side_effect=capture):
                            with self.assertRaises(RequestCaptured):
                                result = module.handle(body)
                                if not isinstance(result, dict):
                                    list(result)
                        self.assertEqual(captured_mode or "voice", getattr(captured[0], "image_transport", None))

    def test_n_images_keep_request_snapshot_in_serial_and_parallel_workers(self):
        for parallel in (False, True):
            with self.subTest(parallel=parallel):
                self.mode = "voice"
                request = conv.ConversationRequest(model="gpt-image-2", prompt="draw", n=3)
                self.mode = "conversation"
                pool = ImageWorkPool(3)
                observed = []
                account = Mock()
                account.get_available_access_token.return_value = "synthetic-account"
                account.get_account.return_value = {}

                def generate(backend, req, index, total):
                    observed.append((backend.image_transport, index, total))
                    yield conv.ImageOutput(kind="result", model=req.model, index=index, total=total, data=[{"url": "https://example.test/image.png"}])

                try:
                    with patch.object(type(config), "image_parallel_generation", property(lambda _: parallel)), \
                         patch.object(conv, "image_work_pool", pool), \
                         patch.object(conv, "account_service", account), \
                         patch.object(conv, "OpenAIBackendAPI", side_effect=lambda **_: SimpleNamespace(image_transport=self.mode, close=lambda: None)), \
                         patch.object(conv, "stream_image_outputs", side_effect=generate):
                        self.assertEqual(3, len(list(conv.stream_image_outputs_with_pool(request))))
                finally:
                    pool.executor.shutdown(wait=True)
                self.assertEqual([("voice", 1, 3), ("voice", 2, 3), ("voice", 3, 3)], sorted(observed))

    def test_voice_submission_error_never_reacquires_account(self):
        request = conv.ConversationRequest(model="gpt-image-2", prompt="draw")
        self.mode = "conversation"
        account = Mock()
        account.get_available_access_token.return_value = "synthetic-account"
        account.get_account.return_value = {}
        backend = SimpleNamespace(image_transport=self.mode, close=Mock(),
                                  _voice_image_session=SimpleNamespace(sent=True, diagnostic_snapshot=lambda: {}))
        observed = []

        def failed_stream(active_backend, *_):
            observed.append(active_backend.image_transport)
            raise RuntimeError("access token expired")

        with patch.object(conv, "account_service", account), \
             patch.object(conv, "OpenAIBackendAPI", return_value=backend), \
             patch.object(conv, "stream_image_outputs", side_effect=failed_stream):
            with self.assertRaises(conv.ImageGenerationError):
                conv._generate_single_image_impl(request, 1, 1)
        self.assertEqual(["voice"], observed)
        account.get_available_access_token.assert_called_once()
        account.refresh_access_token.assert_not_called()
        account.mark_image_result.assert_called_once_with("synthetic-account", False)
        backend.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
