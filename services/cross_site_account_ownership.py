"""只读对站身份快照；账号归属不能依赖会轮换的凭据，也不能改写用户状态。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from threading import Lock

OWNERSHIP_FIELDS = (
    "cross_site_duplicate", "account_owner_site", "cross_site_blocked", "cross_site_check", "cross_site_reason",
)
MAX_PEER_BYTES = 32 * 1024 * 1024
MAX_PEER_RECORDS = 10000


def _text(value, limit=256):
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        return ""
    return value.strip().casefold()


def _claims(token):
    if not isinstance(token, str) or len(token) > 32768:
        return {}
    try:
        encoded = token.split(".")[1]
        value = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        return value if isinstance(value, dict) else {}
    except (ValueError, IndexError, UnicodeError):
        return {}


def _identity(record):
    claims = _claims(record.get("access_token") or record.get("accessToken"))
    auth = claims.get("https://api.openai.com/auth")
    auth = auth if isinstance(auth, dict) else {}
    profile = claims.get("https://api.openai.com/profile")
    profile = profile if isinstance(profile, dict) else {}
    provider = "adobe" if record.get("source_type") == "adobe" else "openai"
    user = _text(auth.get("chatgpt_user_id") or record.get("chatgpt_user_id") or record.get("user_id"))
    workspace = _text(auth.get("chatgpt_account_id") or record.get("chatgpt_account_id") or record.get("account_id"))
    email = _text(record.get("email") or claims.get("email") or profile.get("email"), 320)
    if "@" not in email:
        email = ""
    if provider == "adobe":
        workspace = "adobe"
    return provider, user, workspace, email


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


class CrossSiteAccountOwnership:
    def __init__(self):
        role = os.getenv("CHATGPT2API_SITE_ROLE", "").strip().lower()
        if role not in {"", "main", "test"}:
            raise ValueError("CHATGPT2API_SITE_ROLE must be main or test")
        self.role = role
        raw = os.getenv("CHATGPT2API_PEER_ACCOUNTS_FILE", "")
        self.path = Path(raw) if raw and len(raw) <= 4096 and Path(raw).is_absolute() else None
        self._lock = Lock()
        self._signature = object()
        self._strong = frozenset()
        self._emails = {}
        self._status = "disabled" if not role else "unavailable"

    def _refresh_locked(self):
        if not self.role:
            return
        try:
            if self.path is None:
                raise OSError("peer path missing")
            stat = self.path.stat()
            signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            if signature == self._signature:
                return
            if stat.st_size > MAX_PEER_BYTES:
                raise ValueError("peer snapshot too large")
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_PEER_BYTES + 1)
            if len(raw) > MAX_PEER_BYTES:
                raise ValueError("peer snapshot too large")
            rows = json.loads(raw)
            if not isinstance(rows, list) or len(rows) > MAX_PEER_RECORDS or any(not isinstance(r, dict) for r in rows):
                raise ValueError("invalid peer snapshot")
            strong, emails = set(), {}
            for row in rows:
                provider, user, workspace, email = _identity(row)
                if not workspace or not (user or email):
                    raise ValueError("peer account identity is incomplete")
                user_key = _digest(provider, workspace, user) if user else ""
                if user_key:
                    strong.add(user_key)
                if email:
                    emails.setdefault(_digest(provider, workspace, email), set()).add(user_key)
            # 只保留身份摘要，不在缓存或管理响应中保留对站凭据与账号正文。
            self._strong = frozenset(strong)
            self._emails = {key: frozenset(users) for key, users in emails.items()}
            self._signature = signature
            self._status = "ok"
        except OSError:
            self._signature = object()
            self._status = "unavailable"
        except (ValueError, UnicodeError):
            # 最近快照仅供展示；读取失败时主站停止新分配，不能把故障解释为“无重复”。
            self._status = "unavailable"

    def describe(self, record):
        if not self.role:
            return dict(zip(OWNERSHIP_FIELDS, (False, "standalone", False, "disabled", "")))
        provider, user, workspace, email = _identity(record)
        identity_valid = bool(workspace and (user or email))
        with self._lock:
            self._refresh_locked()
            user_key = _digest(provider, workspace, user) if user and workspace else ""
            duplicate = bool(user_key and user_key in self._strong)
            if not duplicate and email and workspace:
                candidates = self._emails.get(_digest(provider, workspace, email), frozenset())
                # 邮箱只补足缺失的用户身份，不能覆盖两个已知且不同的成员身份。
                duplicate = bool(candidates and (not user_key or "" in candidates or user_key in candidates))
            status = self._status
        blocked = self.role == "main" and (duplicate or status != "ok" or not identity_valid)
        reason = ("peer_unavailable" if status != "ok" else "identity_missing" if not identity_valid
                  else "test_site_priority" if duplicate else "")
        owner = "test" if duplicate or self.role == "test" else "main"
        return dict(zip(OWNERSHIP_FIELDS, (duplicate, owner, blocked, status, reason)))
