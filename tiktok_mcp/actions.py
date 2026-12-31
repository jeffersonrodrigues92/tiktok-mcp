"""Write tickets are deposited by a trusted operator, never created through MCP.

Two writes exist. A draft lands in the account's TikTok inbox and the owner posts it in the app. A
private post goes straight to the profile with the approved caption, visible only to the owner
(SELF_ONLY, fixed here, never taken from the ticket or the model); the owner widens it in the app.
Nothing here can delete or change a posted video.
"""

import hashlib
import json
import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field

from .api import (
    INIT_REFUSED,
    PUBLISH,
    TRANSFER_FAILED,
    UNKNOWN,
    Refused,
    digest,
    now,
    require,
)
from .reads import READ, Account

MIB = 1024 * 1024
# TikTok: each chunk 5-64 MB, the last up to 128 MB, chunks = floor(size / chunk), 1-1000 chunks.
# 64,000,000 bytes stays inside both readings of "MB".
CHUNK = 64_000_000
MIN_CHUNK = 5 * MIB
MAX_VIDEO = 4 * 1024 * MIB
# TikTok: the post title (caption) holds at most 2200 UTF-16 runes.
MAX_CAPTION = 2200
PRIVATE = "SELF_ONLY"


class TransferFailed(ToolError):
    """The init was accepted and a chunk did not go through."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Draft(Strict):
    action: Literal["upload_draft"]
    sha256: Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


def utf16_limit(text):
    if len(text.encode("utf-16-le")) // 2 > MAX_CAPTION:
        raise ValueError("Caption too long")
    return text


class PrivatePost(Strict):
    action: Literal["post_private"]
    sha256: Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
    caption: Annotated[str, Field(min_length=1), AfterValidator(utf16_limit)]
    is_aigc: bool
    # Measured by the operator: TikTok requires checking it against the creator's maximum.
    duration_sec: Annotated[float, Field(gt=0)]


class Ticket(Strict):
    operation: UUID
    account: Account
    revision: Annotated[str, Field(min_length=1, max_length=128)]
    expires_at: AwareDatetime
    request: Annotated[Draft | PrivatePost, Field(discriminator="action")]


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


def media_file(request):
    path = Path(os.environ["TT_MEDIA"]) / request.sha256
    require(not path.is_symlink() and path.is_file(), "Missing approved media")
    with path.open("rb") as src:
        require(
            hashlib.file_digest(src, "sha256").hexdigest() == request.sha256,
            "Media digest mismatch",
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


def private_post_info(api, auth, post):
    """The post settings: SELF_ONLY always, refused unless the creator is offered it right now."""
    creator = api.call("post/publish/creator_info/query/", auth)
    require(PRIVATE in creator.get("privacy_level_options", []), "Private posting unavailable")
    longest = creator.get("max_video_post_duration_sec")
    require(
        isinstance(longest, int) and post.duration_sec <= longest,
        "Video too long for this account",
    )
    return {
        "post_info": {
            "title": post.caption,
            "privacy_level": PRIVATE,
            # Interactions the creator turned off in the app stay off.
            "disable_comment": bool(creator.get("comment_disabled")),
            "disable_duet": bool(creator.get("duet_disabled")),
            "disable_stitch": bool(creator.get("stitch_disabled")),
            "is_aigc": post.is_aigc,
            "brand_content_toggle": False,
            "brand_organic_toggle": False,
        }
    }


def upload(api, auth, operation, path, init, extra=None):
    """Init a FILE_UPLOAD at `init` and send the chunks; returns the publish_id."""
    size = path.stat().st_size
    chunk, ranges = chunks(size)
    data = api.call(
        init,
        auth,
        json={
            **(extra or {}),
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": chunk,
                "total_chunk_count": len(ranges),
            },
        },
    )
    publish, url = data.get("publish_id", ""), data.get("upload_url", "")
    if isinstance(publish, str) and re.fullmatch(PUBLISH, publish):
        api.ledger.accepted(operation, publish)
    parts = urlsplit(url)
    require(
        parts.scheme == "https" and (parts.hostname or "").endswith(".tiktokapis.com") and publish,
        "Unexpected upload destination",
    )
    transfer(api, path, url, ranges)
    return publish


def transfer(api, path, url, ranges):
    size = ranges[-1][1] + 1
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
                raise TransferFailed("TikTok transport failure") from None
            expected = 201 if i == len(ranges) - 1 else 206
            if response.status_code != expected:
                raise TransferFailed(f"TikTok upload HTTP {response.status_code}")


def send(api, auth, operation, request, path, post_info):
    """A private post goes to the profile with its post_info; a draft goes to the inbox."""
    if post_info:
        init, destination = "post/publish/video/init/", "self_only"
    else:
        init, destination = "post/publish/inbox/video/init/", "inbox"
    return {
        "publish_id": upload(api, auth, operation, path, init, post_info),
        "sha256": request.sha256,
        "destination": destination,
    }


def receipt(api, operation, account):
    """`refused` is final (TikTok accepted nothing); `reconcile` is an outcome nobody knows yet."""
    require(account == os.getenv("TT_OPEN_ID"), "Account denied")
    with api.ledger.db() as db:
        row = db.execute(
            "SELECT hash,result,stage,cause,publish_id FROM operations o "
            "LEFT JOIN traces t ON t.id=o.id WHERE o.id=? AND account=?",
            (str(operation), account),
        ).fetchone()
    if not row:
        return {"state": "absent"}
    fingerprint, result, stage, cause, publish = row
    if result:
        return {"state": "complete", "fingerprint": fingerprint, "result": json.loads(result)}
    return {
        "state": "refused" if stage == INIT_REFUSED else "reconcile",
        "fingerprint": fingerprint,
        "result": None,
        "failure": {"stage": stage or UNKNOWN, "cause": cause, "publish_id": publish},
    }


def record_failure(api, operation, error):
    """Keep where the send stopped and why, and return the error to raise. A ToolError's text is
    written by this server, so it is safe to keep; of any other error only the type is."""
    if isinstance(error, Refused):
        stage = INIT_REFUSED
    else:
        stage = TRANSFER_FAILED if isinstance(error, TransferFailed) else UNKNOWN
    cause = str(error) if isinstance(error, ToolError) else f"Unexpected {type(error).__name__}"
    try:
        api.ledger.failed(operation, stage, cause)
    except sqlite3.Error:
        stage = UNKNOWN  # the receipt will not say it was refused, so neither does the error
    if stage == INIT_REFUSED:
        return ToolError(f"Upload refused ({cause}). No draft or post exists")
    return ToolError(
        f"Upload unfinished ({stage}: {cause}). "
        "Check receipt and reconcile remote state before another action"
    )


def execute(api, operation, account, fingerprint, action="upload_draft"):
    ticket = get_ticket(operation, account)
    require(ticket.request.action == action, "Wrong tool for this approval")
    require(fingerprint == digest(ticket.model_dump(mode="json")), "Approval changed")
    prev = receipt(api, operation, account)
    if prev["state"] != "absent":
        require(prev["fingerprint"] == fingerprint, "Conflicting operation")
        return prev
    check_expiry(ticket)
    # TikTok holds at most 5 unposted drafts per user per 24 hours; refuse before spending one.
    # Private posts count against the same local limit, which keeps both well under TikTok's caps.
    require(
        api.ledger.recent(account) < int(os.getenv("TT_LIMIT_DRAFTS", "5")),
        "Local draft limit reached",
    )
    path = media_file(ticket.request)
    auth, _ = api.identity(account)
    extra = private_post_info(api, auth, ticket.request) if action == "post_private" else None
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
        result = send(api, auth, operation, ticket.request, path, extra)
        with api.ledger.db() as db:
            db.execute(
                "UPDATE operations SET result=? WHERE id=?", (json.dumps(result), str(operation))
            )
    except Exception as error:
        raise record_failure(api, operation, error) from None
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
        """Look up an operation, with the stage and cause of a failure. `refused`: TikTok accepted
        nothing. Reconcile uncertain outcomes, never automatically retry."""
        return receipt(api, operation, account)

    @m.tool(annotations=READ)
    def tiktok_draft_status(
        account: Account, publish_id: Annotated[str, Field(pattern="^" + PUBLISH + "$")]
    ) -> dict[str, object]:
        """Where a sent draft or private post stands: processing, in the owner's inbox, posted or
        failed (with reason)."""
        auth, _ = api.identity(account)
        data = api.call("post/publish/status/fetch/", auth, json={"publish_id": publish_id})
        keep = ("status", "fail_reason", "uploaded_bytes", "publicaly_available_post_id")
        return {"retrieved_at": now(), **{k: data[k] for k in keep if k in data}}

    write = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )

    @m.tool(annotations=write)
    def tiktok_execute_approved(
        account: Account,
        operation: UUID,
        fingerprint: Annotated[str, Field(pattern="^[a-f0-9]{64}$")],
    ) -> dict[str, object]:
        """Send one approved video to the account's TikTok drafts. Inspect preview_action first."""
        return execute(api, operation, account, fingerprint)

    @m.tool(annotations=write)
    def tiktok_post_private(
        account: Account,
        operation: UUID,
        fingerprint: Annotated[str, Field(pattern="^[a-f0-9]{64}$")],
    ) -> dict[str, object]:
        """Post one approved video to the account's profile with its approved caption, visible only
        to the owner (SELF_ONLY). Inspect preview_action first."""
        return execute(api, operation, account, fingerprint, "post_private")
