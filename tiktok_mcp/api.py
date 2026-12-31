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
# TikTok's error codes are plain words; anything else in that field stays out of the message.
CODE = r"[a-z_]{1,64}"


# Where an operation without a result stopped.
INIT_REFUSED = "init_refused"
TRANSFER_FAILED = "transfer_failed"
UNKNOWN = "unknown"


class Refused(ToolError):
    """TikTok answered the call with an error, so nothing was accepted."""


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
            # How far an unfinished operation went. Its own table: `operations` keeps its columns,
            # so a ledger works with this version and the one before it.
            db.execute("""
            CREATE TABLE IF NOT EXISTS traces(
              id TEXT PRIMARY KEY, stage TEXT, cause TEXT, publish_id TEXT, updated TEXT)""")

    def db(self):
        return sqlite3.connect(self.path, timeout=10)

    def accepted(self, operation, publish_id):
        """TikTok accepted the init: its id is kept before any byte is sent."""
        with self.db() as db:
            db.execute(
                "INSERT INTO traces VALUES(?,NULL,NULL,?,?)", (str(operation), publish_id, now())
            )

    def failed(self, operation, stage, cause):
        with self.db() as db:
            db.execute(
                "INSERT INTO traces VALUES(?,?,?,NULL,?) ON CONFLICT(id) DO UPDATE SET "
                "stage=excluded.stage, cause=excluded.cause, updated=excluded.updated",
                (str(operation), stage, cause, now()),
            )

    def recent(self, account, hours=24):
        """Operations that may have reached TikTok; a refused init spent no draft."""
        since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        with self.db() as db:
            return db.execute(
                "SELECT COUNT(*) FROM operations o LEFT JOIN traces t ON t.id=o.id "
                "WHERE account=? AND created>? AND stage IS NOT ?",
                (account, since, INIT_REFUSED),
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
            raise ToolError("TikTok transport failure") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if response.is_success and code in (None, "ok"):
            return body.get("data") or {}
        reason = " " + code if isinstance(code, str) and re.fullmatch(CODE, code) else ""
        message = f"TikTok HTTP {response.status_code}{reason}"
        # A gateway's 5xx without TikTok's envelope, or an error that still names a publish_id,
        # does not say that nothing was accepted.
        answered = code not in (None, "ok") or response.is_client_error
        data = body.get("data") if isinstance(body, dict) else None
        if answered and not (isinstance(data, dict) and data.get("publish_id")):
            raise Refused(message)
        raise ToolError(message)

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
