"""跨站归属使用合成身份，不访问上游、不修改运行站账号。"""
from __future__ import annotations

import base64
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "isolated-ownership-test-key")

from services import account_service as module
from services.account_service import AccountService


def account(user="shared-user", workspace="workspace-one", *, suffix="one", status="正常", email=None):
    payload = {"exp": 4102444800, "https://api.openai.com/auth": {
        "chatgpt_user_id": user, "chatgpt_account_id": workspace,
    }}
    token = "synthetic." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + "." + suffix
    return {"access_token": token, "refresh_token": "synthetic-refresh-token", "source_type": "codex",
            "user_id": user, "account_id": workspace, "email": email or user + "@example.test",
            "status": status, "type": "Plus", "quota": 10}


class MemoryStorage:
    def __init__(self, rows):
        self.rows = copy.deepcopy(rows)

    def load_accounts(self):
        return copy.deepcopy(self.rows)

    def save_accounts(self, rows):
        self.rows = copy.deepcopy(rows)


class CrossSiteOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.peer = self.root / "peer.json"
        self.peer.write_text("[]")
        self.enterContext(patch.dict(os.environ, {
            "CHATGPT2API_SITE_ROLE": "main", "CHATGPT2API_PEER_ACCOUNTS_FILE": str(self.peer),
        }))
        self.enterContext(patch.object(module, "DATA_DIR", self.root, create=True))

    def service(self, rows, peer):
        self.peer.write_text(json.dumps(peer))
        return AccountService(MemoryStorage(rows))

    def test_manager_marks_duplicate_and_keeps_original_status(self):
        row = account(status="禁用")
        svc = self.service([row], [account(suffix="rotated")])
        public = svc.list_accounts()[0]
        self.assertTrue(public.get("cross_site_duplicate"))
        self.assertEqual("test", public.get("account_owner_site"))
        self.assertTrue(public.get("cross_site_blocked"))
        self.assertEqual("禁用", public["status"])
        self.assertEqual("禁用", svc.storage.rows[0]["status"])

    def test_new_image_and_text_selection_excludes_test_owned_account(self):
        shared, unique = account(), account("main-only")
        svc = self.service([shared, unique], [account(suffix="other")])
        self.assertEqual([unique["access_token"]], svc._list_ready_candidate_tokens())
        with patch.object(svc, "refresh_access_token", side_effect=lambda token, **kw: token):
            self.assertEqual(unique["access_token"], svc.get_text_access_token())

    def test_test_site_keeps_priority_when_its_account_is_limited(self):
        with patch.dict(os.environ, {"CHATGPT2API_SITE_ROLE": "test"}):
            svc = self.service([account(status="限流")], [account(suffix="main")])
        row = svc.list_accounts()[0]
        self.assertTrue(row.get("cross_site_duplicate"))
        self.assertEqual("test", row.get("account_owner_site"))
        self.assertFalse(row.get("cross_site_blocked"))
        self.assertEqual("限流", row["status"])

    def test_same_workspace_different_members_are_not_duplicates(self):
        svc = self.service([account("member-a")], [account("member-b")])
        self.assertFalse(svc.list_accounts()[0].get("cross_site_duplicate", False))
        self.assertEqual(1, len(svc._list_ready_candidate_tokens()))

    def test_same_email_in_different_workspaces_is_not_merged(self):
        svc = self.service([account(workspace="workspace-one")], [account(workspace="workspace-two")])
        self.assertFalse(svc.list_accounts()[0].get("cross_site_duplicate", False))
        self.assertEqual(1, len(svc._list_ready_candidate_tokens()))

    def test_email_and_workspace_can_match_when_stable_user_is_missing(self):
        peer = account(user="", email="shared-user@example.test")
        svc = self.service([account()], [peer])
        self.assertTrue(svc.list_accounts()[0].get("cross_site_duplicate"))

    def test_main_stops_normal_and_limited_background_refresh_candidates(self):
        shared, limited = account(), account("limited-user", status="限流")
        svc = self.service([shared, limited], [account(suffix="test"), account("limited-user")])
        self.assertEqual([], svc.list_normal_tokens())
        self.assertEqual([], svc.list_limited_tokens())

    def test_main_never_rotates_duplicate_refresh_token_even_when_forced(self):
        row = account()
        svc = self.service([row], [account(suffix="test")])
        with patch.object(svc, "_request_access_token_refresh", return_value={"access_token": "new-synthetic"}) as refresh:
            self.assertEqual(row["access_token"], svc.refresh_access_token(row["access_token"], force=True))
        refresh.assert_not_called()

    def test_duplicate_profile_refresh_does_not_contact_upstream(self):
        row = account()
        svc = self.service([row], [account(suffix="test")])
        with patch("services.openai_backend_api.OpenAIBackendAPI", side_effect=AssertionError("duplicate contacted upstream")):
            returned = svc.fetch_remote_info(row["access_token"])
        self.assertEqual(row["access_token"], returned["access_token"])

    def test_unavailable_peer_blocks_new_main_selection(self):
        svc = self.service([account()], [])
        self.peer.write_text("not-json")
        self.assertEqual([], svc._list_ready_candidate_tokens())
        self.assertEqual("", svc.get_text_access_token())
        self.assertTrue(svc.list_accounts()[0].get("cross_site_blocked"))

    def test_atomic_peer_replacement_rechecks_new_duplicate(self):
        svc = self.service([account()], [])
        self.assertEqual(1, len(svc._list_ready_candidate_tokens()))
        replacement = self.peer.with_suffix(".replacement")
        replacement.write_text(json.dumps([account(suffix="new-test-token")]))
        replacement.replace(self.peer)
        self.assertEqual([], svc._list_ready_candidate_tokens())

    def test_existing_task_can_still_acquire_original_account_for_readback(self):
        row = account()
        svc = self.service([row], [account(suffix="test")])
        ref = svc.image_account_ref(row["access_token"])
        acquired = svc.acquire_image_resume_token(ref, wait_timeout_secs=0.1, conversation_id="original-conversation")
        self.assertEqual(row["access_token"], acquired)
        svc.release_image_slot(acquired)

    def test_bulk_refresh_reports_no_refresh_for_test_owned_account(self):
        row = account()
        svc = self.service([row], [account(suffix="test")])
        result = svc.refresh_accounts([row["access_token"]])
        self.assertEqual(0, result["refreshed"])
        self.assertEqual(1, result.get("skipped_cross_site"))

    def test_manual_refresh_and_editable_file_selection_respect_ownership(self):
        from services.account_operations import AccountOperations
        from services import editable_file_task_service as files
        row = account()
        svc = self.service([row], [account(suffix="test")])
        result = AccountOperations(svc).refresh([svc.list_accounts()[0]["account_ref"]])
        self.assertEqual("test_site_priority", result[0]["code"])
        with patch.object(files, "account_service", svc):
            with self.assertRaises(RuntimeError):
                files._editable_access_token()

    def test_missing_and_stale_peer_fail_closed_without_losing_last_identity(self):
        svc = self.service([account()], [account(suffix="test")])
        self.assertTrue(svc.list_accounts()[0]["cross_site_duplicate"])
        self.peer.unlink()
        row = svc.list_accounts()[0]
        self.assertTrue(row["cross_site_duplicate"])
        self.assertTrue(row["cross_site_blocked"])
        self.assertEqual("unavailable", row["cross_site_check"])

    def test_conflicting_member_ids_cannot_be_overridden_by_same_email(self):
        svc = self.service([account("member-a", email="same@example.test")],
                           [account("member-b", email="same@example.test")])
        self.assertFalse(svc.list_accounts()[0]["cross_site_duplicate"])

    def test_scheduling_does_not_serialize_derived_ownership_or_peer_credentials(self):
        row = account()
        row["cross_site_blocked"] = False
        svc = self.service([row], [account(suffix="peer-only-secret")])
        self.assertTrue(svc.list_accounts()[0]["cross_site_blocked"])
        self.assertNotIn("cross_site_blocked", svc.get_account(row["access_token"]))
        self.assertNotIn("peer-only-secret", json.dumps(svc.list_accounts()))

    def test_transient_peer_read_error_recovers_without_file_change(self):
        svc = self.service([account()], [])
        with patch.object(Path, "open", side_effect=OSError("synthetic transient read error")):
            self.assertTrue(svc.list_accounts()[0]["cross_site_blocked"])
        self.assertFalse(svc.list_accounts()[0]["cross_site_blocked"])

    def test_unidentifiable_peer_records_cannot_be_treated_as_no_duplicates(self):
        svc = self.service([account()], [{"access_token": "malformed-synthetic-token"}])
        self.assertTrue(svc.list_accounts()[0]["cross_site_blocked"])
        self.assertEqual([], svc._list_ready_candidate_tokens())

    def test_available_quota_excludes_blocked_without_changing_status_counts(self):
        svc = self.service([account(), account("main-only")], [account(suffix="test")])
        stats = svc.get_stats()
        self.assertEqual(2, stats["total"])
        self.assertEqual(2, stats["active"])
        self.assertEqual(10, stats["total_quota"])
        self.assertEqual(1, stats.get("schedulable_accounts"))
        self.assertEqual(1, stats.get("cross_site_blocked"))

    def test_main_does_not_run_scheduled_cleanup_for_test_owned_account(self):
        from services.image_space_service import ImageSpaceService
        row = {**account(), "image_cleanup_enabled": True, "image_cleanup_next_at": 0}
        svc = self.service([row], [account(suffix="test")])
        client = Mock()
        cleanup = ImageSpaceService(svc, client_factory=client)
        cleanup.run_scheduled(now=2000000000)
        client.assert_not_called()
        self.assertEqual([], cleanup.choices())


if __name__ == "__main__":
    unittest.main()
