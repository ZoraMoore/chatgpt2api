from __future__ import annotations

import copy
import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "isolated-session-test-key")

from services.account_service import AccountService
from services.web_session import normalize_web_session_token


SESSION = "a" * 32 + ".." + "b" * 16 + "." + "c" * 16 + "." + "d" * 16


class WebSessionImportTests(unittest.TestCase):
    def make_service(self):
        existing = {"access_token": "fixture-access", "source_type": "web", "type": "pro",
                    "status": "正常", "quota": 10, "email": "fixture@example.test",
                    "proxy": "http://proxy.example.test:8080", "created_at": "2026-01-01 00:00:00"}
        storage = Mock()
        storage.load_accounts.return_value = [copy.deepcopy(existing)]
        with patch.object(AccountService, "_load_cumulative_total", return_value=1):
            service = AccountService(storage)
        return service, storage, existing

    def test_session_import_updates_existing_account_and_persists_field(self):
        service, storage, existing = self.make_service()
        with patch("services.account_service.log_service.add") as log:
            result = service.add_account_items([{"accessToken": "fixture-access", "sessionToken": SESSION}])
        self.assertEqual(0, result["added"])
        self.assertEqual(1, len(result["items"]))
        saved = storage.save_accounts.call_args.args[0][0]
        self.assertEqual(SESSION, saved["web_session_token"])
        self.assertNotIn("sessionToken", saved)
        for key, value in existing.items():
            self.assertEqual(value, saved[key])
        self.assertNotIn(SESSION, str(log.call_args_list))
        storage.load_accounts.return_value = [copy.deepcopy(saved)]
        with patch.object(AccountService, "_load_cumulative_total", return_value=1):
            reloaded = AccountService(storage)
        self.assertEqual(SESSION, reloaded.get_account("fixture-access")["web_session_token"])

    def test_token_only_import_keeps_existing_session_and_account_eligible(self):
        service, storage, _ = self.make_service()
        service._accounts["fixture-access"]["web_session_token"] = SESSION
        with patch("services.account_service.log_service.add"):
            service.add_accounts(["fixture-access"])
        self.assertEqual(SESSION, storage.save_accounts.call_args.args[0][0]["web_session_token"])
        self.assertEqual(["fixture-access"], service._list_ready_candidate_tokens())
        service._accounts["fixture-access"].pop("web_session_token")
        self.assertEqual(["fixture-access"], service._list_ready_candidate_tokens())

    def test_invalid_session_aborts_import_without_saving_or_disclosing_value(self):
        service, storage, _ = self.make_service()
        for value in [123, {}, "invalid", SESSION + "\r\nsecret-fixture", "中" + SESSION, SESSION + "x" * 16384]:
            with self.subTest(value_type=type(value).__name__), self.assertRaises(ValueError) as caught:
                service.add_account_items([{"accessToken": "fixture-access", "sessionToken": value}])
            self.assertNotIn("secret-fixture", str(caught.exception))
        storage.save_accounts.assert_not_called()

    def test_web_session_does_not_change_codex_or_adobe_imports(self):
        codex = AccountService._prepare_account_payload({"access_token": "fixture-access", "type": "codex"})
        self.assertEqual("codex", codex["source_type"])
        adobe = AccountService._prepare_account_payload({"access_token": "fixture-access", "session_cookies": "fixture-cookie"})
        self.assertEqual("adobe", adobe["source_type"])
        self.assertNotIn("web_session_token", adobe)
        self.assertEqual("", normalize_web_session_token(None))


if __name__ == "__main__":
    unittest.main()
