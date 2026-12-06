from __future__ import annotations

import copy
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-admin-key")

from services.account_service import AccountService
from services.storage.json_storage import JSONStorageBackend


class MemoryStorage:
    def __init__(self, items):
        self.items = copy.deepcopy(items)

    def load_accounts(self):
        return copy.deepcopy(self.items)

    def save_accounts(self, items):
        self.items = copy.deepcopy(items)


class AccountQuotaTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 16, 9, tzinfo=timezone.utc)
        self.reset = self.now + timedelta(days=1)
        test = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return test.now.astimezone(tz) if tz else test.now.replace(tzinfo=None)

        clock = patch("services.account_service.datetime", Clock)
        clock.start()
        self.addCleanup(clock.stop)
        logs = patch("services.account_service.log_service.add")
        logs.start()
        self.addCleanup(logs.stop)
        self.storage = MemoryStorage([self.account()])
        self.service = self.make_service(self.storage)

    def account(self, **changes):
        item = {"access_token": "synthetic-quota-token", "source_type": "codex", "type": "edu_plus",
                "status": "正常", "quota": 120, "success": 0, "restore_at": self.reset.isoformat(),
                "limits_progress": [{"feature_name": "image_gen", "remaining": 120,
                                     "reset_after": self.reset.isoformat()}]}
        return {**item, **changes}

    def make_service(self, storage):
        service = AccountService(storage)
        service.refresh_access_token = Mock(side_effect=lambda token, **kw: token)
        return service

    def current(self):
        return self.service.get_account("synthetic-quota-token")

    def refresh(self, quota=120, reset=None, during_fetch=None):
        restore = reset if reset is not None else self.reset.isoformat()
        result = {"type": "edu_plus", "status": "正常" if quota else "限流", "quota": quota,
                  "restore_at": restore,
                  "limits_progress": [{"feature_name": "image_gen", "remaining": quota,
                                       "reset_after": restore}]}
        backend = Mock()
        backend.get_user_info.side_effect = lambda: (during_fetch() if during_fetch else None) or result
        with patch("services.openai_backend_api.OpenAIBackendAPI", return_value=backend):
            return self.service.fetch_remote_info("synthetic-quota-token")

    def success(self):
        return self.service.mark_image_result("synthetic-quota-token", True)

    def test_successful_images_keep_decreasing_across_preflight_refreshes(self):
        for remaining in (119, 118, 117):
            self.refresh()
            self.success()
            self.assertEqual(remaining, self.refresh()["quota"])
        self.assertEqual(3, self.current()["success"])
        self.assertEqual(120, self.current()["image_quota_reported"])

    def test_lower_upstream_balance_is_not_subtracted_twice(self):
        self.success()
        self.assertEqual(100, self.refresh(100)["quota"])
        self.success()
        self.assertEqual(99, self.refresh(99)["quota"])

    def test_zero_upstream_balance_stays_limited_before_reset(self):
        self.refresh(0)
        account = self.refresh(120)
        self.assertEqual(0, account["quota"])
        self.assertEqual("限流", account["status"])

    def test_local_exhaustion_is_not_refilled_by_refresh(self):
        self.service.update_account("synthetic-quota-token", {"quota": 1})
        self.success()
        self.assertEqual(0, self.refresh()["quota"])
        self.assertEqual("限流", self.current()["status"])

    def test_reset_time_is_pinned_despite_upstream_clock_drift(self):
        self.success()
        self.refresh()
        self.now += timedelta(hours=2)
        account = self.refresh(reset=(self.reset + timedelta(hours=2)).isoformat())
        self.assertEqual(self.reset.isoformat(), account.get("image_quota_reset_at"))
        self.assertEqual(self.reset.isoformat(), account["restore_at"])
        self.assertEqual(119, account["quota"])

    def test_confirmed_new_cycle_restores_balance(self):
        self.refresh(0)
        self.now = self.reset + timedelta(seconds=1)
        new_reset = self.now + timedelta(days=1)
        account = self.refresh(120, new_reset.isoformat())
        self.assertEqual(120, account["quota"])
        self.assertEqual("正常", account["status"])
        self.assertEqual(new_reset.isoformat(), account.get("image_quota_reset_at"))

    def test_expired_reset_without_new_cycle_does_not_refill(self):
        self.refresh(0)
        self.now = self.reset + timedelta(seconds=1)
        self.assertEqual(0, self.refresh(120)["quota"])

    def test_new_account_initializes_from_upstream(self):
        self.storage = MemoryStorage([self.account(quota=0, restore_at=None, limits_progress=[])])
        self.service = self.make_service(self.storage)
        self.assertEqual(120, self.refresh()["quota"])

    def test_failed_generation_does_not_decrease_balance(self):
        self.service.mark_image_result("synthetic-quota-token", False)
        self.assertEqual(120, self.current()["quota"])
        self.assertEqual(0, self.current()["success"])

    def test_failed_remote_refresh_keeps_account_unchanged(self):
        self.success()
        before = self.current()
        backend = Mock()
        backend.get_user_info.side_effect = RuntimeError("conversation/init failed: HTTP 403")
        with patch("services.openai_backend_api.OpenAIBackendAPI", return_value=backend):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                self.service.fetch_remote_info("synthetic-quota-token")
        self.assertEqual(before, self.current())

    def test_generation_settling_during_refresh_keeps_its_decrement(self):
        self.success()
        self.assertEqual(118, self.refresh(during_fetch=lambda: (self.success(), None)[1])["quota"])

    def test_quota_state_survives_json_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = JSONStorageBackend(Path(directory) / "accounts.json")
            storage.save_accounts([self.account()])
            self.service = self.make_service(storage)
            self.success()
            self.refresh()
            self.service = self.make_service(storage)
            self.assertEqual(119, self.refresh()["quota"])
            self.assertEqual(self.reset.isoformat(), self.current()["image_quota_reset_at"])

    def test_manual_quota_update_keeps_existing_behavior(self):
        self.success()
        self.refresh()
        account = self.service.update_account("synthetic-quota-token", {"quota": 120, "status": "正常"})
        self.assertEqual(120, account["quota"])

    def test_firefly_refresh_keeps_existing_behavior(self):
        self.storage = MemoryStorage([self.account(source_type="adobe", type="firefly", quota=20)])
        self.service = self.make_service(self.storage)
        with patch.object(self.service, "_fetch_firefly_remote_info", return_value={"quota": 100}) as fetch:
            self.assertEqual(100, self.service.fetch_remote_info("synthetic-quota-token")["quota"])
        fetch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
