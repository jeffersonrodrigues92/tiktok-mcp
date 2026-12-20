"""Write tickets are deposited by a trusted operator, never created through MCP.

The only write is a draft: the video lands in the account's TikTok inbox and the owner posts it in
the app. Nothing here can publish, delete or change a posted video.
"""

import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .api import PUBLISH, digest, now, require
from .reads import READ, Account

MIB = 1024 * 1024
# TikTok: each chunk 5-64 MB, the last up to 128 MB, chunks = floor(size / chunk), 1-1000 chunks.
# 64,000,000 bytes stays inside both readings of "MB".
CHUNK = 64_000_000
MIN_CHUNK = 5 * MIB
MAX_VIDEO = 4 * 1024 * MIB


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Draft(Strict):
    action: Literal["upload_draft"]
    sha256: Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class Ticket(Strict):
    operation: UUID
    account: Account
    revision: Annotated[str, Field(min_length=1, max_length=128)]
    expires_at: AwareDatetime
    request: Draft


def get_ticket(operation, account):
    path = Path(os.environ["TT_APPROVALS"]) / (str(operation) + ".json")
    require(not path.is_symlink() and path.is_file(), "Missing approval")
    try:
        t = Ticket.model_validate_json(path.read_bytes())
    except (ValueError, OSError):
        raise ToolError("Invalid approval") from None
    require(
        t.operation == operation and t.account == account == os.getenv("TT_OPEN_ID"),
        "Approval mismatch",
    )
    require(t.request.action in os.getenv("TT_ACTIONS", "").split(","), "Action disabled")
    return t


def check_expiry(ticket):
    require(ticket.expires_at > datetime.now(UTC), "Approval expired")


def media_file(draft):
    path = Path(os.environ["TT_MEDIA"]) / draft.sha256
    require(not path.is_symlink() and path.is_file(), "Missing approved media")
    with path.open("rb") as src:
        require(
            hashlib.file_digest(src, "sha256").hexdigest() == draft.sha256, "Media digest mismatch"
        )
    require(0 < path.stat().st_size <= MAX_VIDEO, "Invalid media size")
    return path


def chunks(size):
    """(chunk_size, [(first, last), ...]) following TikTok's chunk rules; the last chunk absorbs the rest."""
    chunk = size if size <= CHUNK else CHUNK
    count = size // chunk
    require(1 <= count <= 1000 and (count == 1 or chunk >= MIN_CHUNK), "Invalid media size")
    ranges = [(i * chunk, (i + 1) * chunk - 1) for i in range(count)]
    ranges[-1] = (ranges[-1][0], size - 1)
    return chunk, ranges


def upload_draft(api, auth, draft, path):
    size = path.stat().st_size
    chunk, ranges = chunks(size)
    data = api.call(
        "post/publish/inbox/video/init/",
        auth,
        json={
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": chunk,
                "total_chunk_count": len(ranges),
            }
        },
    )
    publish, url = data.get("publish_id", ""), data.get("upload_url", "")
    parts = urlsplit(url)
    require(
        parts.scheme == "https" and (parts.hostname or "").endswith(".tiktokapis.com") and publish,
        "Unexpected upload destination",
    )
    with path.open("rb") as src, api.client() as client:
        for i, (first, last) in enumerate(ranges):
            src.seek(first)
            body = src.read(last - first + 1)
            try:
                response = client.put(
                    url,
                    content=body,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(len(body)),
                        "Content-Range": f"bytes {first}-{last}/{size}",
                    },
                )
            except httpx.HTTPError:
                raise ToolError("TikTok transport failure. Reconcile any pending write.") from None
            expected = 201 if i == len(ranges) - 1 else 206
            require(response.status_code == expected, f"TikTok upload HTTP {response.status_code}")
    return {"publish_id": publish, "sha256": draft.sha256, "destination": "inbox"}


def receipt(api, operation, account):
    require(account == os.getenv("TT_OPEN_ID"), "Account denied")
    with api.ledger.db() as db:
        row = db.execute(
            "SELECT hash,result FROM operations WHERE id=? AND account=?", (str(operation), account)
        ).fetchone()
    if not row:
        return {"state": "absent"}
    return {
        "state": "complete" if row[1] else "reconcile",
        "fingerprint": row[0],
        "result": json.loads(row[1]) if row[1] else None,
    }


def execute(api, operation, account, fingerprint):
    ticket = get_ticket(operation, account)
    require(fingerprint == digest(ticket.model_dump(mode="json")), "Approval changed")
    prev = receipt(api, operation, account)
    if prev["state"] != "absent":
        require(prev["fingerprint"] == fingerprint, "Conflicting operation")
        return prev
    check_expiry(ticket)
    # TikTok holds at most 5 unposted drafts per user per 24 hours; refuse before spending one.
    require(
        api.ledger.recent(account) < int(os.getenv("TT_LIMIT_DRAFTS", "5")),
        "Local draft limit reached",
    )
    path = media_file(ticket.request)
    auth, _ = api.identity(account)
    check_expiry(ticket)
    try:
        with api.ledger.db() as db:
            db.execute(
                "INSERT INTO operations VALUES(?,?,?,NULL,?)",
                (str(operation), account, fingerprint, now()),
            )
    except sqlite3.IntegrityError:
        raise ToolError("Operation already reserved. Check receipt.") from None
    try:
        result = upload_draft(api, auth, ticket.request, path)
        with api.ledger.db() as db:
            db.execute(
                "UPDATE operations SET result=? WHERE id=?", (json.dumps(result), str(operation))
            )
    except Exception:
        raise ToolError("Check receipt and reconcile remote state before another action") from None
    return receipt(api, operation, account)


def writers(m, api):
    @m.tool(annotations=READ)
    def tiktok_preview_action(account: Account, operation: UUID) -> dict[str, object]:
        """Inspect an externally approved operation and fingerprint without contacting TikTok."""
        t = get_ticket(operation, account)
        check_expiry(t)
        data = t.model_dump(mode="json")
        return {"approval": data, "fingerprint": digest(data)}

    @m.tool(annotations=READ)
    def tiktok_action_receipt(account: Account, operation: UUID) -> dict[str, object]:
        """Look up an operation. Reconcile uncertain outcomes, never automatically retry."""
        return receipt(api, operation, account)

    @m.tool(annotations=READ)
    def tiktok_draft_status(
        account: Account, publish_id: Annotated[str, Field(pattern="^" + PUBLISH + "$")]
    ) -> dict[str, object]:
        """Where a sent draft stands: processing, in the owner's inbox, posted or failed (with reason)."""
        auth, _ = api.identity(account)
        data = api.call("post/publish/status/fetch/", auth, json={"publish_id": publish_id})
        keep = ("status", "fail_reason", "uploaded_bytes", "publicaly_available_post_id")
        return {"retrieved_at": now(), **{k: data[k] for k in keep if k in data}}

    @m.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
        )
    )
    def tiktok_execute_approved(
        account: Account,
        operation: UUID,
        fingerprint: Annotated[str, Field(pattern="^[a-f0-9]{64}$")],
    ) -> dict[str, object]:
        """Send one approved video to the account's TikTok drafts. Inspect preview_action first."""
        return execute(api, operation, account, fingerprint)
