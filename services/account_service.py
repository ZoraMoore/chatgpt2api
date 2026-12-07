from __future__ import annotations

import base64
import hashlib
import inspect
import json
import math
import re
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from functools import wraps
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Condition, Lock, Thread, Event, local
from typing import Any
from urllib.parse import urlencode
from weakref import WeakValueDictionary

from services.browser_sentinel import browser_sentinel_enabled, has_web_session, normalize_web_session_token
from services.config import config, DATA_DIR
from services.image_quota import active_image_limit, CHECK_RETRY, ImageQuotaExceeded, resolve_image_reset, resolve_image_cooldown
from services.image_quota_ledger import ImageQuotaLedger
from services.log_service import (
    LOG_TYPE_ACCOUNT,
    log_service,
)
from services.storage.base import StorageBackend
from services.cross_site_account_ownership import CrossSiteAccountOwnership, OWNERSHIP_FIELDS
from utils.helper import anonymize_token


class AccountPreflightUnavailable(RuntimeError):
    """未提交生图的暂时性选号失败，不代表账号图像额度耗尽。"""
    status_code = 503
    before_generation_submit = True

    def to_openai_error(self):
        return {"error": {"message": "图片账号预检暂时不可用，请稍后重试", "type": "service_unavailable",
                          "param": None, "code": "image_account_preflight_unavailable"}}


class AccountPreflightTimeout(AccountPreflightUnavailable, TimeoutError):
    """只携带阶段的预算耗尽信号；不得把锁等待误记成凭据失效。"""
    def __init__(self, stage: str):
        self.preflight_stage = stage
        super().__init__("image account selection deadline exceeded" if stage == "selection_deadline"
                         else f"image account preflight deadline exceeded: {stage}")


def _preflight_budget(method):
    signature = inspect.signature(method)
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        deadline = signature.bind(self, *args, **kwargs).arguments.get("request_deadline")
        if deadline is None:
            return method(self, *args, **kwargs)
        self._preflight_timeout(deadline)
        with self._preflight_scope(deadline):
            return method(self, *args, **kwargs)
    return wrapped


class AccountService:
    """账号池服务，使用 token -> account 的 dict 保存账号。"""

    _NEW_ACCOUNT_INVALID_GRACE_SECONDS = 10 * 60
    _INVALID_CONFIRM_SECONDS = 30
    _ACCESS_TOKEN_REFRESH_SKEW_SECONDS = 24 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_SECONDS = 3 * 24 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_ERROR_BACKOFF_SECONDS = 6 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_BATCH_SIZE = 3
    _TOKEN_REFRESH_ERROR_BACKOFF_SECONDS = 5 * 60
    _OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
    _OAUTH_CLIENT_ID = "app_2SKx67EdpoN0G6j64rFvigXD"
    _OAUTH_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )

    # 刷新进度追踪
    _refresh_progress: dict[str, dict] = {}
    _refresh_progress_lock = Lock()
    # 重新登录进度追踪
    _relogin_progress: dict[str, dict] = {}
    _relogin_progress_lock = Lock()

    def __init__(self, storage_backend: StorageBackend, *, image_ledger: ImageQuotaLedger | None = None):
        self.storage = storage_backend
        self._site_ownership = CrossSiteAccountOwnership()
        self._lock = Lock()
        self._preflight_local = local()
        self._image_slot_wake = Event()
        # 按稳定账号身份串行轮换，避免一个慢刷新占用全号池；等待者保有强引用。
        self._token_refresh_locks: WeakValueDictionary[str, Any] = WeakValueDictionary()
        self._image_slot_condition = Condition(self._lock)
        self._index = 0
        self._image_ledger = image_ledger or ImageQuotaLedger()
        self._image_untracked_slots: dict[str, int] = {}
        self._image_dispatch_sequence = 0
        self._image_last_dispatch: dict[str, int] = {}
        self._image_refresh_times: dict[str, float] = {}
        self.image_limit_wake = Event()
        self._image_refresh_locks: dict[str, Lock] = {}
        self._accounts = self._load_accounts()
        self._image_inflight: dict[str, int] = {}
        self._token_aliases: dict[str, str] = {}
        # 恢复验证属于一次生成，不能被同账号旧请求借用或由迟到结果提前解除。
        self._image_probe_leases: dict[str, tuple[str, str | None]] = {}
        self._cumulative_total = self._load_cumulative_total()
        # 重启也校正旧版本留下的“正常但预算被pending占满”状态，不补额、不改租约。
        reconciled = False
        for account in self._accounts.values():
            budget = self._image_ledger.view(account["management_id"])
            if budget is not None:
                reconciled = self._align_image_budget_status(account, budget) or reconciled
        if reconciled:
            self._save_accounts()

    @contextmanager
    def _preflight_scope(self, deadline):
        previous = getattr(self._preflight_local, "budget", None)
        budget = {"deadline": min(deadline, previous["deadline"]) if previous else deadline,
                  "stats": previous["stats"] if previous else {"global_lock_wait_ms": 0.0}}
        self._preflight_local.budget = budget
        try:
            yield budget
        finally:
            self._preflight_local.budget = previous

    @contextmanager
    def _account_lock(self, deadline=None, *, immediate=False):
        """全局锁同样消耗预检时间；后台维护不设请求期限。"""
        budget = getattr(self._preflight_local, "budget", None)
        if budget:
            deadline = min(deadline, budget["deadline"]) if deadline is not None else budget["deadline"]
        started = time.monotonic()
        if immediate:
            if budget:
                self._preflight_timeout(budget["deadline"], stage="global_lock")
            acquired = self._lock.acquire(blocking=False)
        elif deadline is None:
            acquired = self._lock.acquire()
        else:
            remaining = max(0.0, deadline - started)
            acquired = self._lock.acquire(timeout=remaining) if remaining else False
        if budget:
            budget["stats"]["global_lock_wait_ms"] += max(0.0, time.monotonic()-started)*1000
        if not acquired:
            raise AccountPreflightTimeout("global_lock")
        try:
            if budget:
                self._preflight_timeout(budget["deadline"], stage="global_lock")
            if deadline is not None and not immediate:
                self._preflight_timeout(deadline, stage="global_lock")
            yield
        finally:
            self._lock.release()

    def _get_cumulative_file(self) -> Path:
        from services.config import DATA_DIR
        return DATA_DIR / ".cumulative_total"

    def _load_cumulative_total(self) -> int:
        try:
            f = self._get_cumulative_file()
            if f.exists():
                return int(f.read_text().strip())
        except Exception:
            pass
        return len(self._accounts)

    def _save_cumulative_total(self) -> None:
        try:
            self._get_cumulative_file().write_text(str(self._cumulative_total))
        except Exception:
            pass

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _decode_jwt_payload(token: str) -> dict:
        try:
            payload = str(token or "").split(".")[1]
            payload += "=" * ((4 - len(payload) % 4) % 4)
            import base64
            import json
            data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _parse_time(value: object) -> datetime | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            try:
                parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            except Exception:
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _timestamp_to_iso(value: object) -> str:
        try:
            ts = int(value)
        except (TypeError, ValueError):
            return ""
        tz = timezone(timedelta(hours=8))
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz).isoformat()
        except (OverflowError, OSError, ValueError):
            return ""

    def _load_accounts(self) -> dict[str, dict]:
        accounts = self.storage.load_accounts()
        loaded = {
            normalized["access_token"]: normalized
            for item in accounts
            if (normalized := self._normalize_account(item)) is not None
        }
        for account in loaded.values():
            limit = active_image_limit(account)
            if limit and limit.get("state") in ("probing", "probe_ready"):
                # 进程内验证槽不会跨重启存活；到期后重新开放一次业务验证。
                next_check = max(float(limit.get("next_check_at") or 0), time.time() + CHECK_RETRY) if limit.get("state") == "probing" else 0
                account["image_limit"] = {**limit, "state": "awaiting_check", "next_check_at": next_check}
        if any(self._source_access_only(item) != item for item in accounts if isinstance(item, dict)):
            self.storage.save_accounts(list(loaded.values()))
        return loaded

    def account_ownership(self, account: dict) -> dict:
        policy = getattr(self, "_site_ownership", None)
        if policy is None:
            return {"cross_site_duplicate": False, "account_owner_site": "standalone", "cross_site_blocked": False,
                    "cross_site_check": "disabled", "cross_site_reason": ""}
        return policy.describe(account)

    def account_scheduling_allowed(self, account: dict) -> bool:
        return not self.account_ownership(account)["cross_site_blocked"]

    def _save_accounts(self) -> None:
        self.storage.save_accounts(list(self._accounts.values()))

    @staticmethod
    def _is_image_account_available(account: dict) -> bool:
        if not isinstance(account, dict):
            return False
        if account.get("status") in {"禁用", "异常"}:
            return False
        limit = active_image_limit(account)
        if limit:
            return limit.get("state") == "probe_ready"
        if account.get("status") == "限流":
            return False
        return int(account.get("quota") or 0) > 0

    @classmethod
    def _account_matches_plan_type(cls, account: dict, plan_type: str | None = None) -> bool:
        if not plan_type:
            return True
        normalized_plan = cls._normalize_account_type(plan_type)
        normalized_account = cls._normalize_account_type(account.get("type"))
        if not normalized_plan or not normalized_account:
            return False
        return normalized_plan.lower() == normalized_account.lower()

    @classmethod
    def _account_matches_source_type(cls, account: dict, source_type: str | None = None) -> bool:
        if not source_type:
            return True
        return cls._normalize_source_type(account.get("source_type")) == cls._normalize_source_type(source_type)

    @classmethod
    def _account_matches_any_plan_type(cls, account: dict, plan_types: set[str] | tuple[str, ...] | None = None) -> bool:
        if not plan_types:
            return True
        normalized_account = cls._normalize_account_type(account.get("type"))
        normalized_plans = {
            normalized
            for plan_type in plan_types
            if (normalized := cls._normalize_account_type(plan_type))
        }
        return bool(normalized_account and normalized_account in normalized_plans)

    @staticmethod
    def _normalize_source_type(value: object) -> str:
        return str(value or "web").strip().lower() or "web"

    @staticmethod
    def _normalize_account_type(value: object) -> str | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        key = raw.lower().replace("-", "_").replace(" ", "_")
        compact = key.replace("_", "")
        aliases = {
            "free": "free",
            "plus": "Plus",
            "pro": "Pro",
            "prolite": "ProLite",
            "team": "Team",
            "business": "Team",
            "enterprise": "Enterprise",
        }
        return aliases.get(compact) or aliases.get(key) or raw

    def _search_account_type(self, payload: object) -> str | None:
        if isinstance(payload, dict):
            for key in ("plan_type", "account_plan", "account_type", "subscription_type", "type"):
                plan = self._normalize_account_type(payload.get(key))
                if plan:
                    return plan
            for value in payload.values():
                plan = self._search_account_type(value)
                if plan:
                    return plan
        elif isinstance(payload, list):
            for value in payload:
                plan = self._search_account_type(value)
                if plan:
                    return plan
        return None

    @staticmethod
    def is_sub2api_managed(item: dict | None) -> bool:
        return isinstance(item, dict) and (isinstance(item.get("sub2api"), dict) or item.get("refresh_owner") == "sub2api")

    @classmethod
    def _source_access_only(cls, item: dict) -> dict:
        if not cls.is_sub2api_managed(item):
            return item
        forbidden = {"refresh_token", "refreshtoken", "id_token", "idtoken", "password"}
        def clean(value):
            if isinstance(value, dict):
                return {key: clean(val) for key, val in value.items() if str(key).lower() not in forbidden}
            if isinstance(value, list):
                return [clean(val) for val in value]
            return value
        return {**clean(item), "refresh_owner": "sub2api", "auto_refresh_token": False}

    @staticmethod
    def _sub2api_account_name(metadata: object) -> str:
        if not isinstance(metadata, dict):
            return ""
        name = metadata.get("name")
        return name.strip() if isinstance(name, str) and len(name) <= 1024 else ""

    def _normalize_account(self, item: dict) -> dict | None:
        if not isinstance(item, dict):
            return None
        access_token = item.get("access_token") or item.get("accessToken") or ""
        if not access_token:
            return None
        normalized = dict(self._source_access_only(item))
        for field in OWNERSHIP_FIELDS:
            normalized.pop(field, None)
        normalized.pop("accessToken", None)
        normalized["access_token"] = access_token
        if str(normalized.get("type") or "").strip().lower() == "codex":
            normalized["export_type"] = "codex"
            normalized.pop("type", None)
        normalized["type"] = normalized.get("type") or "free"
        plan = str(normalized["type"]).strip().casefold()
        default_priority = 0 if plan == "self_serve_business_prolite" else 1 if plan in {"edu", "edu_plus", "education"} else 2
        manual = normalized.get("image_priority_mode") == "manual"
        priority = normalized.get("image_priority")
        if not manual or type(priority) is not int or not 0 <= priority <= 1000000:
            priority, manual = default_priority, False
        normalized["image_priority"] = priority
        normalized["image_priority_mode"] = "manual" if manual else "auto"
        normalized["image_quota_cap"] = 1000 if plan == "self_serve_business_prolite" else None
        normalized["status"] = normalized.get("status") or "正常"
        normalized["quota"] = max(0, int(normalized.get("quota") if normalized.get("quota") is not None else 0))
        normalized["email"] = normalized.get("email") or None
        # 原站管理名称与登录邮箱是两类信息，资料刷新和旧账号加载都应保留原站名称。
        source_name = self._sub2api_account_name(normalized.get("sub2api"))
        if source_name:
            normalized["name"] = source_name
        normalized["user_id"] = normalized.get("user_id") or None
        normalized["proxy"] = str(normalized.get("proxy") or "").strip()
        source_type = normalized.get("source_type")
        if not source_type and str(normalized.get("export_type") or "").strip().lower() == "codex":
            source_type = "codex"
        normalized["source_type"] = self._normalize_source_type(source_type)
        limits_progress = normalized.get("limits_progress")
        normalized["limits_progress"] = limits_progress if isinstance(limits_progress, list) else []
        normalized["default_model_slug"] = normalized.get("default_model_slug") or None
        normalized["restore_at"] = normalized.get("restore_at") or None
        normalized["success"] = int(normalized.get("success") or 0)
        normalized["fail"] = int(normalized.get("fail") or 0)
        normalized["invalid_count"] = int(normalized.get("invalid_count") or 0)
        normalized["last_used_at"] = normalized.get("last_used_at")
        normalized["last_invalid_at"] = normalized.get("last_invalid_at") or None
        normalized["last_refresh_error"] = normalized.get("last_refresh_error") or None
        normalized["last_refresh_error_at"] = normalized.get("last_refresh_error_at") or None
        normalized["last_token_refresh_at"] = normalized.get("last_token_refresh_at") or None
        normalized["last_token_refresh_error"] = normalized.get("last_token_refresh_error") or None
        normalized["last_token_refresh_error_at"] = normalized.get("last_token_refresh_error_at") or None
        normalized["created_at"] = normalized.get("created_at") or AccountService._now()
        limit = active_image_limit(normalized)
        if limit:
            normalized["quota"] = 0
            if normalized["status"] not in {"禁用", "异常"}:
                normalized["status"] = "限流"
            normalized["restore_at"] = self._timestamp_to_iso(limit.get("restore_at"))
        management_id = normalized.get("management_id")
        if not isinstance(management_id, str) or not re.fullmatch(r"[a-f0-9]{64}", management_id):
            # 与 token 轮换一起持久化，避免无 JWT 身份的账号换 token 后丢失操作选择。
            normalized["management_id"] = hashlib.sha256(("management:" + access_token).encode()).hexdigest()
        return normalized

    @staticmethod
    def _jwt_exp(access_token: str) -> int:
        try:
            return int(AccountService._decode_jwt_payload(access_token).get("exp") or 0)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _token_expires_in(cls, access_token: str) -> int | None:
        exp = cls._jwt_exp(access_token)
        if exp <= 0:
            return None
        return exp - int(time.time())

    @classmethod
    def account_token_expiry(cls, account: dict) -> int | None:
        """优先相信实际 Token 的 exp；不透明凭据使用导入的明确到期时间。"""
        exp = cls._jwt_exp(str(account.get("access_token") or ""))
        if 0 < exp < 253402300800:
            return exp
        raw = account.get("expires_at") or account.get("expired") or account.get("expiry")
        try:
            value = float(raw)
            if value > 1e12:
                value /= 1000
            if 0 < value < 253402300800:
                return int(value)
        except (ValueError, TypeError, OverflowError):
            pass
        parsed = cls._parse_time(raw)
        return int(parsed.timestamp()) if parsed is not None else None

    @classmethod
    def _token_needs_refresh(cls, access_token: str, *, force: bool = False, account: dict | None = None) -> bool:
        if force:
            return True
        if account is not None and (account.get("auto_refresh_token") is False or account.get("status") == "禁用"):
            return False
        exp = cls.account_token_expiry(account or {"access_token": access_token})
        remaining = exp - int(time.time()) if exp is not None else None
        return remaining is not None and remaining <= cls._ACCESS_TOKEN_REFRESH_SKEW_SECONDS

    @classmethod
    def _token_issued_at(cls, access_token: str) -> datetime | None:
        try:
            iat = int(cls._decode_jwt_payload(access_token).get("iat") or 0)
        except (TypeError, ValueError):
            return None
        if iat <= 0:
            return None
        return datetime.fromtimestamp(iat, tz=timezone.utc)

    @staticmethod
    def _safe_response_text(response: object, limit: int = 300) -> str:
        try:
            return str(getattr(response, "text", "") or "")[:limit]
        except Exception:
            return ""

    def _resolve_access_token_locked(self, access_token: str) -> str:
        token = str(access_token or "").strip()
        seen: set[str] = set()
        while token and token not in self._accounts and token in self._token_aliases and token not in seen:
            seen.add(token)
            token = self._token_aliases.get(token, token)
        return token

    def resolve_access_token(self, access_token: str) -> str:
        if not access_token:
            return ""
        with self._account_lock():
            return self._resolve_access_token_locked(access_token)

    def _get_account_for_token(self, access_token: str) -> tuple[str, dict | None]:
        with self._account_lock():
            resolved = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(resolved)
            return resolved, dict(account) if account else None

    def _record_token_refresh_error(self, access_token: str, event: str, error: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._account_lock():
            resolved = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(resolved)
            if current is None:
                return
            next_item = dict(current)
            next_item["last_token_refresh_error"] = str(error or "refresh token failed")
            next_item["last_token_refresh_error_at"] = now
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[resolved] = account
                self._save_accounts()
        log_service.add(
            LOG_TYPE_ACCOUNT,
            "refresh_token 刷新 access_token 失败",
            {"source": event, "token": anonymize_token(access_token), "error": str(error or "")},
        )

    def _recent_token_refresh_error(self, account: dict) -> bool:
        last_error_at = self._parse_time(account.get("last_token_refresh_error_at"))
        if last_error_at is None:
            return False
        return (datetime.now(timezone.utc) - last_error_at).total_seconds() < self._TOKEN_REFRESH_ERROR_BACKOFF_SECONDS

    def _recent_refresh_token_keepalive_error(self, account: dict, now: datetime) -> bool:
        last_error_at = self._parse_time(account.get("last_token_refresh_error_at"))
        if last_error_at is None:
            return False
        return (now - last_error_at).total_seconds() < self._REFRESH_TOKEN_KEEPALIVE_ERROR_BACKOFF_SECONDS

    def _refresh_token_keepalive_anchor(self, account: dict) -> datetime | None:
        return (
            self._parse_time(account.get("last_token_refresh_at"))
            or self._token_issued_at(str(account.get("access_token") or ""))
            or self._parse_time(account.get("created_at"))
        )

    def _refresh_token_keepalive_due_at(self, account: dict, now: datetime) -> datetime | None:
        if account.get("auto_refresh_token") is False:
            return None
        if not str(account.get("refresh_token") or "").strip():
            return None
        if account.get("status") == "禁用":
            return None
        if self._recent_refresh_token_keepalive_error(account, now):
            return None
        anchor = self._refresh_token_keepalive_anchor(account)
        if anchor is None:
            return now
        due_at = anchor + timedelta(seconds=self._REFRESH_TOKEN_KEEPALIVE_SECONDS)
        return due_at if due_at <= now else None

    @staticmethod
    def _preflight_timeout(request_deadline: float | None, cap: float = 60.0,
                           *, stage: str = "remote_profile") -> float:
        if request_deadline is None:
            return cap
        if type(request_deadline) not in (int, float) or not math.isfinite(request_deadline):
            raise ValueError("invalid account preflight deadline")
        remaining = request_deadline - time.monotonic()
        if remaining <= 0:
            raise AccountPreflightTimeout(stage)
        return min(cap, remaining)

    def _request_access_token_refresh(self, refresh_token: str, account: dict | None = None,
                                      *, request_deadline: float | None = None) -> dict[str, str]:
        if account and not self.account_scheduling_allowed(account):
            raise RuntimeError("account belongs to the test site; refresh blocked")
        from curl_cffi import requests
        from services.proxy_service import proxy_settings

        self._preflight_timeout(request_deadline, stage="token_refresh")
        session = requests.Session(**proxy_settings.build_session_kwargs(account=account, impersonate="chrome110", verify=True))
        try:
            response = session.post(
                self._OAUTH_TOKEN_URL,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": self._OAUTH_USER_AGENT,
                },
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self._oauth_client_id(account or {}),
                },
                timeout=self._preflight_timeout(request_deadline, stage="token_refresh"),
            )
            data = response.json() if response.text else {}
            if response.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
                error = data.get("error") if isinstance(data, dict) else None
                code = error.get("code") if isinstance(error, dict) else error
                code = code if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", code) else "refresh_rejected"
                if "app_session_terminated" in str(data):
                    code = "app_session_terminated"
                raise RuntimeError(f"oauth_refresh_http_{response.status_code}: {code}")
            result = {
                "access_token": str(data.get("access_token") or "").strip(),
                "refresh_token": str(data.get("refresh_token") or refresh_token).strip(),
                "id_token": str(data.get("id_token") or "").strip(),
            }
            self._prepare_account_payload(result)
            expires_in = data.get("expires_in")
            if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and 0 < expires_in <= 366 * 86400:
                result["expires_in"] = expires_in
            return result
        finally:
            session.close()

    @classmethod
    def _oauth_client_id(cls, account: dict) -> str:
        value = account.get("client_id") or cls._OAUTH_CLIENT_ID
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise ValueError("invalid OAuth client_id")
        return value

    def _apply_refreshed_tokens(self, old_access_token: str, token_data: dict, event: str) -> str:
        now = datetime.now(timezone.utc).isoformat()
        with self._image_slot_condition:
            old_token = self._resolve_access_token_locked(old_access_token)
            current = self._accounts.get(old_token)
            if current is None:
                return old_token
            new_token = str(token_data.get("access_token") or old_token).strip()
            if not new_token:
                return old_token

            next_item = dict(current)
            next_item["access_token"] = new_token
            if token_data.get("refresh_token"):
                next_item["refresh_token"] = str(token_data.get("refresh_token") or "").strip()
            if token_data.get("id_token"):
                next_item["id_token"] = str(token_data.get("id_token") or "").strip()
            expires_at = self._jwt_exp(new_token)
            expires_in = token_data.get("expires_in")
            if expires_at > 0:
                next_item["expires_at"] = expires_at
            elif isinstance(expires_in, (int, float)) and 0 < expires_in <= 366 * 86400:
                next_item["expires_at"] = int(time.time() + expires_in)
            next_item["last_token_refresh_at"] = now
            next_item["last_token_refresh_error"] = None
            next_item["last_token_refresh_error_at"] = None
            next_item["invalid_count"] = 0
            next_item["last_invalid_at"] = None
            next_item["last_refresh_error"] = None
            next_item["last_refresh_error_at"] = None

            account = self._normalize_account(next_item)
            if account is None:
                return old_token

            rotated = new_token != old_token
            if rotated:
                self._accounts.pop(old_token, None)
                self._token_aliases[old_token] = new_token
                self._image_untracked_slots[new_token] = self._image_untracked_slots.get(new_token, 0) + self._image_untracked_slots.pop(old_token, 0)
                old_inflight = int(self._image_inflight.pop(old_token, 0))
                if old_inflight:
                    self._image_inflight[new_token] = int(self._image_inflight.get(new_token, 0)) + old_inflight
                lease = self._image_probe_leases.pop(old_token, None)
                if lease:
                    self._image_probe_leases[new_token] = lease
            self._accounts[new_token] = account
            self._save_accounts()
            self._image_slot_condition.notify_all()
            self._image_slot_wake.set()

        log_service.add(
            LOG_TYPE_ACCOUNT,
            "refresh_token 已刷新 access_token",
            {"source": event, "token": anonymize_token(new_token), "rotated": rotated},
        )
        return new_token

    @classmethod
    def _is_firefly_account(cls, account: dict | None) -> bool:
        """Adobe Firefly 账号（source_type=adobe）走 IMS 凭证体系，不能用 OpenAI 的刷新链路。"""
        from services.firefly import SOURCE_TYPE as FIREFLY_SOURCE_TYPE

        return cls._normalize_source_type((account or {}).get("source_type")) == FIREFLY_SOURCE_TYPE

    def _refresh_firefly_access_token(self, access_token: str, account: dict, *, force: bool, event: str) -> str:
        """用 device_token / SSO Cookie 续期 Adobe IMS access_token。

        Firefly 没有 OAuth refresh_token；两种凭证都不可用时保持原 token 不动，
        由 _fetch_firefly_remote_info 负责把账号标记为异常。
        """
        from services.firefly import auth as firefly_auth
        from services.firefly.constants import REFRESH_LEEWAY_SECS

        active_token = str(account.get("access_token") or access_token)
        if not force and not firefly_auth.token_expired(active_token, REFRESH_LEEWAY_SECS):
            return active_token
        if not force and self._recent_token_refresh_error(account):
            return active_token

        device_token = str(account.get("device_token") or "").strip()
        session_cookies = str(account.get("session_cookies") or "").strip()
        client_id = str(account.get("client_id") or "").strip()

        try:
            if device_token:
                # 走完整桥接换回带 firefly_api 的 Web access（并刷新 SSO Cookie）。
                bridged = firefly_auth.bridge_device_to_web_access(
                    device_token,
                    device_id=str(account.get("device_id") or ""),
                    account=account,
                )
                new_token = bridged["access_token"]
                extra_updates = {
                    "device_token": bridged.get("device_token") or device_token,
                    "session_cookies": bridged.get("session_cookies") or session_cookies,
                    "client_id": bridged.get("client_id") or client_id,
                    "scope": bridged.get("scope") or account.get("scope"),
                }
            elif session_cookies:
                new_token = firefly_auth.refresh_with_cookies(
                    session_cookies,
                    client_id=client_id,
                    account=account,
                )
                extra_updates = {}
            else:
                raise RuntimeError("firefly: no device_token or session_cookies for refresh")
        except Exception as exc:
            self._record_token_refresh_error(active_token, event, str(exc))
            return active_token

        rotated_token = self._apply_refreshed_tokens(active_token, {"access_token": new_token}, event)
        updates = {key: value for key, value in extra_updates.items() if value}
        updates["ims_expires_at"] = self._timestamp_to_iso(int(firefly_auth.token_expires_at(rotated_token)))
        self.update_account(rotated_token, updates, quiet=True)
        return rotated_token

    @_preflight_budget
    def refresh_access_token(self, access_token: str, *, force: bool = False, event: str = "refresh_access_token",
                             request_deadline: float | None = None) -> str:
        if not access_token:
            return ""
        self._preflight_timeout(request_deadline, stage="token_refresh_lock")
        with self._account_lock():
            initial_token = self._resolve_access_token_locked(access_token)
            initial = self._accounts.get(initial_token)
            if not initial:
                return access_token
            ref = initial["management_id"]
            initial_revision = (initial_token, initial.get("refresh_token"), initial.get("last_token_refresh_at"))
            refresh_lock = self._token_refresh_locks.get(ref)
            if refresh_lock is None:
                refresh_lock = Lock()
                self._token_refresh_locks[ref] = refresh_lock
        if request_deadline is None:
            refresh_lock.acquire()
        elif not refresh_lock.acquire(timeout=self._preflight_timeout(request_deadline, stage="token_refresh_lock")):
            raise AccountPreflightTimeout("token_refresh_lock")
        try:
            self._preflight_timeout(request_deadline, stage="token_refresh_lock")
            resolved_token, account = self._get_account_for_token(access_token)
            if not account:
                return access_token
            if not self.account_scheduling_allowed(account):
                return str(account.get("access_token") or access_token)
            if account["management_id"] != ref:
                raise RuntimeError("account identity changed during token refresh")
            # 等待期间同账号已经轮换时，强制刷新也必须复用新凭据，避免重复消费refresh_token。
            revision = (resolved_token, account.get("refresh_token"), account.get("last_token_refresh_at"))
            if revision != initial_revision:
                return resolved_token
            if self.is_sub2api_managed(account):
                return str(account.get("access_token") or resolved_token)
            if self._is_firefly_account(account):
                return self._refresh_firefly_access_token(resolved_token, account, force=force, event=event)
            active_token = str(account.get("access_token") or resolved_token or access_token)
            if not self._token_needs_refresh(active_token, force=force, account=account):
                return active_token
            refresh_token = str(account.get("refresh_token") or "").strip()
            if not refresh_token:
                return active_token
            if not force and self._recent_token_refresh_error(account):
                return active_token
            try:
                options = {"request_deadline": request_deadline} if request_deadline is not None else {}
                token_data = self._request_access_token_refresh(refresh_token, account, **options)
            except AccountPreflightTimeout:
                raise
            except Exception as exc:
                # 网络时间预算用完后交回选号逻辑；不再串行查询旧token或启动额外登录。
                self._preflight_timeout(request_deadline, stage="token_refresh")
                error_str = str(exc or "")
                self._record_token_refresh_error(active_token, event, error_str)
                # 如果是 app_session_terminated 错误，尝试密码重新登录
                if "app_session_terminated" in error_str.lower():
                    # 获取账号信息（email, password）
                    email = str(account.get("email") or "").strip()
                    password = str(account.get("password") or "").strip()
                    if email and password:
                        # 创建新线程执行密码重新登录
                        t = Thread(
                            target=self._password_re_login_thread,
                            args=(active_token, email, password, event),
                            daemon=True,
                        )
                        t.start()
                return active_token
            rotated_token = self._apply_refreshed_tokens(active_token, token_data, event)
            # 刷新凭据可能已被上游轮换：即使到期也先落盘，再停止后续资料查询。
            self._preflight_timeout(request_deadline, stage="token_refresh")
            return rotated_token
        finally:
            refresh_lock.release()

    def _password_re_login_thread(self, access_token: str, email: str, password: str, event: str, progress_id: str | None = None) -> None:
        """密码重新登录线程入口"""
        account = self.get_account(access_token)
        if account and not self.account_scheduling_allowed(account):
            if progress_id:
                self.update_relogin_progress(progress_id, access_token, "error", "账号归属测试站，主站不执行重新登录")
            return
        try:
            result = self._login_with_password(email, password)
            if result.get("ok"):
                # 登录成功，更新账号
                new_access_token = result.get("access_token", "")
                new_refresh_token = result.get("refresh_token", "")
                new_id_token = result.get("id_token", "")
                new_expires_at = result.get("expires_at")

                # 构建 token_data 供 _apply_refreshed_tokens 使用
                token_data = {
                    "access_token": new_access_token,
                    "refresh_token": new_refresh_token,
                    "id_token": new_id_token,
                }

                # 使用 _apply_refreshed_tokens 更新账号（处理 token 别名）
                new_token = self._apply_refreshed_tokens(access_token, token_data, f"{event}:password_relogin")

                # 额外更新 source_type 和 status（静默，避免重复日志）
                self.update_account(new_token, {
                    "source_type": result.get("source_type", "password"),
                    "status": "正常",
                }, quiet=True, remote=True)

                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    "更新账号",
                    {
                        "source": event,
                        "old_token": anonymize_token(access_token),
                        "new_token": anonymize_token(new_access_token),
                        "email": email,
                        "status": "成功",
                    },
                )
                if progress_id:
                    self.update_relogin_progress(progress_id, access_token, "成功")
            else:
                # 登录失败
                error_type = result.get("error", "")
                if error_type == "password_verify_failed_403" and isinstance(result.get("detail"), dict):
                    log_service.add(
                        LOG_TYPE_ACCOUNT,
                        "更新账号",
                        {
                            "source": event,
                            "token": anonymize_token(access_token),
                            "email": email,
                            "status": "失败",
                            "error": error_type,
                            "detail": result.get("detail", {}),
                        },
                    )
                    detail_error = result["detail"].get("error", {})
                    if isinstance(detail_error, dict) and detail_error.get("code") == "account_deactivated":
                        # 账号已删除/停用 → 标记为禁用
                        self.update_account(access_token, {"status": "禁用", "quota": 0}, quiet=True)
                        account = self.get_account(access_token) or {}
                        log_service.add(
                            LOG_TYPE_ACCOUNT,
                            "账号已停用-标记禁用",
                            {
                                "source": event,
                                "token": anonymize_token(access_token),
                                "email": email,
                                "detail": result.get("detail", {}),
                            },
                        )
                        if progress_id:
                            self.update_relogin_progress(progress_id, access_token, "禁用")
                    else:
                        # 永久故障：将账号标记为异常（或自动移除）
                        self.remove_invalid_token(access_token, f"{event}:password_relogin_failed", quiet=True)
                        if progress_id:
                            self.update_relogin_progress(progress_id, access_token, "异常", error_type)
                else:
                    log_service.add(
                        LOG_TYPE_ACCOUNT,
                        "更新账号",
                        {
                            "source": event,
                            "token": anonymize_token(access_token),
                            "email": email,
                            "status": "失败",
                            "error": error_type,
                            "detail": result.get("detail", {}),
                        },
                    )
                    # 永久故障：将账号标记为异常（或自动移除）
                    self.remove_invalid_token(access_token, f"{event}:password_relogin_failed", quiet=True)
                    if progress_id:
                        self.update_relogin_progress(progress_id, access_token, "异常", error_type)
        except Exception as exc:
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "更新账号",
                {
                    "source": event,
                    "token": anonymize_token(access_token),
                    "email": email,
                    "status": "异常",
                    "error": str(exc),
                },
            )
            # 将账号标记为异常（或自动移除）
            self.remove_invalid_token(access_token, f"{event}:password_relogin_exception", quiet=True)
            if progress_id:
                self.update_relogin_progress(progress_id, access_token, "异常", str(exc))

    def _login_with_password(self, email: str, password: str) -> dict:
        """通过邮箱+密码登录，返回 {access_token, refresh_token, id_token, ...}"""
        from curl_cffi import requests
        
        # 常量
        auth_base = "https://auth.openai.com"
        platform_oauth_audience = "https://api.openai.com/v1"
        platform_auth0_client = "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9"
        platform_oauth_client_id = self._OAUTH_CLIENT_ID
        platform_oauth_redirect_uri = "https://platform.openai.com/auth/callback"
        user_agent = self._OAUTH_USER_AGENT
        
        # 创建 session
        session_kwargs = {"impersonate": "chrome110", "verify": False}
        proxy = config.get_proxy_settings()
        if proxy:
            session_kwargs["proxy"] = proxy
        session = requests.Session(**session_kwargs)
        
        try:
            device_id = str(uuid.uuid4())
            
            # ─── 方式2: OAuth authorize 流程 ──────────────────────────
            # 使用 Platform Client + PKCE
            
            from utils.pkce import generate_pkce
            code_verifier, code_challenge = generate_pkce()
            
            # ② 发起 OAuth authorize 请求 (使用 Platform Client + PKCE)
            session.cookies.set("oai-did", device_id, domain=".auth.openai.com")
            session.cookies.set("oai-did", device_id, domain="auth.openai.com")
            params = {
                "issuer": auth_base,
                "client_id": platform_oauth_client_id,
                "audience": platform_oauth_audience,
                "redirect_uri": platform_oauth_redirect_uri,
                "device_id": device_id,
                "screen_hint": "login_or_signup",
                "max_age": "0",
                "login_hint": email,
                "scope": "openid profile email offline_access",
                "response_type": "code",
                "response_mode": "query",
                "state": secrets.token_urlsafe(32),
                "nonce": secrets.token_urlsafe(32),
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "auth0Client": platform_auth0_client,
            }
            authorize_url = f"{auth_base}/api/accounts/authorize?{urlencode(params)}"
            resp = session.get(
                authorize_url,
                headers={
                    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "user-agent": user_agent,
                    "sec-ch-ua": '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"',
                    "sec-ch-ua-mobile": "?0",
                    "sec-ch-ua-platform": '"Windows"',
                    "sec-fetch-dest": "document",
                    "sec-fetch-mode": "navigate",
                    "sec-fetch-site": "cross-site",
                    "sec-fetch-user": "?1",
                    "upgrade-insecure-requests": "1",
                    "referer": "https://platform.openai.com/",
                },
                allow_redirects=True,
                timeout=30,
            )
            
            if resp.status_code not in (200, 302):
                return {"ok": False, "error": f"authorize_failed_{resp.status_code}", "detail": {"url": resp.url, "text": resp.text[:500]}}
            
            # 检测最终 URL 是否指向错误页面
            final_url = str(resp.url)
            if "/error" in final_url and "payload=" in final_url:
                from urllib.parse import parse_qs, urlparse
                try:
                    parsed_query = parse_qs(urlparse(final_url).query)
                    error_payload_b64 = parsed_query.get("payload", [""])[0]
                    error_payload_b64 += "=" * ((4 - len(error_payload_b64) % 4) % 4)
                    error_payload = json.loads(base64.b64decode(error_payload_b64))
                    error_code = error_payload.get("errorCode", "")
                    if error_code == "rate_limit_exceeded":
                        return {"ok": False, "error": "rate_limit_exceeded", "detail": error_payload}
                    else:
                        return {"ok": False, "error": f"authorize_error_{error_code}", "detail": error_payload}
                except Exception as e:
                    return {"ok": False, "error": "authorize_redirect_error", "detail": {"url": final_url, "parse_error": str(e)}}
            
            # ③ 提交密码验证
            login_headers = {
                "accept": "application/json",
                "accept-language": "zh-CN,zh;q=0.9",
                "content-type": "application/json",
                "origin": auth_base,
                "priority": "u=1, i",
                "user-agent": user_agent,
                "sec-ch-ua": '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
                "referer": f"{auth_base}/email-verification",
                "oai-device-id": device_id,
            }
            
            # 添加 sentinel token
            try:
                from utils.sentinel import build_sentinel_token
                sentinel_val, oai_sc_val = build_sentinel_token(session, device_id, "password_verify")
                login_headers["openai-sentinel-token"] = sentinel_val
                if oai_sc_val:
                    session.cookies.set("oai-sc", oai_sc_val, domain=".openai.com")
            except Exception:
                pass
            
            login_resp = session.post(
                f"{auth_base}/api/accounts/password/verify",
                headers=login_headers,
                json={"password": password},
                timeout=30,
            )
            
            login_data = {}
            try:
                login_data = login_resp.json() if login_resp.text else {}
            except Exception:
                pass
            
            if login_resp.status_code != 200:
                error_code = login_data.get("error", {}).get("code", "")
                error_msg = login_data.get("error", {}).get("message", "")
                if error_code == "unsupported_country_region_territory":
                    return {"ok": False, "error": "unsupported_country_region_territory", "detail": login_data}
                elif error_code == "invalid_state":
                    return {"ok": False, "error": "invalid_state", "detail": login_data}
                elif "Invalid credentials" in error_msg or "wrong password" in error_msg.lower():
                    return {"ok": False, "error": "invalid_password", "detail": login_data}
                return {"ok": False, "error": f"password_verify_failed_{login_resp.status_code}", "detail": login_data}
            
            # 获取 authorization code
            continue_url = str(login_data.get("continue_url") or "").strip()
            auth_code = ""
            if continue_url:
                from urllib.parse import parse_qs, urlparse
                parsed_params = parse_qs(urlparse(continue_url).query)
                auth_code = str((parsed_params.get("code") or [""])[0]).strip()
            
            # ─── 处理邮箱 OTP 验证 ──────────────────────────
            if not auth_code:
                page_type = ""
                page_info = login_data.get("page")
                if isinstance(page_info, dict):
                    page_type = str(page_info.get("type") or "")
                
                if page_type == "email_otp_verification":
                    # 需要验证码才能登录，直接标记为账号异常
                    return {"ok": False, "error": "need_verification_code", "detail": login_data}
                else:
                    return {"ok": False, "error": "no_auth_code", "detail": login_data}
            
            # ④ 用 code 换 token (使用 Platform Client + code_verifier)
            platform_base = "https://platform.openai.com"
            token_resp = session.post(
                f"{auth_base}/api/accounts/oauth/token",
                headers={
                    "accept": "*/*",
                    "accept-language": "zh-CN,zh;q=0.9",
                    "auth0-client": platform_auth0_client,
                    "cache-control": "no-cache",
                    "content-type": "application/json",
                    "origin": platform_base,
                    "pragma": "no-cache",
                    "priority": "u=1, i",
                    "referer": f"{platform_base}/",
                    "sec-ch-ua": '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"',
                    "sec-ch-ua-mobile": "?0",
                    "sec-ch-ua-platform": '"Windows"',
                    "sec-fetch-dest": "empty",
                    "sec-fetch-mode": "cors",
                    "sec-fetch-site": "same-site",
                    "user-agent": user_agent,
                },
                json={
                    "client_id": platform_oauth_client_id,
                    "code_verifier": code_verifier,
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": platform_oauth_redirect_uri,
                },
                verify=True,
                timeout=60,
            )
            
            token_data = {}
            try:
                token_data = token_resp.json() if token_resp.text else {}
            except Exception:
                pass
            
            if token_resp.status_code != 200 or not token_data.get("access_token"):
                return {"ok": False, "error": "token_exchange_failed", "detail": token_data}
            
            access_token = str(token_data.get("access_token") or "").strip()
            refresh_token = str(token_data.get("refresh_token") or "").strip()
            id_token = str(token_data.get("id_token") or "").strip()
            
            # ⑤ 用 access_token 获取用户信息
            user_info = {}
            try:
                me_resp = session.get(
                    "https://chatgpt.com/backend-api/me",
                    headers={
                        "accept": "application/json",
                        "authorization": f"Bearer {access_token}",
                        "user-agent": user_agent,
                    },
                    timeout=30,
                )
                if me_resp.status_code == 200:
                    user_info = me_resp.json() if me_resp.text else {}
            except Exception:
                pass
            
            # 解析 JWT payload
            jwt_payload = self._decode_jwt_payload(access_token)
            
            email_from_jwt = str(jwt_payload.get("https://api.openai.com/profile", {}).get("email") or "").strip()
            account_id_from_jwt = str(
                jwt_payload.get("https://api.openai.com/auth", {}).get("chatgpt_account_id") or ""
            ).strip()
            
            account_info = user_info.get("account") if isinstance(user_info.get("account"), dict) else {}
            result = {
                "ok": True,
                "email": email_from_jwt or email,
                "account_id": account_id_from_jwt or account_info.get("account_id", ""),
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "expires_at": jwt_payload.get("exp"),
                "source_type": "password",
            }
            
            return result
        
        finally:
            session.close()

    def list_expiring_access_tokens(self) -> list[str]:
        with self._account_lock():
            return [
                token
                for account in self._accounts.values()
                if str(account.get("refresh_token") or "").strip()
                and (token := str(account.get("access_token") or "").strip())
                and self._token_needs_refresh(token, account=account)
                and self.account_scheduling_allowed(account)
            ]

    def list_refresh_token_keepalive_tokens(self) -> list[str]:
        now = datetime.now(timezone.utc)
        due_items: list[tuple[datetime, str]] = []
        with self._account_lock():
            for account in self._accounts.values():
                if not self.account_scheduling_allowed(account):
                    continue
                due_at = self._refresh_token_keepalive_due_at(account, now)
                token = str(account.get("access_token") or "").strip()
                if due_at is not None and token:
                    due_items.append((due_at, token))
        due_items.sort(key=lambda item: item[0])
        return [token for _, token in due_items[: self._REFRESH_TOKEN_KEEPALIVE_BATCH_SIZE]]

    def keepalive_refresh_tokens(self, access_tokens: list[str]) -> dict[str, Any]:
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        selected = [token for token in access_tokens if self.account_scheduling_allowed(self.get_account(token) or {})]
        skipped_cross_site = len(access_tokens) - len(selected)
        access_tokens = selected
        if not access_tokens:
            return {"refreshed": 0, "skipped_cross_site": skipped_cross_site, "errors": [], "items": self.list_accounts()}

        refreshed = 0
        errors = []
        for access_token in access_tokens:
            before = self.resolve_access_token(access_token)
            after = self.refresh_access_token(before, force=True, event="refresh_token_keepalive")
            account = self.get_account(after)
            if account and str(account.get("last_token_refresh_error") or "").strip():
                errors.append({
                    "token": anonymize_token(before),
                    "error": str(account.get("last_token_refresh_error") or "refresh token failed"),
                })
                continue
            if account:
                refreshed += 1

        return {
            "refreshed": refreshed,
            "skipped_cross_site": skipped_cross_site,
            "errors": errors,
            "items": self.list_accounts(),
            "relogined": 0,
        }

    def list_tokens(self) -> list[str]:
        with self._account_lock():
            return list(self._accounts)

    def _observe_image_budget(self, account: dict, *, remaining=None):
        ref = account["management_id"]
        existing = self._image_ledger.view(ref)
        if remaining is None and existing is not None:
            if existing["cap"] != account.get("image_quota_cap"):
                existing = self._image_ledger.set_cap(ref, account.get("image_quota_cap"))
            view = existing
        else:
            snapshot = next((q for q in account.get("limits_progress", [])
                             if isinstance(q, dict) and q.get("feature_name") == "image_gen"), {})
            amount = account.get("quota", 0) if remaining is None else remaining
            if existing is None and active_image_limit(account):
                amount = snapshot.get("remaining", amount)
            amount = amount if type(amount) is int and 0 <= amount <= 10**9 else 0
            reset = resolve_image_cooldown(snapshot, now=time.time())["restore_at"]
            view = self._image_ledger.observe(ref, cap=account.get("image_quota_cap"), remaining=amount, reset_at=reset, authoritative=remaining is not None or amount > 0 or bool(snapshot))
        if account.get("image_quota_cap") == 1000:
            if not view["local_budget"]:
                view = self._image_ledger.enable_local_budget(ref)
            if not active_image_limit(account) and account.get("status") not in {"禁用", "异常", "限流"}:
                # 调度、成功扣减和API展示都用同一余额，避免原始119在后台先耗尽。
                account["quota"] = view["available"] + view["reserved"] + view["uncertain"]
        return view

    def _align_image_budget_status(self, account: dict, budget: dict) -> bool:
        """资料中的正常只证明账号有效，不能覆盖本地不确定消耗导致的预算阻断。"""
        if active_image_limit(account) or account.get("status") in {"禁用", "异常"}:
            return False
        if budget["available"] > 0:
            if account.pop("image_quota_blocked", False):
                # 仅解除本函数登记的本地阻断；真实冷却及人工停用不受影响。
                account["status"] = "正常"
                account["restore_at"] = None
                return True
            return False
        token = account.get("access_token")
        if (account.get("status") != "正常" or budget["reserved"] > 0
                or self._image_inflight.get(token, 0) > 0):
            # 最后一张可能已经预占/提交；暂时没有空闲额度不能撤销它的提交许可。
            return False
        account["status"] = "限流"
        account["image_quota_blocked"] = True
        account["restore_at"] = self._timestamp_to_iso(budget.get("reset_at")) or None
        return True

    def _image_quota_view(self, account: dict) -> dict:
        view = self._observe_image_budget(account)
        untracked = self._image_untracked_slots.get(account.get("access_token"), 0)
        available = max(0, view["available"] - untracked)
        if active_image_limit(account) or account.get("status") in {"禁用", "异常", "限流"}:
            available = 0
        return {**account, "image_quota_cap": account.get("image_quota_cap"),
                "image_quota_used": view["used"], "image_quota_reserved": view["reserved"] + untracked,
                "image_quota_uncertain": view["uncertain"], "image_quota_available": available,
                "image_quota_baseline": view["baseline"],
                "image_quota_reset_at": self._timestamp_to_iso(view["reset_at"]) or None,
                "quota": available}

    def _image_recovery_balance(self, account: dict) -> int:
        """成功验证后的本地周期基线；不是上游真实剩余额度的承诺。"""
        cap = account.get("image_quota_cap")
        if type(cap) is int and cap > 0:
            return cap
        budget = self._observe_image_budget(account)
        values = [1, budget["balance"], account.get("quota"),
                  (account.get("image_limit") or {}).get("recovery_budget")]
        values.extend(row.get("remaining") for row in account.get("limits_progress", [])
                      if isinstance(row, dict) and row.get("feature_name") == "image_gen")
        return max(value for value in values if type(value) is int and 0 < value <= 10**9)

    def _image_probe_settlement(self, account: dict, limit: dict) -> dict:
        if limit.get("source") in {"upstream_http_image_throttle", "upstream_http_conversation_throttle"}:
            return {"recover_throttle": True}
        return {"recovery_balance": self._image_recovery_balance(account)}

    def assert_image_submission_allowed(self, access_token: str, generation_id: str | None = None,
                                        *, continuation_conversation_id: str | None = None) -> None:
        """预检和上传之后再次取得提交许可；冷却生效后不允许旧预占继续开始生成。"""
        with self._image_slot_condition:
            token = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(token)
            if not account or account.get("status") in {"禁用", "异常"}:
                error = RuntimeError("image account disabled or unavailable before submission")
                error.before_generation_submit = True
                raise error
            limit = active_image_limit(account)
            own_probe = limit and limit.get("state") == "probing" and self._image_probe_leases.get(token) == (limit.get("event_id"), generation_id)
            if limit and not own_probe:
                error = ImageQuotaExceeded(limit)
                error.before_generation_submit = True
                raise error
            if not limit and (account.get("status") == "限流" or int(account.get("quota") or 0) <= 0):
                raise RuntimeError("image account quota unavailable before submission")
            if continuation_conversation_id is not None:
                if (not generation_id or not isinstance(continuation_conversation_id, str)
                        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", continuation_conversation_id)):
                    raise ValueError("invalid image continuation identity")
                # 原生成已经提交，只能在同账号同会话继续；绝不放宽submit的一次性门禁。
                self._image_ledger.assert_continuation(generation_id, account["management_id"], continuation_conversation_id)
            elif generation_id:
                self._image_ledger.submit(generation_id)

    def bind_image_generation(self, generation_id: str, conversation_id: str) -> None:
        if generation_id and conversation_id:
            self._image_ledger.bind_conversation(generation_id, conversation_id)

    def complete_image_generation_from_resume(self, access_token: str, conversation_id: str) -> bool:
        with self._image_slot_condition:
            token = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(token)
            limit = active_image_limit(account)
            owns_probe = bool(account and account.get("status") not in {"禁用", "异常"} and limit
                and limit.get("state") in {"awaiting_check", "probe_ready"}
                and limit.get("probe_conversation_id") == conversation_id)
            settlement = self._image_probe_settlement(account, limit) if owns_probe else {}
            if not account or not self._image_ledger.complete_conversation(account["management_id"], conversation_id, **settlement):
                return False
            account["success"] = int(account.get("success") or 0) + 1
            budget = self._image_ledger.view(account["management_id"])
            account["quota"] = budget["available"] + budget["reserved"] + budget["uncertain"]
            if not active_image_limit(account) and account.get("status") not in {"禁用", "异常", "限流"}:
                account["status"] = "正常" if account["quota"] else "限流"
            self._align_image_budget_status(account, budget)
            self._save_accounts()
            self._image_slot_condition.notify_all()
            self._image_slot_wake.set()
            return True

    def _list_ready_candidate_tokens(
            self,
            excluded_tokens: set[str] | None = None,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        excluded = set(excluded_tokens or set())
        # 预检超时前可能已保存轮换凭据；排除旧token也必须排除同账号的新别名。
        excluded.update(self._resolve_access_token_locked(token) for token in tuple(excluded))
        tokens = [
            token
            for item in self._accounts.values()
            if (token := item.get("access_token") or "") and token not in excluded
               and self._is_image_account_available(item)
               and self._account_matches_plan_type(item, plan_type)
               and self._account_matches_any_plan_type(item, plan_types)
               and self._account_matches_source_type(item, source_type)
               and (active_image_limit(item) or self._image_quota_view(item)["image_quota_available"] > 0)
            and self.account_scheduling_allowed(item)
        ]
        return tokens

    def _list_available_candidate_tokens(
            self,
            excluded_tokens: set[str] | None = None,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        max_concurrency = max(1, int(config.image_account_concurrency or 1))
        return [
            token
            for token in self._list_ready_candidate_tokens(excluded_tokens, plan_type, source_type, plan_types)
            if int(self._image_inflight.get(token, 0)) < (1 if active_image_limit(self._accounts[token]) else max_concurrency)
        ]

    def _acquire_next_candidate_token(
            self,
            excluded_tokens: set[str] | None = None,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            generation_id: str | None = None,
            wait_timeout_secs: float = 15.0,
    ) -> str:
        if type(wait_timeout_secs) not in (int, float) or not math.isfinite(wait_timeout_secs) or wait_timeout_secs < 0:
            raise ValueError("invalid image account wait timeout")
        deadline = time.monotonic() + wait_timeout_secs
        while True:
            with self._account_lock(deadline, immediate=wait_timeout_secs == 0):
                ready = self._list_ready_candidate_tokens(excluded_tokens, plan_type, source_type, plan_types)
                if wait_timeout_secs > 0:
                    self._preflight_timeout(deadline, stage="candidate_scan")
                if not ready:
                    raise RuntimeError(
                        f"no available {plan_type or source_type or ''} image quota".replace("  ", " ").strip()
                        if plan_type or source_type else "no available image quota"
                    )
                # 本次锁内已完成可用额度筛选，避免同一轮反复扫全池/查询账本。
                concurrency = max(1, int(config.image_account_concurrency or 1))
                tokens = [t for t in ready if self._image_inflight.get(t, 0) <
                          (1 if active_image_limit(self._accounts[t]) else concurrency)]
                if tokens:
                    best = min(self._accounts[t]["image_priority"] for t in tokens)
                    tokens = [t for t in tokens if self._accounts[t]["image_priority"] == best]
                    if browser_sentinel_enabled() and source_type != "codex":
                        complete = [t for t in tokens if has_web_session(self._accounts[t])]
                        tokens = complete or tokens
                    access_token = min(tokens, key=lambda t:self._image_last_dispatch.get(self._accounts[t]["management_id"], 0))
                    if wait_timeout_secs > 0:
                        self._preflight_timeout(deadline, stage="candidate_reservation")
                    self._image_dispatch_sequence += 1
                    self._image_last_dispatch[self._accounts[access_token]["management_id"]] = self._image_dispatch_sequence
                    current = self._accounts[access_token]
                    limit = active_image_limit(current)
                    if limit:
                        if not generation_id:
                            raise RuntimeError("image recovery validation requires generation identity")
                        self._accounts[access_token] = self._normalize_account({**current,
                            "image_limit": {**limit, "state": "probing", "probe_conversation_id": ""}})
                        try:
                            self._save_accounts()
                        except Exception:
                            self._accounts[access_token] = current
                            raise
                        self._image_probe_leases[access_token] = (str(limit.get("event_id") or ""), generation_id)
                    if generation_id:
                        try:
                            self._observe_image_budget(current)
                            if wait_timeout_secs > 0:
                                self._preflight_timeout(deadline, stage="candidate_reservation")
                            reserved = self._image_ledger.reserve(current["management_id"], generation_id,
                                                                 allow_unavailable=bool(limit))
                            if not reserved:
                                raise RuntimeError("image quota reservation unavailable")
                        except Exception:
                            if limit:
                                self._accounts[access_token] = current
                                self._image_probe_leases.pop(access_token, None)
                                self._save_accounts()
                            raise
                    else:
                        self._image_untracked_slots[access_token] = self._image_untracked_slots.get(access_token, 0) + 1
                    self._image_inflight[access_token] = int(self._image_inflight.get(access_token, 0)) + 1
                    return access_token
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AccountPreflightTimeout("candidate_queue")
                self._image_slot_wake.clear()
            # Condition.wait 会无期限重新取得全局锁；显式释放后按剩余预算重入。
            self._image_slot_wake.wait(timeout=min(remaining, 1.0))

    def release_image_slot(self, access_token: str, *, generation_id: str | None = None, resume: bool = False) -> None:
        if not access_token:
            return
        with self._image_slot_condition:
            access_token = self._resolve_access_token_locked(access_token)
            if generation_id:
                self._image_ledger.finish(generation_id, success=False)
            elif not resume:
                self._image_untracked_slots[access_token] = max(0, self._image_untracked_slots.get(access_token, 0)-1)
            current_inflight = int(self._image_inflight.get(access_token, 0))
            if current_inflight <= 1:
                self._image_inflight.pop(access_token, None)
            else:
                self._image_inflight[access_token] = current_inflight - 1
            lease = self._image_probe_leases.get(access_token)
            if not resume and lease and lease[1] == generation_id:
                self._image_probe_leases.pop(access_token, None)
                current = self._accounts.get(access_token)
                limit = active_image_limit(current)
                if limit and limit.get("state") == "probing" and lease[0] == limit.get("event_id"):
                    self._accounts[access_token] = self._normalize_account({**current, "image_limit": {
                        **limit, "state": "awaiting_check", "next_check_at": time.time() + CHECK_RETRY}})
                    self._save_accounts()
            self._image_slot_condition.notify_all()
            self._image_slot_wake.set()

    @classmethod
    def _image_account_ref_from_record(cls, account: dict) -> str:
        token = str(account.get("access_token") or "")
        claims = cls._decode_jwt_payload(token)
        auth = claims.get("https://api.openai.com/auth")
        auth = auth if isinstance(auth, dict) else {}
        identity = [
            str(account.get("user_id") or auth.get("chatgpt_user_id") or account.get("email") or ""),
            str(auth.get("chatgpt_account_id") or account.get("account_id") or ""),
            str(account.get("source_type") or "web"),
        ]
        # 持久化不可逆账号引用，不把凭据复制到任务文件；稳定身份可跨 token rotation。
        source = json.dumps(identity, separators=(",", ":")) if identity[0] else token
        return hashlib.sha256(source.encode()).hexdigest() if source else ""

    def image_account_ref(self, access_token: str) -> str:
        account = self.get_account(access_token)
        return self._image_account_ref_from_record(account) if account else ""

    def acquire_image_resume_token(self, account_ref: str, wait_timeout_secs: float = 30.0, *, conversation_id: str = "") -> str:
        if not isinstance(account_ref, str) or not re.fullmatch(r"[0-9a-f]{64}", account_ref):
            raise ValueError("original image account reference is missing or invalid")
        deadline = time.monotonic() + wait_timeout_secs
        with self._image_slot_condition:
            while True:
                matches = [token for token, account in self._accounts.items()
                           if self._image_account_ref_from_record(account) == account_ref
                           and account.get("status") != "禁用"]
                if not matches:
                    raise ValueError("original image account is no longer available")
                for token in matches:
                    limit = active_image_limit(self._accounts[token])
                    if limit:
                        if limit.get("source") == "upstream_http_conversation_throttle":
                            due_at = max(float(limit.get("restore_at") or 0), float(limit.get("next_check_at") or 0))
                            if time.time() < due_at:
                                raise ImageQuotaExceeded(limit)
                            # 到期仅允许读取既有会话；不解除新生图限流，也不要求先生成另一张图验证。
                        elif conversation_id and limit.get("conversation_id") == conversation_id:
                            raise ImageQuotaExceeded(limit)
                    if self._image_inflight.get(token, 0) < max(1, config.image_account_concurrency):
                        self._image_inflight[token] = self._image_inflight.get(token, 0) + 1
                        return token
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("original image account is busy; try resuming later")
                self._image_slot_condition.wait(timeout=min(1.0, remaining))

    def get_available_access_token(self, plan_type=None, source_type=None, plan_types=None, generation_id=None):
        with self._preflight_scope(time.monotonic() + 15.0):
            return self._select_image_account(plan_type, source_type, plan_types, generation_id)

    def _select_image_account(
            self,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            generation_id: str | None = None,
    ) -> str:
        """从候选池中获取一个可用的图片生图 token。

        基于本地缓存做初筛，然后通过 fetch_remote_info 做远程验证（token 有效性、配额等）。
        限制最大尝试次数防止 token rotation 导致无限循环。
        """
        max_attempts = 3  # 预检最多尝试三个账号；不因坏账号队列延长请求数分钟
        selection_started = time.monotonic()
        selection_deadline = self._preflight_local.budget["deadline"]
        attempted_tokens: set[str] = set()
        attempts = 0

        def diagnostic(event, **fields):
            try:
                now = time.monotonic()
                detail = {"event": event, "elapsed_ms": round(max(0.0, now-selection_started)*1000, 2),
                          "remaining_ms": round(max(0.0, selection_deadline-now)*1000, 2),
                          "global_lock_wait_ms": round(self._preflight_local.budget["stats"]["global_lock_wait_ms"], 2), **fields}
                if isinstance(generation_id, str) and 0 < len(generation_id) <= 128:
                    detail["generation_ref"] = hashlib.sha256(generation_id.encode()).hexdigest()[:32]
                # 仅写白名单字段；存储故障不能改变原有调度、释放和异常语义。
                log_service.add(LOG_TYPE_ACCOUNT, "图片账号预检诊断", detail)
            except Exception:
                pass

        for _attempt in range(max_attempts):
            if time.monotonic() >= selection_deadline:
                diagnostic("image_account_selection_exhausted", attempts=attempts, reason="selection_deadline")
                raise AccountPreflightTimeout("selection_deadline")
            try:
                access_token = self._acquire_next_candidate_token(
                    excluded_tokens=attempted_tokens,
                    plan_type=plan_type,
                    source_type=source_type,
                    plan_types=plan_types, generation_id=generation_id, wait_timeout_secs=max(0.0, selection_deadline-time.monotonic()),
                )
            except Exception as exc:
                diagnostic("image_account_selection_exhausted", attempts=attempts,
                           reason="candidate_acquisition_failed", exception_type=type(exc).__name__[:80])
                if attempts and not isinstance(exc, AccountPreflightUnavailable):
                    raise AccountPreflightUnavailable("image account preflight unavailable") from None
                raise
            attempted_tokens.add(access_token)
            attempts += 1
            ref = ""
            stage = "refresh_lock"
            lock_started = time.monotonic()
            lock_wait_ms = remote_ms = 0.0
            remote_started = None
            try:
                self._preflight_timeout(selection_deadline, stage="selection_deadline")
                current = self.get_account(access_token) or {}
                ref = current.get("management_id", "")
                with self._account_lock():
                    refresh_lock = self._image_refresh_locks.setdefault(ref, Lock())
                with self._account_lock():
                    alternatives = self._list_ready_candidate_tokens(attempted_tokens, plan_type, source_type, plan_types)
                remaining_attempts = min(max_attempts-_attempt, 1+len(alternatives))
                now = time.monotonic()
                # 总期限仍为15秒；有备选时为每个预检（含锁等待）保留一份剩余时间。
                # 没有备选时允许唯一账号用完整余量，避免把正常但稍慢的预检提前判失败。
                preflight_deadline = now + max(0.0, selection_deadline-now) / remaining_attempts
                lock_started = time.monotonic()
                self._preflight_timeout(preflight_deadline, stage="refresh_lock")
                if not refresh_lock.acquire(timeout=max(0.0, preflight_deadline-time.monotonic())):
                    raise AccountPreflightTimeout("refresh_lock")
                lock_wait_ms = max(0.0, time.monotonic()-lock_started)*1000
                try:
                    self._preflight_timeout(preflight_deadline, stage="refresh_lock")
                    stage = "remote_profile"
                    fresh = time.monotonic() - self._image_refresh_times.get(ref, float("-inf")) < 60
                    if fresh or self._owns_image_probe(access_token, generation_id):
                        _, current = self._get_account_for_token(access_token)
                        account = dict(current) if current else {}
                    else:
                        remote_started = time.monotonic()
                        account = self.fetch_remote_info(access_token, "get_available_access_token", request_deadline=preflight_deadline)
                        remote_ms = max(0.0, time.monotonic()-remote_started)*1000
                        self._preflight_timeout(preflight_deadline)
                        self._image_refresh_times[ref] = time.monotonic()
                        _, raw_account = self._get_account_for_token(str((account or {}).get("access_token") or access_token))
                        account = dict(raw_account) if raw_account else {}
                    self._preflight_timeout(preflight_deadline)
                finally:
                    refresh_lock.release()
            except Exception as exc:
                if stage == "refresh_lock":
                    lock_wait_ms = max(0.0, time.monotonic()-lock_started)*1000
                elif remote_started is not None:
                    remote_ms = max(0.0, time.monotonic()-remote_started)*1000
                self.release_image_slot(access_token, generation_id=generation_id)
                status = None if isinstance(exc, AccountPreflightUnavailable) else getattr(exc, "status_code", None)
                failure_stage = exc.preflight_stage if isinstance(exc, AccountPreflightTimeout) else stage
                diagnostic("image_account_preflight_failed", attempt=attempts, stage=failure_stage,
                           account_ref=ref if isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{64}", ref) else "",
                           lock_wait_ms=round(lock_wait_ms, 2), remote_ms=round(remote_ms, 2),
                           exception_type=type(exc).__name__[:80],
                           http_status=status if type(status) is int and 100 <= status <= 599 else None)
                continue
            # fetch_remote_info 内部可能因 token rotation 导致 access_token 变化，
            # 把新 token 也加入排除列表，防止重复尝试
            resolved = str((account or {}).get("access_token") or "")
            if resolved and resolved != access_token:
                attempted_tokens.add(resolved)
            try:
                with self._account_lock(deadline=selection_deadline):
                    selected_token = self._resolve_access_token_locked(resolved or access_token)
                    account = self._accounts.get(selected_token) or {}
                    limit = active_image_limit(account)
                    own_probe = bool(limit and limit.get("state") == "probing"
                                     and self._image_probe_leases.get(selected_token) == (limit.get("event_id"), generation_id))
                    eligible = ((self._is_image_account_available(account) or own_probe)
                                and self._account_matches_plan_type(account, plan_type)
                                and self._account_matches_any_plan_type(account, plan_types)
                                and self._account_matches_source_type(account, source_type))
                    # 远程预检或管理员操作可能改变套餐/优先级；只复核尚未提交的分配。
                    # 当前请求已预占最后一张时仍可继续，比较的只是其他账号的空闲容量。
                    alternatives = self._list_available_candidate_tokens(attempted_tokens, plan_type, source_type, plan_types)
                    higher_available = eligible and any(
                        self._accounts[token]["image_priority"] < account["image_priority"] for token in alternatives)
                    deadline_expired = time.monotonic() >= selection_deadline
                    if eligible and not higher_available and not deadline_expired:
                        return selected_token
            except Exception as exc:
                self.release_image_slot(access_token, generation_id=generation_id)
                diagnostic("image_account_selection_exhausted", attempts=attempts,
                           reason="selection_deadline" if isinstance(exc, AccountPreflightTimeout) else "eligibility_error")
                raise
            self.release_image_slot(access_token, generation_id=generation_id)
            diagnostic("image_account_preflight_failed", attempt=attempts, stage="eligibility",
                       account_ref=ref if isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{64}", ref) else "",
                       reason="selection_deadline" if deadline_expired else "higher_priority_available" if higher_available else "eligibility_changed",
                       lock_wait_ms=round(lock_wait_ms, 2), remote_ms=round(remote_ms, 2),
                       exception_type="", http_status=None)
        diagnostic("image_account_selection_exhausted", attempts=attempts, reason="attempts_exhausted")
        raise AccountPreflightUnavailable(f"image account preflight unavailable (tried {attempts} tokens)")

    def get_text_access_token(self, excluded_tokens: set[str] | None = None) -> str:
        excluded = set(excluded_tokens or set())
        with self._account_lock():
            candidates = [
                token
                for account in self._accounts.values()
                if account.get("status") not in {"禁用", "异常"}
                   and (token := account.get("access_token") or "")
                   and token not in excluded
                and self.account_scheduling_allowed(account)
            ]
            if not candidates:
                return ""
            access_token = candidates[self._index % len(candidates)]
            self._index += 1
        return self.refresh_access_token(access_token, event="get_text_access_token") or access_token

    def mark_text_used(self, access_token: str) -> None:
        if not access_token:
            return
        with self._account_lock():
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return
            next_item = dict(current)
            next_item["last_used_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            account = self._normalize_account(next_item)
            if account is None:
                return
            self._accounts[access_token] = account
            self._save_accounts()

    def remove_invalid_token(self, access_token: str, event: str, quiet: bool = False) -> bool:
        if self.is_sub2api_managed(self.get_account(access_token)):
            # 等待源站下发新 AT，不能删除稳定来源绑定和累计统计。
            self.update_account(access_token, {"status": "异常", "quota": 0}, quiet=quiet)
            return False
        if active_image_limit(self.get_account(access_token)):
            # 冷却/到期复查失败属于可恢复限额流程，不能走失效账号自动删除。
            return False
        if not config.auto_remove_invalid_accounts:
            self.update_account(access_token, {"status": "异常", "quota": 0}, quiet=quiet)
            return False
        removed = bool(self.delete_accounts([access_token])["removed"])
        if removed:
            log_service.add(LOG_TYPE_ACCOUNT, "自动移除异常账号",
                            {"source": event, "token": anonymize_token(access_token)})
        elif access_token:
            self.update_account(access_token, {"status": "异常", "quota": 0}, quiet=quiet)
        return removed

    def get_account(self, access_token: str) -> dict | None:
        if not access_token:
            return None
        with self._account_lock():
            access_token = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(access_token)
            return self._image_quota_view(account) if account else None

    def list_accounts(self) -> list[dict]:
        """返回所有账号的副本，并为每个账号附加当前图片在途数 image_inflight。

        image_inflight 为内存态并发计数(账号正在生成、尚未结束的图片数)。号池空闲时
        若某账号该值持续 > 0，说明其并发槽位泄漏、已被静默排除出调度，可借此在 UI 上诊断。
        """
        with self._account_lock():
            result = []
            for item in self._accounts.values():
                account = self._image_quota_view(item)
                token = account.get("access_token") or ""
                account["image_inflight"] = int(self._image_inflight.get(token, 0))
                account["account_ref"] = account["management_id"]
                account["access_token_expires_at"] = self._timestamp_to_iso(self.account_token_expiry(account))
                account["has_refresh_token"] = bool(str(account.get("refresh_token") or "").strip())
                account["auto_refresh_token"] = account.get("auto_refresh_token") is not False
                account["image_cleanup_enabled"] = account.get("image_cleanup_enabled") is True
                limit = active_image_limit(account)
                phase = str(limit.get("state") or "") if limit else ""
                if phase == "cooldown" and time.time() >= float(limit.get("restore_at") or limit.get("next_check_at") or float("inf")):
                    phase = "awaiting_check"
                account["image_limit_state"] = phase
                account["image_limit_reason"] = str(limit.get("reason") or "") if limit else ""
                account["image_limit_restore_at"] = self._timestamp_to_iso(limit.get("restore_at")) if limit else ""
                account["image_limit_occurred_at"] = self._timestamp_to_iso(limit.get("occurred_at")) if limit else ""
                account["image_limit_next_check_at"] = self._timestamp_to_iso(limit.get("next_check_at")) if limit else ""
                account.update(self.account_ownership(account))
                result.append(account)
            return result

    def list_limited_tokens(self) -> list[str]:
        with self._account_lock():
            return [
                token
                for item in self._accounts.values()
                if item.get("status") == "限流"
                   and (token := item.get("access_token") or "")
                and self.account_scheduling_allowed(item)
            ]

    def list_normal_tokens(self) -> list[str]:
        with self._account_lock():
            return [
                token
                for item in self._accounts.values()
                if item.get("status") == "正常"
                   and (token := item.get("access_token") or "")
                and self.account_scheduling_allowed(item)
            ]

    @staticmethod
    def _account_payload_token(item: dict) -> str:
        return str(item.get("access_token") or item.get("accessToken") or "").strip()

    @staticmethod
    def _prepare_account_payload(item: dict) -> dict | None:
        if not isinstance(item, dict):
            return None
        if "credentials" in item:
            if not isinstance(item["credentials"], dict):
                raise ValueError("invalid Sub2API credentials")
            if str(item.get("platform") or "openai").lower() != "openai":
                return None
            credentials = dict(item["credentials"])
            if len(json.dumps(item, ensure_ascii=False)) > 1024 * 1024:
                raise ValueError("account payload is too large")
            metadata = {key: value for key, value in item.items() if key != "credentials"}
            # 来源元数据保留完整，但导入凭据不能顺带授权本地自动删除或改写身份引用。
            local_fields = {key: credentials.pop(key) for key in list(credentials)
                            if key.startswith(("image_cleanup_", "image_limit")) or key in {"management_id", "account_ref", "auto_refresh_token"}}
            if local_fields:
                metadata["credential_local_fields"] = local_fields
            if not (credentials.get("access_token") or credentials.get("accessToken")) and credentials.get("token"):
                credentials["access_token"] = credentials["token"]
            claims = AccountService._decode_jwt_payload(str(credentials.get("access_token") or ""))
            item = {**credentials, "sub2api": metadata, "source_type": "codex",
                    "email": credentials.get("email") or claims.get("email") or metadata.get("name"),
                    "type": credentials.get("plan_type") or credentials.get("account_plan") or "free"}
            source_name = AccountService._sub2api_account_name(metadata)
            if source_name:
                item["name"] = source_name
        for key in ("access_token", "accessToken", "refresh_token", "id_token"):
            value = item.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > 65536
                    or any(ord(char) < 33 or ord(char) > 126 for char in value)):
                raise ValueError(f"invalid {key} format")
        access_token = AccountService._account_payload_token(item)
        if not access_token:
            return None
        payload = dict(item)
        if AccountService.is_sub2api_managed(payload):
            payload.pop("web_session_token", None)
            payload.pop("sessionToken", None)
        payload.pop("accessToken", None)
        payload["access_token"] = access_token
        if "sessionToken" in payload or "web_session_token" in payload:
            payload["web_session_token"] = normalize_web_session_token(
                payload.get("web_session_token") or payload.get("sessionToken"))
            payload.pop("sessionToken", None)
        # CPA/Codex 导出文件里的 `type=codex` 是导出格式，不是号池套餐类型。
        if str(payload.get("type") or "").strip().lower() == "codex":
            payload["export_type"] = "codex"
            payload["source_type"] = "codex"
            payload.pop("type", None)
        if str(payload.get("export_type") or "").strip().lower() == "codex":
            payload["source_type"] = "codex"
        # Adobe 导出件（type=adobe）或带 IMS 凭证的条目一律归入 adobe 分池，
        # 否则会被当成 OpenAI 账号送进 ChatGPT 的刷新链路。
        from services.firefly import SOURCE_TYPE as FIREFLY_SOURCE_TYPE

        is_adobe_payload = (
            str(payload.get("type") or "").strip().lower() == FIREFLY_SOURCE_TYPE
            or str(payload.get("source_type") or "").strip().lower() == FIREFLY_SOURCE_TYPE
            or bool(str(payload.get("device_token") or "").strip())
            or bool(str(payload.get("session_cookies") or "").strip())
        )
        if is_adobe_payload:
            payload["source_type"] = FIREFLY_SOURCE_TYPE
            if str(payload.get("type") or "").strip().lower() == FIREFLY_SOURCE_TYPE:
                # 导出格式里的 type=adobe 是来源标记，不是号池套餐类型。
                payload["type"] = "firefly"
        if payload.get("plan_type") and not payload.get("type"):
            payload["type"] = str(payload.get("plan_type") or "").strip()
        return AccountService._source_access_only(payload)

    @classmethod
    def _import_identity(cls, account: dict) -> tuple[str, str] | None:
        if cls._is_firefly_account(account):
            return None
        claims = cls._decode_jwt_payload(str(account.get("access_token") or ""))
        auth = claims.get("https://api.openai.com/auth") or {}
        if not isinstance(auth, dict):
            auth = {}
        user = str(auth.get("chatgpt_user_id") or account.get("chatgpt_user_id") or account.get("user_id") or account.get("email") or claims.get("email") or "").lower()
        organization = str(auth.get("chatgpt_account_id") or account.get("chatgpt_account_id") or account.get("account_id") or "")
        # 不能仅凭邮箱合并不同工作区；身份不完整时维持按 token 匹配。
        return (user, organization) if user and organization else None

    @staticmethod
    def _sub2api_binding(account: dict) -> tuple[str, str] | None:
        source = account.get("sub2api")
        if not isinstance(source, dict):
            return None
        server_id, account_id = str(source.get("server_id") or ""), str(source.get("id") or "")
        return (server_id, account_id) if server_id and account_id else None

    def add_account_items(self, items: list[dict]) -> dict:
        payloads = [
            payload
            for item in items
            if (payload := self._prepare_account_payload(item)) is not None
        ]
        return self._add_account_payloads(payloads)

    def add_accounts(self, tokens: list[str], source_type: str = "web") -> dict:
        tokens = list(dict.fromkeys(token for token in tokens if token))
        if not tokens:
            return {"added": 0, "skipped": 0, "items": self.list_accounts()}
        return self._add_account_payloads([
            {"access_token": token, "source_type": self._normalize_source_type(source_type)}
            for token in tokens
        ])

    def _add_account_payloads(self, payloads: list[dict]) -> dict:
        deduped: dict[str, dict] = {}
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            access_token = self._account_payload_token(payload)
            if not access_token:
                continue
            current = deduped.get(access_token, {})
            if current and self._sub2api_binding(current) and self._sub2api_binding(payload) and self._sub2api_binding(current) != self._sub2api_binding(payload):
                old_binding, new_binding = self._sub2api_binding(current), self._sub2api_binding(payload)
                if (old_binding[0] != new_binding[0] or self._import_identity(current) != self._import_identity(payload)
                        or self._sub2api_account_name(current.get("sub2api")) != self._sub2api_account_name(payload.get("sub2api"))):
                    raise ValueError("源站多个不同账号共用同一 AT，请在源站去重后同步")
                aliases = sorted(set([old_binding[1], new_binding[1], *current["sub2api"].get("alias_ids", [])]))
                payload = {**payload, "sub2api": {**payload["sub2api"], "id": aliases[0], "alias_ids": aliases}}
            deduped[access_token] = {**current, **payload, "access_token": access_token}

        if not deduped:
            return {"added": 0, "skipped": 0, "items": self.list_accounts()}

        with self._account_lock():
            # 先校验全部来源绑定，避免错误账号身份在部分写入后才被发现。
            for payload in deduped.values():
                binding = self._sub2api_binding(payload)
                if binding:
                    same_token = self._accounts.get(self._account_payload_token(payload))
                    if same_token and self._sub2api_binding(same_token) and self._sub2api_binding(same_token) != binding:
                        previous = self._sub2api_binding(same_token)
                        if previous[0] != binding[0] or previous[1] not in payload.get("sub2api", {}).get("alias_ids", []):
                            raise ValueError("该 AT 已绑定其他源站账号，已停止更新")
                    for existing in self._accounts.values():
                        if self._sub2api_binding(existing) == binding:
                            old_identity, new_identity = self._import_identity(existing), self._import_identity(payload)
                            if old_identity and new_identity and old_identity != new_identity:
                                raise ValueError("源站账号身份与本地绑定不一致，已停止更新")
            added = 0
            skipped = 0
            for access_token, payload in deduped.items():
                current = self._accounts.get(access_token)
                if current is None:
                    identity = self._import_identity(payload)
                    binding = self._sub2api_binding(payload)
                    matches = [(key, value) for key, value in self._accounts.items()
                               if binding is not None and self._sub2api_binding(value) == binding]
                    if not matches:
                        matches = [(key, value) for key, value in self._accounts.items()
                                   if identity is not None and self._import_identity(value) == identity
                                   and (binding is None or self._sub2api_binding(value) is None)]
                    if len(matches) == 1:
                        previous_token, current = matches[0]
                        old_issued = self._token_issued_at(previous_token)
                        incoming_issued = self._token_issued_at(access_token)
                        if old_issued and incoming_issued and incoming_issued < old_issued:
                            self._token_aliases[access_token] = previous_token
                            if binding:
                                # 源站 AT 比本地旧时仍补齐稳定来源绑定，保留更新的本地 AT 和使用统计。
                                self._accounts[previous_token] = self._normalize_account({**current,
                                    "sub2api": payload["sub2api"], "last_source_sync_at": payload.get("last_source_sync_at")})
                            skipped += 1
                            continue
                        self._accounts.pop(previous_token)
                        self._token_aliases[previous_token] = access_token
                        self._image_untracked_slots[access_token] = self._image_untracked_slots.get(access_token, 0) + self._image_untracked_slots.pop(previous_token, 0)
                        inflight = self._image_inflight.pop(previous_token, 0)
                        if inflight:
                            self._image_inflight[access_token] = self._image_inflight.get(access_token, 0) + inflight
                        lease = self._image_probe_leases.pop(previous_token, None)
                        if lease:
                            self._image_probe_leases[access_token] = lease
                if current is None:
                    added += 1
                    self._cumulative_total += 1
                    self._save_cumulative_total()
                    current = {"created_at": self._now()}
                else:
                    skipped += 1
                incoming = {k:v for k,v in payload.items() if k != "management_id" and not k.startswith(("image_priority", "image_quota_"))}
                if self.is_sub2api_managed(incoming):
                    for key in ("management_id", "success", "fail", "proxy", "image_cleanup_enabled", "quota"):
                        if key in current:
                            incoming.pop(key, None)
                    if current.get("access_token") != access_token and current.get("status") == "异常" and current.get("last_invalid_at"):
                        incoming.update(status="正常", invalid_count=0, last_invalid_at=None,
                                        last_refresh_error=None, last_refresh_error_at=None)
                if current.get("image_limit"):
                    incoming.pop("image_limit", None)
                    incoming.pop("image_limit_events", None)
                if current.get("status") == "禁用":
                    incoming["status"] = "禁用"
                # 不完整重导入不能抹掉已经保存的续期凭据。
                for key in ("refresh_token", "id_token", "web_session_token"):
                    if not incoming.get(key):
                        incoming.pop(key, None)
                if not incoming.get("created_at"):
                    incoming.pop("created_at", None)
                account = self._normalize_account(
                    {
                        **current,
                        **incoming,
                        "access_token": access_token,
                        "type": str(incoming.get("type") or current.get("type") or "free"),
                    }
                )
                if account is not None:
                    self._accounts[access_token] = account
            self._save_accounts()
            items = [dict(item) for item in self._accounts.values()]
            log_service.add(LOG_TYPE_ACCOUNT, f"新增 {added} 个账号，跳过 {skipped} 个",
                            {"added": added, "skipped": skipped})
        return {"added": added, "skipped": skipped, "items": items}

    def delete_accounts(self, tokens: list[str]) -> dict:
        target_set = set(token for token in tokens if token)
        if not target_set:
            return {"removed": 0, "items": self.list_accounts()}
        with self._account_lock():
            target_set = {self._resolve_access_token_locked(token) for token in target_set if token}
            removed = sum(self._accounts.pop(token, None) is not None for token in target_set)
            for token in target_set:
                self._image_inflight.pop(token, None)
            self._token_aliases = {
                old: new
                for old, new in self._token_aliases.items()
                if old not in target_set and new not in target_set
            }
            if removed:
                if self._accounts:
                    self._index %= len(self._accounts)
                else:
                    self._index = 0
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, f"删除 {removed} 个账号", {"removed": removed})
            items = [dict(item) for item in self._accounts.values()]
        return {"removed": removed, "items": items}

    def update_account(self, access_token: str, updates: dict, quiet: bool = False, *, remote: bool = False) -> dict | None:
        updates = dict(updates)
        if remote:
            updates = {k:v for k,v in updates.items() if not k.startswith(("image_priority", "image_quota_")) and k not in {"image_limit", "image_limit_events"}}
        else:
            if "image_priority" in updates:
                value = updates["image_priority"]
                if type(value) is not int or not 0 <= value <= 1000000:
                    raise ValueError("生图优先级必须是0到1000000的整数")
                updates.setdefault("image_priority_mode", "manual")
            if "image_priority_mode" in updates and updates["image_priority_mode"] not in ("auto", "manual"):
                raise ValueError("无效的生图优先级模式")
        if not access_token:
            return None
        with self._account_lock():
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return None
            if remote and current.get("status") == "禁用":
                updates = {**updates, "status": "禁用"}
            account = self._normalize_account({**current, **updates, "access_token": access_token})
            if account is None:
                return None
            limit = active_image_limit(account)
            probe = self._image_probe_leases.get(access_token)
            if (limit and limit.get("state") == "probing"
                    and not (probe and probe[0] == limit.get("event_id"))
                    and not self._image_inflight.get(access_token, 0)):
                # 历史异常结算可能已经释放验证槽却遗留probing；资料恢复不能让它永久卡住。
                # 这里只修复无owner且无在途的验证，仍保留异常/禁用与再次验证前的退避。
                account["image_limit"] = {**limit, "state": "awaiting_check",
                    "next_check_at": max(float(limit.get("next_check_at") or 0), time.time()+CHECK_RETRY)}
            if account.get("status") == "限流" and config.auto_remove_rate_limited_accounts and not account.get("image_limit") and not self.is_sub2api_managed(account):
                self._accounts.pop(access_token, None)
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, "自动移除限流账号", {"token": anonymize_token(access_token)})
                return None
            if not active_image_limit(account):
                budget = self._observe_image_budget(account, remaining=int(account.get("quota") or 0) if "quota" in updates or "limits_progress" in updates else None)
                account["quota"] = budget["available"] + budget["reserved"] + budget["uncertain"]
                self._align_image_budget_status(account, budget)
            self._accounts[access_token] = account
            self._save_accounts()
            if not quiet:
                log_service.add(LOG_TYPE_ACCOUNT, "更新账号",
                                {"token": anonymize_token(access_token), "status": account.get("status")})
            return self._image_quota_view(account)
        return None

    def _record_refresh_success(self, access_token: str) -> None:
        with self._account_lock():
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return
            self._image_refresh_times[current["management_id"]] = time.monotonic()
            next_item = dict(current)
            next_item["invalid_count"] = 0
            next_item["last_invalid_at"] = None
            next_item["last_refresh_error"] = None
            next_item["last_refresh_error_at"] = None
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[access_token] = account

    def _should_defer_invalid_token(self, account: dict | None, now: datetime) -> bool:
        if not isinstance(account, dict):
            return False
        created_at = self._parse_time(account.get("created_at"))
        if created_at is not None and (now - created_at).total_seconds() < self._NEW_ACCOUNT_INVALID_GRACE_SECONDS:
            return True
        last_invalid_at = self._parse_time(account.get("last_invalid_at"))
        invalid_count = int(account.get("invalid_count") or 0)
        if invalid_count <= 1:
            return True
        if last_invalid_at is not None and (now - last_invalid_at).total_seconds() < self._INVALID_CONFIRM_SECONDS:
            return True
        return False

    def _record_invalid_token_seen(
        self,
        access_token: str,
        event: str,
        error: str,
        defer_invalid_removal: bool = True,
    ) -> bool:
        now = datetime.now(timezone.utc)
        with self._account_lock():
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return True
            should_defer = defer_invalid_removal and self._should_defer_invalid_token(current, now)
            next_item = dict(current)
            next_item["invalid_count"] = int(next_item.get("invalid_count") or 0) + 1
            next_item["last_invalid_at"] = now.isoformat()
            next_item["last_refresh_error"] = str(error or "invalid access token")
            next_item["last_refresh_error_at"] = now.isoformat()
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[access_token] = account
                self._save_accounts()
            if should_defer:
                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    "暂缓标记异常账号",
                    {"source": event, "token": anonymize_token(access_token), "error": str(error or "")},
                )
                return False
        return True

    def mark_image_result(self, access_token: str, success: bool, *, generation_id: str | None = None, not_consumed: bool = False) -> dict | None:
        if not access_token:
            return None
        with self._image_slot_condition:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            current_limit = active_image_limit(current)
            current_probe = self._image_probe_leases.get(access_token)
            verified_probe = bool(success and current and current.get("status") not in {"禁用", "异常"}
                and current_limit and current_limit.get("state") == "probing"
                and current_probe == (current_limit.get("event_id"), generation_id))
            settlement = self._image_probe_settlement(current, current_limit) if verified_probe else {}
            if generation_id:
                if not self._image_ledger.finish(generation_id, success=success, not_consumed=not_consumed, **settlement):
                    current = self._accounts.get(access_token)
                    return self._image_quota_view(current) if current else None
            else:
                self._image_untracked_slots[access_token] = max(0, self._image_untracked_slots.get(access_token, 0)-1)
            inflight = self._image_inflight.get(access_token, 0)
            if inflight <= 1:
                self._image_inflight.pop(access_token, None)
            else:
                self._image_inflight[access_token] = inflight - 1
            lease = self._image_probe_leases.get(access_token)
            if lease and lease[1] == generation_id:
                self._image_probe_leases.pop(access_token, None)
            else:
                lease = None
            current = self._accounts.get(access_token)
            if current is None:
                self._image_slot_condition.notify_all()
                self._image_slot_wake.set()
                return None
            next_item = dict(current)
            limit = active_image_limit(current)
            own_probe = bool(limit and limit.get("state") == "probing" and lease and lease[0] == limit.get("event_id"))
            # 所有权结算与账号可用性分开：异常/禁用也须结束本轮验证，但不能借成功撤销停用。
            unavailable = current.get("status") in {"禁用", "异常"}
            preserve_status = unavailable or current.get("status") == "限流" and not own_probe
            if own_probe:
                if success and not unavailable:
                    next_item["image_limit"] = {**limit, "state": "normal", "verified_at": time.time()}
                    recovered = self._image_ledger.view(current["management_id"])
                    # 后面通用成功计数还会减一次原始quota，最终再以账本余额对齐。
                    next_item["quota"] = recovered["available"] + recovered["reserved"] + recovered["uncertain"] + 1
                    if next_item.get("status") != "禁用":
                        next_item["status"] = "正常"
                    next_item["restore_at"] = None
                else:
                    next_item["image_limit"] = {**limit, "state": "awaiting_check", "next_check_at": time.time()+CHECK_RETRY}
            next_item["last_used_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if success:
                next_item["success"] = int(next_item.get("success") or 0) + 1
                next_item["quota"] = max(0, int(next_item.get("quota") or 0) - 1)
                if next_item["quota"] == 0 and next_item.get("status") not in {"禁用", "异常"}:
                    next_item["status"] = "限流"
                    next_item["restore_at"] = next_item.get("restore_at") or None
                elif next_item.get("status") == "限流" and not preserve_status:
                    next_item["status"] = "正常"
            else:
                next_item["fail"] = int(next_item.get("fail") or 0) + 1
            account = self._normalize_account(next_item)
            if account is None:
                return None
            if account.get("status") == "限流" and config.auto_remove_rate_limited_accounts and not account.get("image_limit"):
                self._accounts.pop(access_token, None)
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, "自动移除限流账号", {"token": anonymize_token(access_token)})
                self._image_slot_condition.notify_all()
                self._image_slot_wake.set()
                return None
            if generation_id:
                budget = self._image_ledger.view(account["management_id"])
                if budget and not active_image_limit(account):
                    account["quota"] = budget["available"] + budget["reserved"] + budget["uncertain"]
                    if account.get("status") not in {"禁用", "异常"} and not preserve_status:
                        account["status"] = "正常" if (budget["available"] if own_probe else account["quota"]) else "限流"
            else:
                if success:
                    self._image_ledger.consume_untracked(account["management_id"])
                self._observe_image_budget(account, remaining=int(account.get("quota") or 0))
            self._align_image_budget_status(account, self._image_ledger.view(account["management_id"]))
            self._accounts[access_token] = account
            self._save_accounts()
            self._image_slot_condition.notify_all()
            self._image_slot_wake.set()
            return dict(account)
        return None

    def _owns_image_probe(self, access_token: str, generation_id: str | None = None) -> bool:
        with self._account_lock():
            token = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(token)
            limit = active_image_limit(account)
            return bool(account and account.get("status") != "禁用" and limit and limit.get("state") == "probing"
                        and self._image_probe_leases.get(token) == (limit.get("event_id"), generation_id))

    def bind_image_probe_conversation(self, access_token: str, conversation_id: str, *, generation_id: str | None = None) -> bool:
        if not isinstance(conversation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", conversation_id):
            return False
        with self._account_lock():
            token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(token)
            limit = active_image_limit(current)
            if (not limit or limit.get("state") != "probing"
                    or self._image_probe_leases.get(token) != (limit.get("event_id"), generation_id)):
                return False
            self._accounts[token] = {**current, "image_limit": {**limit, "probe_conversation_id": conversation_id}}
            self._save_accounts()
            return True

    def complete_image_probe_from_resume(self, access_token: str, conversation_id: str) -> bool:
        """验证请求超时后仅仅读取原会话的成功产物，也可完成验证；不重复计费或计数。"""
        with self._image_slot_condition:
            token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(token)
            limit = active_image_limit(current)
            if (not limit or current.get("status") in {"禁用", "异常"}
                    or limit.get("state") not in {"awaiting_check", "probe_ready"}
                    or not conversation_id or limit.get("probe_conversation_id") != conversation_id):
                return False
            budget = self._image_ledger.view(current["management_id"])
            quota = budget["available"] + budget["reserved"] + budget["uncertain"]
            status = current["status"] if current.get("status") in {"禁用", "异常"} else "正常" if budget["available"] else "限流"
            self._accounts[token] = self._normalize_account({**current, "quota": quota, "status": status,
                "restore_at": None, "image_limit": {**limit, "state": "normal", "verified_at": time.time()}})
            self._save_accounts()
            self._image_slot_condition.notify_all()
            self._image_slot_wake.set()
            return True

    def mark_image_quota_limit(self, access_token: str, evidence) -> dict:
        record = evidence.record()
        with self._image_slot_condition:
            token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(token)
            if current is None:
                return record
            history = dict(current.get("image_limit_events") or {})
            if record["event_id"] in history:
                return dict(history[record["event_id"]])
            # 同一消息可能同时出现在 SSE 和 tasks 读回中，不能因读取来源不同而延长冷却。
            if record["conversation_id"] and record["message_id"]:
                for previous in history.values():
                    if (previous.get("conversation_id") == record["conversation_id"]
                            and previous.get("message_id") == record["message_id"]):
                        return dict(previous)
            history[record["event_id"]] = dict(record)
            history = dict(list(history.items())[-32:])
            previous = active_image_limit(current)
            if previous and float(previous.get("restore_at") or 0) > float(record.get("restore_at") or 0):
                record = {**record, "restore_at": previous["restore_at"], "time_source": previous.get("time_source", "structured_absolute")}
            next_check = record.get("restore_at") if record.get("restore_at") is not None else record.get("next_check_at") or time.time()+CHECK_RETRY
            limit = {**record, "state": "cooldown", "recovery_budget": self._image_recovery_balance(current),
                     "next_check_at": next_check}
            self._accounts[token] = self._normalize_account({**current, "image_limit": limit, "image_limit_events": history})
            self._save_accounts()
            self._image_slot_condition.notify_all()
            self._image_slot_wake.set()
            self.image_limit_wake.set()
        log_service.add(LOG_TYPE_ACCOUNT, "检测到图像限额，账号进入冷却", {
            "reason": record["reason"], "conversation_id": record["conversation_id"],
            "occurred_at": self._timestamp_to_iso(record["occurred_at"]), "restore_at": self._timestamp_to_iso(record["restore_at"])})
        return record

    def list_due_image_limits(self, now: float | None = None) -> list[str]:
        now = time.time() if now is None else now
        with self._account_lock():
            return [token for token, account in self._accounts.items()
                    if account.get("status") not in {"禁用", "异常"}
                    and (limit := active_image_limit(account))
                    and limit.get("state") in {"cooldown", "awaiting_check"}
                    and max(float(limit.get("restore_at") or 0), float(limit.get("next_check_at") or 0)) <= now]

    def image_limit_check_delay(self) -> float:
        now = time.time()
        with self._account_lock():
            due = [max(float(limit.get("restore_at") or 0), float(limit.get("next_check_at") or 0))
                   for account in self._accounts.values() if account.get("status") not in {"禁用", "异常"}
                   and (limit := active_image_limit(account)) and limit.get("state") in {"cooldown", "awaiting_check"}]
        return max(0.2, min(30.0, min(due)-now)) if due else 30.0

    def _refresh_image_limit(self, access_token: str) -> dict:
        """冷却到期仅开放一次真实业务验证，不查询不可靠的初始化额度。"""
        now = time.time()
        with self._account_lock():
            token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(token)
            limit = active_image_limit(current)
            if (not limit or current.get("status") in {"禁用", "异常"}
                    or limit.get("state") in {"probing", "probe_ready"}
                    or now < float(limit.get("restore_at") or 0)
                    or now < float(limit.get("next_check_at") or 0)):
                return dict(current) if current else {}
            account = self._normalize_account({**current, "image_limit": {
                **limit, "state": "probe_ready", "probe_ready_at": now,
                "next_check_at": 0, "check_error": ""}})
            self._accounts[token] = account
            try:
                self._save_accounts()
            except Exception:
                self._accounts[token] = current
                raise
            self._image_slot_condition.notify_all()
            self._image_slot_wake.set()
            return dict(account)

    def _fetch_firefly_remote_info(
        self,
        access_token: str,
        event: str = "fetch_remote_info",
        defer_invalid_removal: bool = True,
    ) -> dict[str, Any] | None:
        """Adobe 账号的远程校验：续期 → /ims/profile → 回写资料与状态。

        与 OpenAI 账号不同，这里失效只标「异常」不自动删号：device_token / SSO Cookie
        是重新拿回账号的唯一凭证，删掉就无法恢复了。
        """
        from services.firefly import auth as firefly_auth

        active_token = self.refresh_access_token(access_token, event=f"{event}:preflight") or access_token

        def _load(token: str) -> dict:
            _, item = self._get_account_for_token(token)
            return item or {}

        def _profile(token: str) -> dict:
            account = _load(token)
            return firefly_auth.fetch_profile(
                token,
                client_id=str(account.get("client_id") or ""),
                account=account,
            )

        try:
            profile = _profile(active_token)
        except Exception as exc:
            refreshed_token = self.refresh_access_token(
                active_token, force=True, event=f"{event}:invalid_access_token"
            )
            if refreshed_token and refreshed_token != active_token:
                try:
                    profile = _profile(refreshed_token)
                except Exception as retry_exc:
                    if self._record_invalid_token_seen(
                        refreshed_token, event, str(retry_exc), defer_invalid_removal=defer_invalid_removal
                    ):
                        self.update_account(refreshed_token, {"status": "异常"}, quiet=True)
                    raise
                active_token = refreshed_token
            else:
                if self._record_invalid_token_seen(
                    active_token, event, str(exc), defer_invalid_removal=defer_invalid_removal
                ):
                    self.update_account(active_token, {"status": "异常"}, quiet=True)
                raise

        self._record_refresh_success(active_token)

        account = _load(active_token)
        has_scope, scope = firefly_auth.has_generate_scope(active_token)
        # 旧账号的 access_token 可能是 device_token 直接换出的 Android access（仅 creative_sdk），
        # 无法生图。只要还有 device_token / SSO Cookie，就强制重新桥接换出带 firefly_api 的 Web
        # access，实现自愈——用户在号池页点一次刷新即可从「异常」恢复。
        if not has_scope and (
            str(account.get("device_token") or "").strip()
            or str(account.get("session_cookies") or "").strip()
        ):
            rebridged = self.refresh_access_token(active_token, force=True, event=f"{event}:scope_upgrade")
            if rebridged and rebridged != active_token:
                active_token = rebridged
                account = _load(active_token)
                has_scope, scope = firefly_auth.has_generate_scope(active_token)
        updates: dict[str, Any] = {
            "email": str(profile.get("email") or account.get("email") or "") or None,
            "user_id": str(profile.get("userId") or profile.get("authId") or account.get("user_id") or "") or None,
            "type": str(profile.get("account_type") or account.get("type") or "").strip() or "firefly",
            "scope": scope,
            "ims_expires_at": self._timestamp_to_iso(int(firefly_auth.token_expires_at(active_token))),
        }
        if not has_scope:
            # device_token 直接换出的 token 常只有 creative_sdk，生图会 403。
            updates["status"] = "异常"
            updates["last_refresh_error"] = "access_token 缺少 firefly_api / creative_production scope"
            updates["last_refresh_error_at"] = datetime.now(timezone.utc).isoformat()
        elif str(account.get("status") or "") == "异常":
            updates["status"] = "正常"
        return self.update_account(active_token, updates, quiet=True)

    @_preflight_budget
    def fetch_remote_info(
        self,
        access_token: str,
        event: str = "fetch_remote_info",
        defer_invalid_removal: bool = True,
        request_deadline: float | None = None,
    ) -> dict[str, Any] | None:
        if not access_token:
            raise ValueError("access_token is required")
        self._preflight_timeout(request_deadline)

        _, existing_account = self._get_account_for_token(access_token)
        if existing_account and not self.account_scheduling_allowed(existing_account):
            return existing_account
        if existing_account and existing_account.get("status") == "禁用":
            return existing_account
        if self._is_firefly_account(existing_account):
            return self._fetch_firefly_remote_info(access_token, event, defer_invalid_removal)

        options = {"request_deadline": request_deadline} if request_deadline is not None else {}
        active_token = self.refresh_access_token(access_token, event=f"{event}:preflight", **options) or access_token
        self._preflight_timeout(request_deadline)
        if active_image_limit(self.get_account(active_token)):
            return self._refresh_image_limit(active_token)
        try:
            from services.openai_backend_api import InvalidAccessTokenError, OpenAIBackendAPI
            backend = OpenAIBackendAPI(active_token)
            backend._profile_deadline = request_deadline
            try:
                result = backend.get_user_info()
            finally:
                backend.close()
        except InvalidAccessTokenError as exc:
            self._preflight_timeout(request_deadline)
            refreshed_token = self.refresh_access_token(active_token, force=True, event=f"{event}:invalid_access_token", **options)
            self._preflight_timeout(request_deadline)
            if refreshed_token and refreshed_token != active_token:
                try:
                    backend = OpenAIBackendAPI(refreshed_token)
                    backend._profile_deadline = request_deadline
                    try:
                        result = backend.get_user_info()
                    finally:
                        backend.close()
                except InvalidAccessTokenError as retry_exc:
                    if self._record_invalid_token_seen(
                        refreshed_token,
                        event,
                        str(retry_exc),
                        defer_invalid_removal=defer_invalid_removal,
                    ):
                        self.remove_invalid_token(refreshed_token, event)
                    raise
                active_token = refreshed_token
            else:
                if self._record_invalid_token_seen(
                    active_token,
                    event,
                    str(exc),
                    defer_invalid_removal=defer_invalid_removal,
                ):
                    self.remove_invalid_token(active_token, event)
                raise
        self._preflight_timeout(request_deadline)
        self._record_refresh_success(active_token)
        return self.update_account(active_token, result, remote=True)

    # ---- 刷新进度追踪 ----

    def init_refresh_progress(self, progress_id: str, total: int) -> None:
        """初始化刷新进度记录。"""
        with self._refresh_progress_lock:
            self._refresh_progress[progress_id] = {
                "total": total,
                "processed": 0,
                "done": False,
                "error": None,
                "status_counts": {"正常": 0, "限流": 0, "异常": 0, "禁用": 0},
                "total_quota": 0,
            }

    def update_refresh_progress(self, progress_id: str, token: str) -> None:
        """刷新单个账号后，更新进度计数。"""
        account = self.get_account(token)
        status = str(account.get("status") or "正常").strip() if account else "正常"
        quota = max(0, int(account.get("quota") or 0)) if account else 0

        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            if progress is None:
                return
            progress["processed"] += 1
            progress["status_counts"][status] = progress["status_counts"].get(status, 0) + 1
            progress["total_quota"] += quota

    def finish_refresh_progress(self, progress_id: str, result: dict | None = None, error: str | None = None) -> None:
        """标记刷新完成。"""
        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            if progress is None:
                return
            progress["done"] = True
            progress["result"] = result
            if error:
                progress["error"] = error

    def get_refresh_progress(self, progress_id: str) -> dict | None:
        """查询刷新进度。"""
        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            return dict(progress) if progress else None

    def clean_refresh_progress(self, progress_id: str) -> None:
        """清理过期进度记录。"""
        with self._refresh_progress_lock:
            self._refresh_progress.pop(progress_id, None)

    # ---- 重新登录进度追踪 ----

    def init_relogin_progress(self, progress_id: str, total: int) -> None:
        """初始化重新登录进度记录。"""
        with self._relogin_progress_lock:
            self._relogin_progress[progress_id] = {
                "total": total,
                "processed": 0,
                "done": False,
                "error": None,
                "results": [],
            }

    def update_relogin_progress(self, progress_id: str, token: str, status: str, error: str | None = None) -> None:
        """更新单个重新登录进度。当所有账号处理完毕时自动标记完成。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            if progress is None:
                return
            progress["processed"] += 1
            progress["results"].append({
                "token": anonymize_token(token),
                "status": status,
                "error": error,
            })
            if progress["processed"] >= progress["total"]:
                progress["done"] = True

    def finish_relogin_progress(self, progress_id: str, result: dict | None = None, error: str | None = None) -> None:
        """标记重新登录完成。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            if progress is None:
                return
            progress["done"] = True
            progress["result"] = result
            if error:
                progress["error"] = error

    def get_relogin_progress(self, progress_id: str) -> dict | None:
        """查询重新登录进度。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            return dict(progress) if progress else None

    def clean_relogin_progress(self, progress_id: str) -> None:
        """清理过期进度记录。"""
        with self._relogin_progress_lock:
            self._relogin_progress.pop(progress_id, None)

    def refresh_accounts(
        self,
        access_tokens: list[str],
        progress_id: str | None = None,
        defer_invalid_removal: bool = True,
    ) -> dict[str, Any]:
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        selected = [token for token in access_tokens if self.account_scheduling_allowed(self.get_account(token) or {})]
        skipped_cross_site = len(access_tokens) - len(selected)
        access_tokens = selected
        if not access_tokens:
            items = self.list_accounts()
            result = {"refreshed": 0, "skipped_cross_site": skipped_cross_site, "errors": [], "items": items, "relogined": 0}
            if progress_id:
                self.finish_refresh_progress(progress_id, result)
            return result

        refreshed = 0
        errors = []
        max_workers = min(10, len(access_tokens))

        if progress_id:
            self.init_refresh_progress(progress_id, len(access_tokens))

        executor = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures = {
                executor.submit(self.fetch_remote_info, token, "refresh_accounts", defer_invalid_removal): token
                for token in access_tokens
            }
            for future in as_completed(futures):
                token = futures[future]
                try:
                    account = future.result()
                except (KeyboardInterrupt, SystemExit):
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise
                except Exception as exc:
                    error_str = str(exc)
                    # TLS/代理连接错误是网络问题，不计入账号失败
                    from services.protocol.conversation import is_tls_connection_error
                    if not is_tls_connection_error(error_str):
                        errors.append({"token": anonymize_token(token), "error": error_str})
                else:
                    if account is not None:
                        refreshed += 1

                if progress_id:
                    self.update_refresh_progress(progress_id, token)
        except (KeyboardInterrupt, SystemExit):
            if progress_id:
                self.finish_refresh_progress(progress_id, error="cancelled")
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True, cancel_futures=True)

        # 自动重新登录异常账号（仅当配置开启时）
        relogined = 0
        if config.auto_relogin_after_refresh:
            for token in access_tokens:
                account = self.get_account(token)
                if not account:
                    continue
                status = str(account.get("status") or "").strip()
                if status != "异常":
                    continue
                email = str(account.get("email") or "").strip()
                password = str(account.get("password") or "").strip()
                if not email or not password:
                    continue
                t = Thread(
                    target=self._password_re_login_thread,
                    args=(token, email, password, "auto_relogin_after_refresh"),
                    daemon=True,
                )
                t.start()
                relogined += 1

        result = {
            "refreshed": refreshed,
            "skipped_cross_site": skipped_cross_site,
            "errors": errors,
            "items": self.list_accounts(),
            "relogined": relogined,
        }

        if progress_id:
            self.finish_refresh_progress(progress_id, result)

        return result

    def re_login_accounts(self, access_tokens: list[str], progress_id: str | None = None) -> dict[str, Any]:
        """对选中账号执行密码重新登录流程。

        仅对包含 email + password 的账号有效。
        登录成功后自动将状态设为"正常"。
        """
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        if not access_tokens:
            result = {"relogined": 0, "skipped": 0, "errors": [], "items": self.list_accounts()}
            if progress_id:
                self.finish_relogin_progress(progress_id, result)
            return result

        if progress_id:
            self.init_relogin_progress(progress_id, len(access_tokens))

        relogined = 0
        skipped = 0
        errors = []

        for token in access_tokens:
            account = self.get_account(token)
            if not account:
                errors.append({"token": anonymize_token(token), "error": "账号不存在"})
                if progress_id:
                    self.update_relogin_progress(progress_id, token, "跳过", "账号不存在")
                continue

            if not self.account_scheduling_allowed(account):
                skipped += 1
                if progress_id:
                    self.update_relogin_progress(progress_id, token, "跳过", "账号归属测试站，主站不重新登录")
                continue

            email = str(account.get("email") or "").strip()
            password = str(account.get("password") or "").strip()
            if not email or not password:
                skipped += 1
                if progress_id:
                    self.update_relogin_progress(progress_id, token, "跳过", "无邮箱密码")
                continue

            # 在新线程中执行密码重新登录
            t = Thread(
                target=self._password_re_login_thread,
                args=(token, email, password, "manual_relogin", progress_id),
                daemon=True,
            )
            t.start()
            relogined += 1

        result = {
            "relogined": relogined,
            "skipped": skipped,
            "errors": errors,
            "items": self.list_accounts(),
        }
        if progress_id:
            # 如果所有账号都已同步处理完毕（没有启动线程），直接标记完成
            if relogined == 0:
                self.finish_relogin_progress(progress_id, result)
            else:
                # 有线程在运行，等线程结束后再完成
                pass
        return result

    def build_export_items(self, access_tokens: list[str] | None = None) -> list[dict[str, str]]:
        target_tokens = set(token for token in (access_tokens or []) if token)
        with self._account_lock():
            accounts = [
                dict(item)
                for item in self._accounts.values()
                if not target_tokens or str(item.get("access_token") or "") in target_tokens
            ]

        items: list[dict[str, str]] = []
        for account in accounts:
            access_token = str(account.get("access_token") or "").strip()
            if self._is_firefly_account(account):
                # Adobe 账号没有 refresh_token/id_token，导出 IMS 凭证本身
                # （device_token / SSO Cookie 才是重新拿回账号的关键）。
                if not access_token:
                    continue
                firefly_item = {
                    "type": "adobe",
                    "email": str(account.get("email") or "").strip(),
                    "account_id": str(account.get("user_id") or "").strip(),
                    "access_token": access_token,
                    "expired": str(account.get("ims_expires_at") or ""),
                }
                for key in ("device_token", "device_id", "session_cookies", "client_id"):
                    value = str(account.get(key) or "").strip()
                    if value:
                        firefly_item[key] = value
                items.append(firefly_item)
                continue

            refresh_token = str(account.get("refresh_token") or "").strip()
            id_token = str(account.get("id_token") or "").strip()
            if not access_token or not refresh_token or not id_token:
                continue

            access_payload = self._decode_jwt_payload(access_token)
            id_payload = self._decode_jwt_payload(id_token)
            auth_claim = access_payload.get("https://api.openai.com/auth")
            auth_claim = auth_claim if isinstance(auth_claim, dict) else {}
            profile_claim = access_payload.get("https://api.openai.com/profile")
            profile_claim = profile_claim if isinstance(profile_claim, dict) else {}

            email = (
                str(account.get("email") or "").strip()
                or str(profile_claim.get("email") or "").strip()
                or str(id_payload.get("email") or "").strip()
            )
            account_id = (
                str(account.get("account_id") or "").strip()
                or str(auth_claim.get("chatgpt_account_id") or "").strip()
                or str(account.get("user_id") or "").strip()
            )
            item = {
                "type": str(account.get("export_type") or "codex"),
                "email": email,
                "account_id": account_id,
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "expired": self._timestamp_to_iso(access_payload.get("exp")),
                "last_refresh": self._timestamp_to_iso(access_payload.get("iat")),
            }
            password = str(account.get("password") or "").strip()
            if password:
                item["password"] = password
            items.append(item)
        return items

    def get_stats(self) -> dict:
        with self._account_lock():
            items = list(self._accounts.values())
        total = len(items)
        active = sum(1 for a in items if a.get("status") == "正常")
        limited = sum(1 for a in items if a.get("status") == "限流")
        abnormal = sum(1 for a in items if a.get("status") == "异常")
        disabled = sum(1 for a in items if a.get("status") == "禁用")
        ownership = [self.account_ownership(a) for a in items]
        local_active = [a for a, owned in zip(items, ownership) if a.get("status") == "正常" and not owned["cross_site_blocked"]]
        total_quota = sum(max(0, int(a.get("quota") or 0)) for a in local_active)
        total_success = sum(int(a.get("success") or 0) for a in items)
        total_fail = sum(int(a.get("fail") or 0) for a in items)
        by_type = {}
        for a in items:
            t = a.get("type", "unknown")
            by_type[t] = by_type.get(t, 0) + 1
        return {
            "total": total,
            "cumulative_total": self._cumulative_total,
            "active": active,
            "limited": limited,
            "abnormal": abnormal,
            "disabled": disabled,
            "total_quota": total_quota,
            "schedulable_accounts": len(local_active),
            "cross_site_duplicate": sum(o["cross_site_duplicate"] for o in ownership),
            "cross_site_blocked": sum(o["cross_site_blocked"] for o in ownership),
            "total_success": total_success,
            "total_fail": total_fail,
            "by_type": by_type,
        }

    def account_health(self) -> dict:
        stats = self.get_stats()
        return {
            "healthy": stats["active"] > 0,
            "status": "ok" if stats["active"] > 0 else "degraded",
            **stats,
        }


account_service = AccountService(config.get_storage_backend(), image_ledger=ImageQuotaLedger(DATA_DIR / "image_quota.sqlite3"))
