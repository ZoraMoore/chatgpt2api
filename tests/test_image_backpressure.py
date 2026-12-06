from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-admin-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from curl_cffi.requests.exceptions import Timeout
from services.openai_backend_api import ImagePollTimeoutError, OpenAIBackendAPI
from services.log_service import LoggedCall, LogService
from utils.helper import UpstreamHTTPError


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def response(status=200, *, headers=None, data=None):
    return Mock(status_code=status, headers=headers or {}, text="test error",
                content=b"image-bytes", json=Mock(return_value=data or {}))


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.backend = object.__new__(OpenAIBackendAPI)
        self.backend.session = Mock()
        self.clock = Clock()
        self.patches = [
            patch("services.openai_backend_api.time.monotonic", self.clock.monotonic),
            patch("services.openai_backend_api.time.sleep", self.clock.sleep),
            patch("services.openai_backend_api.random.uniform", return_value=0),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_storage_503_retries_same_put_without_new_file_or_generation(self):
        busy, ok = response(503), response()
        self.backend.session.put.side_effect = [busy, ok]
        url = "https://storage.example.test/image?sig=test-private-signature"
        with patch("services.openai_backend_api.logger.info") as log:
            result = self.backend._request_image_transfer("PUT", url, "image_upload", data=b"same-image")
        self.assertIs(ok, result)
        self.assertEqual([1], self.clock.sleeps)
        calls = self.backend.session.put.call_args_list
        self.assertEqual([url, url], [c.args[0] for c in calls])
        self.assertEqual([b"same-image", b"same-image"], [c.kwargs["data"] for c in calls])
        self.assertEqual([120, 119], [c.kwargs["timeout"] for c in calls])
        busy.close.assert_called_once()
        self.backend.session.post.assert_not_called()
        self.assertNotIn("test-private-signature", str(log.call_args_list))
        self.assertNotIn("same-image", str(log.call_args_list))

    def test_existing_download_path_uses_recovery(self):
        self.backend.session.get.side_effect = [response(503), response()]
        self.assertEqual([b"image-bytes"], self.backend.download_image_bytes(["https://storage.example.test/result"]))
        self.assertEqual(2, self.backend.session.get.call_count)

    def test_non_transient_statuses_fail_without_retry(self):
        for status in (400, 401, 403, 404, 500):
            with self.subTest(status=status):
                self.backend.session.reset_mock()
                self.backend.session.get.return_value = response(status)
                with self.assertRaises(UpstreamHTTPError):
                    self.backend._request_image_transfer("GET", "https://storage.example.test/image", "image_download")
                self.backend.session.get.assert_called_once()
        self.assertEqual([], self.clock.sleeps)

    def test_retries_are_limited_and_never_replay_post(self):
        self.backend.session.get.return_value = response(503)
        with self.assertRaises(UpstreamHTTPError):
            self.backend._request_image_transfer("GET", "https://storage.example.test/image", "image_download")
        self.assertEqual(3, self.backend.session.get.call_count)
        self.assertEqual([1, 2], self.clock.sleeps)
        with self.assertRaises(ValueError):
            self.backend._request_image_transfer("POST", "https://chatgpt.com/backend-api/f/conversation", "generation")
        self.backend.session.post.assert_not_called()

    def test_retry_after_is_honored_and_long_wait_does_not_occupy_worker(self):
        for header, expected in (("0", 0), ("3", 3), ("invalid", 1), ("NaN", 1)):
            with self.subTest(header=header):
                self.clock.sleeps.clear()
                self.backend.session.get.side_effect = [response(503, headers={"Retry-After": header}), response()]
                self.backend._request_image_transfer("GET", "https://storage.example.test/image", "image_download")
                self.assertEqual([expected], self.clock.sleeps)
        self.backend.session.reset_mock()
        self.backend.session.get.side_effect = None
        self.backend.session.get.return_value = response(503, headers={"Retry-After": "60"})
        with self.assertRaises(UpstreamHTTPError):
            self.backend._request_image_transfer("GET", "https://storage.example.test/image", "image_download")
        self.backend.session.get.assert_called_once()

    def test_retry_after_http_date(self):
        header = format_datetime(datetime.fromtimestamp(1003, timezone.utc), usegmt=True)
        self.backend.session.get.side_effect = [response(503, headers={"Retry-After": header}), response()]
        with patch("services.openai_backend_api.time.time", return_value=1000):
            self.backend._request_image_transfer("GET", "https://storage.example.test/image", "image_download")
        self.assertEqual([3], self.clock.sleeps)

    def test_slow_attempt_leaves_only_remaining_total_budget(self):
        def request(_url, **kwargs):
            if self.backend.session.get.call_count == 1:
                self.clock.now += 118
                return response(503)
            self.assertEqual(1, kwargs["timeout"])
            return response()
        self.backend.session.get.side_effect = request
        self.backend._request_image_transfer("GET", "https://storage.example.test/image", "image_download")
        self.assertEqual(119, self.clock.now)

    def test_exhausted_budget_does_not_sleep_or_retry(self):
        def request(_url, **kwargs):
            self.clock.now += kwargs["timeout"]
            return response(503)
        self.backend.session.get.side_effect = request
        with self.assertRaises(UpstreamHTTPError):
            self.backend._request_image_transfer("GET", "https://storage.example.test/image", "image_download")
        self.backend.session.get.assert_called_once()
        self.assertEqual([], self.clock.sleeps)

    def test_invalid_transfer_inputs_never_make_network_calls(self):
        for url in (None, "file:///etc/passwd", "https://", "https://example.test/\ninjected", "https://example.test/" + "x" * 8192):
            with self.subTest(url_type=type(url).__name__), self.assertRaises(ValueError):
                self.backend._request_image_transfer("GET", url, "image_download")
        for timeout in (0, -1, float("inf"), float("nan"), "120"):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.backend._request_image_transfer("GET", "https://example.test/image", "image_download", timeout_secs=timeout)
        self.backend.session.get.assert_not_called()


class PollDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.backend = object.__new__(OpenAIBackendAPI)
        self.backend.base_url = "https://chatgpt.com"
        self.backend.session = Mock()
        self.backend._headers = lambda _path, extra=None: extra or {}
        cfg = SimpleNamespace(image_poll_initial_wait_secs=0, image_poll_interval_secs=1,
                              image_settle_enabled=False, image_check_before_hit_enabled=False)
        for p in [patch("services.openai_backend_api.time.monotonic", self.clock.monotonic),
                  patch("services.openai_backend_api.time.sleep", self.clock.sleep),
                  patch("services.openai_backend_api.config", cfg)]:
            p.start()
            self.addCleanup(p.stop)

    def test_task_and_conversation_requests_share_poll_budget(self):
        def tasks(**kwargs):
            self.assertEqual(5, kwargs["timeout_secs"])
            self.clock.now += 2
            return []
        def conversation(_id, **kwargs):
            self.assertEqual(3, kwargs["timeout_secs"])
            self.clock.now += 3
            raise Timeout("test timeout")
        self.backend._query_backend_tasks = Mock(side_effect=tasks)
        self.backend._get_conversation = Mock(side_effect=conversation)
        with self.assertRaises(ImagePollTimeoutError):
            self.backend._poll_image_results("test-conversation", timeout_secs=5)
        self.assertEqual(5, self.clock.now)
        self.assertEqual([], self.clock.sleeps)

    def test_exhausted_task_query_budget_prevents_another_http_call(self):
        def tasks(**kwargs):
            self.assertEqual(2, kwargs["timeout_secs"])
            self.clock.now += 2
            raise Timeout("test timeout")
        self.backend._query_backend_tasks = Mock(side_effect=tasks)
        self.backend._get_conversation = Mock()
        with self.assertRaises(ImagePollTimeoutError):
            self.backend._poll_image_results("test-conversation", timeout_secs=2)
        self.backend._get_conversation.assert_not_called()

    def test_conversation_path_fallback_shares_one_deadline(self):
        missing = response(404)
        def request(_url, **kwargs):
            if self.backend.session.get.call_count == 1:
                self.assertEqual(10, kwargs["timeout"])
                self.clock.now += 6
                return missing
            self.assertEqual(4, kwargs["timeout"])
            return response(data={"messages": []})
        self.backend.session.get.side_effect = request
        self.assertEqual({"messages": []}, self.backend._get_conversation("test", timeout_secs=10))
        missing.close.assert_called_once()


class QueueMetricsTests(unittest.TestCase):
    def test_waiting_for_worker_is_logged_without_changing_public_result(self):
        import anyio
        started, release = threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            logs = LogService(Path(directory) / "logs.jsonl")
            def first_handler():
                started.set()
                if not release.wait(5):
                    raise RuntimeError("test worker was not released")
                return {"data": [{"b64_json": "test-image"}]}
            async def scenario():
                with patch("services.log_service._get_image_worker_limiter", return_value=anyio.CapacityLimiter(1)):
                    first = asyncio.create_task(LoggedCall({}, "/v1/images/edits", "gpt-image-2.5", "first").run(first_handler))
                    while not started.is_set():
                        await asyncio.sleep(.001)
                    second = asyncio.create_task(LoggedCall({}, "/v1/images/edits", "gpt-image-2.5", "second").run(lambda: {"data": []}))
                    await asyncio.sleep(.06)
                    release.set()
                    return await asyncio.gather(first, second)
            try:
                with patch("services.log_service.log_service", logs):
                    public = asyncio.run(scenario())
            finally:
                release.set()
            self.assertEqual({"data": []}, public[1])
            second = next(x for x in logs.list() if x["summary"].startswith("second"))["detail"]
            self.assertGreaterEqual(second["queue_wait_ms"], 40)
            self.assertIsInstance(second["worker_duration_ms"], int)
            self.assertNotIn("queue_wait_ms", str(public))


if __name__ == "__main__":
    unittest.main()
