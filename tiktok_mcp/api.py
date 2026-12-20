"""Fixed TikTok destinations and per-account authorization."""

import hashlib
import json
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from mcp.server.fastmcp.exceptions import ToolError

API = "https://open.tiktokapis.com/v2/"
ACCOUNT = r"[A-Za-z0-9_.-]{1,128}"
VIDEO = r"[0-9]{1,32}"
PUBLISH = r"[A-Za-z0-9_.~-]{1,64}"
# Codes TikTok documents for the endpoints this server calls; anything else stays generic.
KNOWN = {
    "access_token_invalid",
    "scope_not_authorized",
    "scope_permission_missed",
    "rate_limit_exceeded",
    "invalid_param",
    "invalid_params",
    "invalid_publish_id",
    "token_not_authorized_for_specified_publish_id",
    "spam_risk_too_many_pending_share",
    "privacy_level_option_mismatch",
    "unaudited_client_can_only_post_to_private_accounts",
    "spam_risk_too_many_posts",
    "spam_risk_user_banned_from_posting",
    "reached_active_user_cap",
    "internal_error",
}


def require(ok, message):
    if not ok:
        raise ToolError(message)


def secret(name):
    try:
        value = Path(os.environ[name + "_FILE"]).read_text().strip()
    except (OSError, KeyError, ValueError):
        raise ToolError("Credential unavailable") from None
    require(value and value.isascii() and not any(c.isspace() for c in value), "Invalid credential")
    return value


def now():
    return datetime.now(UTC).isoformat()


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Ledger:
    """One private SQLite file per deployment. An operation is reserved before any upload."""

    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.execute("""
            CREATE TABLE IF NOT EXISTS operations(
              id TEXT PRIMARY KEY, account TEXT, hash TEXT, result TEXT, created TEXT)""")

    def db(self):
        return sqlite3.connect(self.path, timeout=10)

    def recent(self, account, hours=24):
        since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        with self.db() as db:
            return db.execute(
                "SELECT COUNT(*) FROM operations WHERE account=? AND created>?", (account, since)
            ).fetchone()[0]


class TikTok:
    def __init__(self, ledger, transport=None):
        self.ledger = ledger
        self.transport = transport

    def client(self):
        return httpx.Client(
            transport=self.transport, trust_env=False, follow_redirects=False, timeout=90
        )

    def call(self, path, auth, *, method="POST", params=None, json=None):
        """One Open API call. TikTok can answer HTTP 200 with an error, so the envelope decides."""
        try:
            with self.client() as client:
                response = client.request(
                    method, API + path, params=params, json=json, headers=auth
                )
        except httpx.HTTPError:
            raise ToolError("TikTok transport failure. Reconcile any pending write.") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if response.is_success and code in (None, "ok"):
            return body.get("data") or {}
        reason = " " + code if code in KNOWN else ""
        raise ToolError(f"TikTok HTTP {response.status_code}{reason}")

    def identity(self, account):
        require(
            re.fullmatch(ACCOUNT, account) and account == os.getenv("TT_OPEN_ID"),
            "Account denied",
        )
        auth = {"Authorization": "Bearer " + secret("TT_ACCESS_TOKEN")}
        user = self.call(
            "user/info/",
            auth,
            method="GET",
            params={"fields": "open_id,display_name,username,follower_count,video_count"},
        ).get("user", {})
        require(user.get("open_id") == account, "OAuth account mismatch")
        return auth, user
