from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-admin-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import sub2api_service
from services.sub2api_session_service import (
    Sub2APISessionError,
    Sub2APISessionManager,
    get_compatible_admin_response,
)


BASE_URL = "https://sub2api.example.test"
ACCOUNT_PATH = "/api/v1/admin/accounts"
PROVIDER_PATH = "/api/v1/admin/providers"
SERVER = {
    "id": "test-server", "base_url": BASE_URL + "/", "email": "admin@example.test",
    "password": "test-password", "api_key": "", "group_id": "24",
}


def response(status: int, data: object = None):
    return Mock(status_code=status, ok=200 <= status < 300, json=Mock(return_value=data))


def envelope(data: object):
    return {"code": 0, "data": data}


def account(number: int):
    return {"id": number, "name": "account-" + str(number),
            "credentials": {"email": "account@example.test", "plan_type": "edu_plus"},
            "status": "active"}


class Sub2APICompatTests(unittest.TestCase):
    def manager(self, get_responses=()):
        session = Mock()
        session.post.return_value = response(200, envelope({"access_token": "test-access-token"}))
        session.get.side_effect = list(get_responses)
        manager = Sub2APISessionManager(session_factory=lambda: session, clock=lambda: 100)
        manager.begin_login(SERVER)
        return manager, session

    def test_legacy_success_and_other_errors_do_not_try_provider_path(self):
        for status in (200, 301, 400, 401, 403, 429, 500, 502):
            with self.subTest(status=status):
                session = Mock()
                original = response(status)
                session.get.return_value = original
                actual = get_compatible_admin_response(session, BASE_URL, ACCOUNT_PATH, headers={})
                self.assertIs(original, actual)
                self.assertEqual(1, session.get.call_count)

    def test_only_account_list_and_export_paths_have_fallback(self):
        for path in ("/api/v1/admin/groups", ACCOUNT_PATH + "/123", ACCOUNT_PATH + "/unknown"):
            with self.subTest(path=path):
                session = Mock()
                session.get.return_value = response(404)
                self.assertEqual(404, get_compatible_admin_response(session, BASE_URL, path, headers={}).status_code)
                self.assertEqual(1, session.get.call_count)

    def test_login_2fa_loads_provider_accounts_with_same_session_and_filters(self):
        session = Mock()
        session.post.side_effect = [
            response(200, envelope({"requires_2fa": True, "temp_token": "test-challenge"})),
            response(200, envelope({"access_token": "test-access-token", "expires_in": 3600})),
        ]
        session.get.side_effect = [response(404), response(200, envelope({"items": [account(7)], "total": 1}))]
        factory = Mock(return_value=session)
        manager = Sub2APISessionManager(session_factory=factory, clock=lambda: 100)
        with patch.object(sub2api_service, "sub2api_session_manager", manager):
            self.assertEqual("login_2fa_required", sub2api_service.sync_remote_accounts(SERVER)["status"])
            result = sub2api_service.complete_remote_login_2fa(SERVER, "123456")
        self.assertEqual("authenticated", result["status"])
        self.assertEqual(["7"], [a["id"] for a in result["accounts"]])
        self.assertNotIn("test-access-token", str(result))
        factory.assert_called_once()
        calls = session.get.call_args_list
        self.assertEqual([BASE_URL + ACCOUNT_PATH, BASE_URL + PROVIDER_PATH], [c.args[0] for c in calls])
        self.assertEqual({"platform": "openai", "type": "oauth", "page": 1, "page_size": 200, "group": "24"}, calls[0].kwargs["params"])
        self.assertIs(calls[0].kwargs["params"], calls[1].kwargs["params"])
        self.assertIs(calls[0].kwargs["headers"], calls[1].kwargs["headers"])
        self.assertEqual("Bearer test-access-token", calls[1].kwargs["headers"]["Authorization"])

    def test_invalid_2fa_stops_before_account_requests(self):
        manager, session = self.manager()
        manager._states[SERVER["id"]].temp_token = "test-challenge"
        session.post.return_value = response(403, {"message": "private-upstream-body"})
        with self.assertRaises(Sub2APISessionError) as ctx:
            manager.complete_login_2fa(SERVER["id"], "123456")
        self.assertEqual("LOGIN_2FA_INVALID", ctx.exception.code)
        self.assertNotIn("private-upstream-body", str(ctx.exception))
        session.get.assert_not_called()

    def test_api_key_listing_uses_same_compatibility_and_headers(self):
        session = Mock()
        session.get.side_effect = [response(404), response(200)]
        server = {**SERVER, "api_key": "test-api-key"}
        params = {"group": "24", "page": 2}
        self.assertEqual(200, sub2api_service._remote_get(server, ACCOUNT_PATH, params=params, api_key_session=session).status_code)
        calls = session.get.call_args_list
        self.assertEqual(BASE_URL + PROVIDER_PATH, calls[1].args[0])
        self.assertIs(params, calls[1].kwargs["params"])
        self.assertEqual({"x-api-key": "test-api-key", "Accept": "application/json"}, calls[1].kwargs["headers"])

    def test_provider_fallback_keeps_pagination(self):
        manager, session = self.manager([
            response(404), response(200, envelope({"items": [account(i) for i in range(200)], "total": 201})),
            response(404), response(200, envelope({"items": [account(200)], "total": 201})),
        ])
        with patch.object(sub2api_service, "sub2api_session_manager", manager):
            self.assertEqual(201, len(sub2api_service.list_remote_accounts(SERVER)))
        calls = session.get.call_args_list
        self.assertEqual([1, 1, 2, 2], [c.kwargs["params"]["page"] for c in calls])
        self.assertTrue(all(c.kwargs["params"]["group"] == "24" for c in calls))

    def test_provider_export_is_normalized_and_selected_tokens_are_matched(self):
        exported = {"providers": [
            {"id": 7, "credentials": {"access_token": "test-selected-token"}},
            {"id": 8, "credentials": {"access_token": "test-unselected-token"}},
        ]}
        manager, session = self.manager([response(404), response(200, envelope(exported))])
        with patch.object(sub2api_service, "sub2api_session_manager", manager):
            tokens, errors = sub2api_service._fetch_access_tokens_for_accounts(SERVER, ["7"])
        self.assertEqual(["test-selected-token"], tokens)
        self.assertEqual([], errors)
        self.assertNotIn("accounts", exported)
        calls = session.get.call_args_list
        self.assertEqual(BASE_URL + PROVIDER_PATH + "/data", calls[1].args[0])
        self.assertEqual({"ids": "7", "include_proxies": "false"}, calls[1].kwargs["params"])

    def test_legacy_export_payload_is_preserved(self):
        exported = {"accounts": [{"id": 7, "credentials": {"access_token": "test-token"}}]}
        manager, session = self.manager([response(200, envelope(exported))])
        self.assertIs(exported, manager.export_accounts(SERVER, ["7"]))
        self.assertEqual(1, session.get.call_count)

    def test_invalid_provider_exports_fail_closed(self):
        for data in ({}, {"providers": "invalid"}, {"accounts": "invalid", "providers": []}, None):
            with self.subTest(data=data):
                manager, _ = self.manager([response(200, envelope(data))])
                with self.assertRaises(Sub2APISessionError):
                    manager.export_accounts(SERVER, ["7"])

    def test_provider_authorization_errors_keep_existing_session_and_step_up_rules(self):
        for status, code in ((401, "SESSION_EXPIRED"), (403, "STEP_UP_INVALID")):
            with self.subTest(status=status):
                manager, session = self.manager([response(404), response(status)])
                with self.assertRaises(Sub2APISessionError) as ctx:
                    manager.export_accounts(SERVER, ["7"])
                self.assertEqual(code, ctx.exception.code)
                self.assertEqual(2, session.get.call_count)
                self.assertEqual(status == 403, SERVER["id"] in manager._states)

    def test_api_key_export_stays_forbidden(self):
        with patch.object(sub2api_service, "sub2api_session_manager") as manager:
            with self.assertRaises(Sub2APISessionError) as ctx:
                sub2api_service._fetch_access_tokens_for_accounts({**SERVER, "api_key": "test-key"}, ["7"])
            self.assertEqual("API_KEY_EXPORT_FORBIDDEN", ctx.exception.code)
            manager.export_accounts.assert_not_called()

    def test_both_paths_missing_report_failure_without_more_retries(self):
        manager, session = self.manager([response(404), response(404)])
        with self.assertRaises(Sub2APISessionError) as ctx:
            manager.authorized_get(SERVER, ACCOUNT_PATH)
        self.assertEqual("UPSTREAM_ERROR", ctx.exception.code)
        self.assertEqual(502, ctx.exception.status_code)
        self.assertEqual(2, session.get.call_count)


if __name__ == "__main__":
    unittest.main()
