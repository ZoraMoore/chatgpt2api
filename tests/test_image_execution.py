from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-admin-key")

from PIL import Image
from services.account_service import AccountService
from services.image_execution import ImageWorkPool
from services.image_task_service import ImageTaskService, _public_task
from services.log_service import LoggedCall
from services.openai_backend_api import ImagePollTimeoutError
from services.protocol import conversation as conv


def png():
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(out, format="PNG")
    return out.getvalue()


class ImageExecutionTests(unittest.TestCase):
    def setUp(self):
        self.pool = ImageWorkPool(1)
        self.addCleanup(self.pool.executor.shutdown, wait=True, cancel_futures=True)

    def test_sync_stream_and_async_tasks_share_one_worker(self):
        started, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        active = maximum = count = 0

        def generate(request, index, total):
            nonlocal active, maximum, count
            with lock:
                active += 1
                maximum = max(maximum, active)
                count += 1
            started.set()
            try:
                if not release.wait(3):
                    raise RuntimeError("test release timeout")
                time.sleep(.01)
                return [conv.ImageOutput(kind="result", model=request.model, index=index, total=total,
                                         data=[{"url": "https://example.test/result.png"}])]
            finally:
                with lock:
                    active -= 1

        def handler(body):
            outputs = conv.stream_image_outputs_with_pool(conv.ConversationRequest(model="gpt-image-2"))
            return conv.stream_image_chunks(outputs) if body.get("stream") else conv.collect_image_outputs(outputs)

        with tempfile.TemporaryDirectory() as directory:
            service = ImageTaskService(Path(directory) / "tasks.json", generation_handler=handler)
            service._log_call = Mock()

            async def scenario():
                first = asyncio.create_task(LoggedCall({}, "/v1/images/generations", "gpt-image-2", "sync").run(handler, {}))
                for _ in range(200):
                    if started.is_set():
                        break
                    await asyncio.sleep(.005)
                self.assertTrue(started.is_set())
                second = asyncio.create_task(LoggedCall({}, "/v1/images/generations", "gpt-image-2", "stream").run(handler, {"stream": True}))
                task = service.submit_generation({"id": "owner"}, client_task_id="async", prompt="test",
                                                 model="gpt-image-2", size=None)
                self.assertEqual("queued", task["status"])
                await asyncio.sleep(.03)
                self.assertEqual(1, count)
                release.set()
                _, response = await asyncio.gather(first, second)
                async for _ in response.body_iterator:
                    pass

            try:
                with patch.object(conv, "image_work_pool", self.pool), \
                     patch("services.image_task_service.image_work_pool", self.pool), \
                     patch.object(conv, "_generate_single_image_impl", side_effect=generate), \
                     patch("services.log_service.log_service", Mock()), \
                     patch("services.log_service.run_in_threadpool", side_effect=AssertionError("shared web pool used")):
                    asyncio.run(scenario())
                    self.pool.submit(lambda: None).result(timeout=3)
            finally:
                release.set()
            self.assertEqual(3, count)
            self.assertEqual(1, maximum)
            self.assertEqual("success", service.list_tasks({"id": "owner"}, ["async"])["items"][0]["status"])

    def test_parallel_n_and_nested_tasks_cannot_expand_pool_or_deadlock(self):
        active = maximum = 0
        def generate(request, index, total):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            time.sleep(.005)
            active -= 1
            return [conv.ImageOutput(kind="result", model=request.model, index=index, total=total, data=[{}])]
        with patch.object(conv, "image_work_pool", self.pool), \
             patch.object(conv, "_generate_single_image_impl", side_effect=generate), \
             patch.object(conv.config, "data", {**conv.config.data, "image_parallel_generation": True}):
            request = conv.ConversationRequest(model="gpt-image-2", n=3)
            self.assertEqual(3, len(list(conv.stream_image_outputs_with_pool(request))))
            self.assertEqual(3, len(self.pool.submit(lambda: list(conv.stream_image_outputs_with_pool(request))).result(timeout=3)))
        self.assertEqual(1, maximum)

    def test_settlement_once_and_connection_errors_do_not_resubmit(self):
        cases = [
            (iter([conv.ImageOutput(kind="progress", model="gpt-image-2", index=1, total=1)]), False),
            (RuntimeError("connection timed out"), False),
            (RuntimeError("TLS connect error"), False),
            (ImagePollTimeoutError("生图超时"), False),
            (iter([conv.ImageOutput(kind="result", model="gpt-image-2", index=1, total=1, data=[{}])]), True),
        ]
        for response, success in cases:
            with self.subTest(success=success, response=type(response).__name__):
                account = Mock()
                account.get_available_access_token.return_value = "original-token"
                account.get_account.return_value = {}
                account.image_account_ref.return_value = "a" * 64
                backend = Mock(image_conversation_id="original-conversation")
                stream = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
                with patch.object(conv, "image_work_pool", self.pool), patch.object(conv, "account_service", account), \
                     patch.object(conv, "OpenAIBackendAPI", return_value=backend), \
                     patch.object(conv, "stream_image_outputs", stream):
                    try:
                        conv._generate_single_image(conv.ConversationRequest(model="gpt-image-2"), 1, 1)
                    except (conv.ImageGenerationError, ImagePollTimeoutError) as exc:
                        self.assertFalse(success)
                        self.assertEqual("original-conversation", exc.conversation_id)
                        self.assertEqual("a" * 64, exc.resume_account_ref)
                account.mark_image_result.assert_called_once_with("original-token", success)
                account.get_available_access_token.assert_called_once()
                stream.assert_called_once()
                backend.close.assert_called_once()


class ResumeImageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "tasks.json"
        self.service = ImageTaskService(self.path)
        self.service._log_call = Mock()
        self.service._tasks["owner:task"] = {
            "id": "task", "owner_id": "owner", "status": "error", "error": "生图超时",
            "conversation_id": "original-conversation", "resume_account_ref": "a" * 64,
            "model": "gpt-image-2", "mode": "generate", "response_format": "url",
            "base_url": "https://example.test", "prompt": "original prompt",
        }

    def backend(self, postprocess=False, final=False):
        image = {"id": "image", "author": {"role": "tool"}, "content": {
            "content_type": "multimodal_text", "parts": [{"content_type": "image_asset_pointer",
                                                         "asset_pointer": "sediment://file_" + "0" * 32}]}}
        messages = [image]
        if postprocess:
            messages.append({"id": "code", "author": {"role": "tool", "name": "container.exec"},
                             "content": {"content_type": "execution_output", "text": "omitted"}})
        if final:
            messages.append({"id": "final", "author": {"role": "assistant"}, "channel": "final",
                             "recipient": "all", "status": "finished_successfully", "end_turn": True,
                             "content": {"content_type": "text", "parts": ["[PNG](sandbox:/mnt/data/final.png)"]}})
        backend = Mock()
        backend._get_conversation.return_value = {"messages": messages}
        backend.resolve_conversation_image_urls.return_value = ["https://example.test/original.png"]
        backend.download_image_bytes.return_value = [png()]
        backend.download_final_sandbox_images.return_value = [png()]
        return backend

    def run_resume(self, backend):
        account = Mock()
        account.acquire_image_resume_token.return_value = "original-token"
        account.refresh_access_token.return_value = "rotated-original-token"
        inline = Mock()
        inline.submit.side_effect = lambda fn, *args: fn(*args)
        with patch("services.image_task_service.account_service", account), \
             patch("services.image_task_service.image_work_pool", inline), \
             patch("services.openai_backend_api.OpenAIBackendAPI", return_value=backend) as constructor, \
             patch.object(conv, "save_image_bytes", return_value="https://example.test/final.png"), \
             patch.object(conv, "_remove_image_conversation_later"):
            self.service.resume_poll({"id": "owner"}, "task", 10)
        constructor.assert_called_once_with(access_token="rotated-original-token")
        account.acquire_image_resume_token.assert_called_once_with("a" * 64, conversation_id="original-conversation")
        account.release_image_slot.assert_called_once_with("original-token")
        account.mark_image_result.assert_not_called()
        account.get_available_access_token.assert_not_called()
        backend.stream_conversation.assert_not_called()
        backend.close.assert_called_once()
        return self.service._tasks["owner:task"]

    def test_resume_uses_original_account_and_preserves_url_contract(self):
        backend = self.backend()
        result = self.run_resume(backend)
        self.assertEqual("success", result["status"])
        self.assertEqual("https://example.test/final.png", result["data"][0]["url"])
        self.assertNotIn("resume_account_ref", _public_task(result))
        self.assertNotIn("original-token", self.path.read_text())

    def test_resume_returns_final_sandbox_and_rejects_incomplete_postprocessing(self):
        for final in (False, True):
            with self.subTest(final=final):
                self.service._tasks["owner:task"].update(status="error", error="生图超时")
                backend = self.backend(postprocess=True, final=final)
                task = self.run_resume(backend)
                self.assertEqual("success" if final else "error", task["status"])
                backend.resolve_conversation_image_urls.assert_not_called()
                backend.download_image_bytes.assert_not_called()
                self.assertEqual(1 if final else 0, backend.download_final_sandbox_images.call_count)

    def test_resume_rechecks_postprocessing_that_starts_during_poll(self):
        backend = self.backend()
        before = backend._get_conversation.return_value
        after = self.backend(postprocess=True, final=True)._get_conversation.return_value
        backend._get_conversation.side_effect = [before, after]
        result = self.run_resume(backend)
        self.assertEqual("success", result["status"])
        backend.download_image_bytes.assert_not_called()
        backend.download_final_sandbox_images.assert_called_once()

    def test_async_failure_saves_original_account_context(self):
        error = conv.ImageGenerationError("upstream connection timed out", conversation_id="original-conversation")
        error.resume_account_ref = "a" * 64
        self.service.generation_handler = Mock(side_effect=error)
        self.service._run_task("owner:task", "generate", {"prompt": "test"}, {"id": "owner"}, "gpt-image-2")
        task = self.service._tasks["owner:task"]
        self.assertEqual("error", task["status"])
        self.assertEqual("original-conversation", task["conversation_id"])
        self.assertEqual("a" * 64, task["resume_account_ref"])
        self.assertNotIn("resume_account_ref", _public_task(task))

    def test_reload_keeps_resume_identity_and_checks_owner_and_timeout(self):
        self.service._save_locked()
        restored = ImageTaskService(self.path)
        self.assertEqual("a" * 64, restored._tasks["owner:task"]["resume_account_ref"])
        self.assertEqual("original-conversation", restored._tasks["owner:task"]["conversation_id"])
        for timeout in (float("nan"), float("inf"), True, 1, 121):
            with self.assertRaises(ValueError):
                restored.resume_poll({"id": "owner"}, "task", timeout)
        with self.assertRaisesRegex(ValueError, "task not found"):
            restored.resume_poll({"id": "other"}, "task", 10)
        restored._tasks["owner:task"].pop("resume_account_ref")
        with self.assertRaisesRegex(ValueError, "original account reference"):
            restored.resume_poll({"id": "owner"}, "task", 10)

    def test_original_account_reference_survives_rotation_but_not_workspace_change(self):
        def record(token, workspace):
            claims = {"https://api.openai.com/auth": {"chatgpt_account_id": workspace}}
            encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
            return {"access_token": f"{token}.{encoded}.signature", "user_id": "user", "source_type": "codex"}
        old = record("old", "workspace-A")
        new = record("new", "workspace-A")
        other = record("other", "workspace-B")
        service = object.__new__(AccountService)
        service._lock = threading.Lock()
        service._image_slot_condition = threading.Condition(service._lock)
        service._image_inflight = {}
        service._image_probe_leases = {}
        service._token_aliases = {}
        service._accounts = {x["access_token"]: x for x in (new, other)}
        ref = service._image_account_ref_from_record(old)
        self.assertEqual(ref, service._image_account_ref_from_record(new))
        self.assertNotEqual(ref, service._image_account_ref_from_record(other))
        token = service.acquire_image_resume_token(ref)
        self.assertEqual(new["access_token"], token)
        service.release_image_slot(token)
        self.assertEqual({}, service._image_inflight)
        service._accounts.pop(token)
        with self.assertRaisesRegex(ValueError, "no longer available"):
            service.acquire_image_resume_token(ref)


if __name__ == "__main__":
    unittest.main()
