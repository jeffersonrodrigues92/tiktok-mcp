import asyncio
import hashlib
import json
from uuid import uuid4

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from tiktok_mcp.actions import CHUNK, chunks, execute, receipt
from tiktok_mcp.api import Ledger, TikTok, digest
from tiktok_mcp.server import build

ACC = "acc_123"
OK = {"code": "ok", "message": "", "log_id": "x"}
MEDIA = b"synthetic video"
SHA = hashlib.sha256(MEDIA).hexdigest()
UPLOAD_URL = "https://open-upload.tiktokapis.com/video/?upload_id=1&upload_token=t"


class Fake:
    def __init__(self, upload_url=UPLOAD_URL):
        self.upload_url = upload_url
        self.puts = []
        self.inits = []

    def __call__(self, req):
        if req.url.path == "/v2/user/info/":
            return httpx.Response(200, json={"data": {"user": {"open_id": ACC}}, "error": OK})
        if req.url.path == "/v2/post/publish/inbox/video/init/":
            assert req.headers["Authorization"] == "Bearer secret"
            self.inits.append(json.loads(req.content))
            data = {"publish_id": "v_inbox_file~v2.1", "upload_url": self.upload_url}
            return httpx.Response(200, json={"data": data, "error": OK})
        if req.method == "PUT":
            assert "Authorization" not in req.headers
            self.puts.append((req.headers["Content-Range"], req.content))
            return httpx.Response(201)
        raise AssertionError(req.url)


def world(tmp_path, monkeypatch, fake, media=MEDIA, expires="2099-01-01T00:00:00Z"):
    (tmp_path / "access").write_text("secret")
    sha = hashlib.sha256(media).hexdigest()
    (tmp_path / sha).write_bytes(media)
    op = uuid4()
    ticket = {
        "operation": str(op),
        "account": ACC,
        "revision": "r1",
        "expires_at": expires,
        "request": {"action": "upload_draft", "sha256": sha},
    }
    (tmp_path / f"{op}.json").write_text(json.dumps(ticket))
    for k, v in {
        "TT_ACCESS_TOKEN_FILE": str(tmp_path / "access"),
        "TT_OPEN_ID": ACC,
        "TT_APPROVALS": str(tmp_path),
        "TT_MEDIA": str(tmp_path),
        "TT_ACTIONS": "upload_draft",
        "TT_STATE": str(tmp_path),
    }.items():
        monkeypatch.setenv(k, v)
    api = TikTok(Ledger(tmp_path / "ledger.sqlite"), httpx.MockTransport(fake))
    from tiktok_mcp.actions import Ticket

    fingerprint = digest(Ticket.model_validate(ticket).model_dump(mode="json"))
    return api, op, fingerprint


def test_chunk_plan_follows_tiktok_rules():
    assert chunks(1) == (1, [(0, 0)])
    assert chunks(CHUNK) == (CHUNK, [(0, CHUNK - 1)])
    size = 3 * CHUNK + 123
    chunk, ranges = chunks(size)
    assert chunk == CHUNK and len(ranges) == size // CHUNK == 3
    assert ranges[-1] == (2 * CHUNK, size - 1)  # the last chunk carries the trailing bytes
    assert ranges[-1][1] - ranges[-1][0] + 1 <= 128_000_000
    assert all(b + 1 == c for (_, b), (c, _) in zip(ranges, ranges[1:]))


def test_draft_upload_end_to_end(tmp_path, monkeypatch):
    fake = Fake()
    api, op, fp = world(tmp_path, monkeypatch, fake)
    result = execute(api, op, ACC, fp)
    assert result["state"] == "complete"
    assert result["result"] == {
        "publish_id": "v_inbox_file~v2.1",
        "sha256": SHA,
        "destination": "inbox",
    }
    size = len(MEDIA)
    assert fake.inits == [
        {
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": size,
                "total_chunk_count": 1,
            }
        }
    ]
    assert fake.puts == [(f"bytes 0-{size - 1}/{size}", MEDIA)]


def test_repeat_returns_receipt_without_uploading_again(tmp_path, monkeypatch):
    fake = Fake()
    api, op, fp = world(tmp_path, monkeypatch, fake)
    first = execute(api, op, ACC, fp)
    assert execute(api, op, ACC, fp) == first
    assert len(fake.puts) == 1


def test_changed_approval_is_refused(tmp_path, monkeypatch):
    fake = Fake()
    api, op, _ = world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError, match="Approval changed"):
        execute(api, op, ACC, "0" * 64)
    assert fake.puts == []


def test_expired_approval_is_refused(tmp_path, monkeypatch):
    fake = Fake()
    api, op, fp = world(tmp_path, monkeypatch, fake, expires="2000-01-01T00:00:00Z")
    with pytest.raises(ToolError, match="expired"):
        execute(api, op, ACC, fp)
    assert fake.puts == []


def test_tampered_media_is_refused(tmp_path, monkeypatch):
    fake = Fake()
    api, op, fp = world(tmp_path, monkeypatch, fake)
    (tmp_path / SHA).write_bytes(b"something else")
    with pytest.raises(ToolError, match="digest"):
        execute(api, op, ACC, fp)
    assert fake.inits == []


def test_foreign_upload_destination_is_refused(tmp_path, monkeypatch):
    fake = Fake(upload_url="https://evil.example.com/upload")
    api, op, fp = world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError, match="reconcile"):
        execute(api, op, ACC, fp)
    assert fake.puts == []
    assert receipt(api, op, ACC)["state"] == "reconcile"


def test_daily_draft_limit(tmp_path, monkeypatch):
    fake = Fake()
    monkeypatch.setenv("TT_LIMIT_DRAFTS", "1")
    api, op, fp = world(tmp_path, monkeypatch, fake)
    execute(api, op, ACC, fp)
    (tmp_path / SHA).unlink()
    api2, op2, fp2 = world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError, match="draft limit"):
        execute(api2, op2, ACC, fp2)
    assert len(fake.puts) == 1


def test_disabled_action_is_refused(tmp_path, monkeypatch):
    fake = Fake()
    api, op, fp = world(tmp_path, monkeypatch, fake)
    monkeypatch.setenv("TT_ACTIONS", "")
    with pytest.raises(ToolError, match="disabled"):
        execute(api, op, ACC, fp)


def test_writer_tools(tmp_path, monkeypatch):
    api, _, _ = world(tmp_path, monkeypatch, Fake())
    tools = {t.name: t for t in asyncio.run(build(api, "writer").list_tools())}
    assert set(tools) == {
        "tiktok_profile",
        "tiktok_videos",
        "tiktok_video_stats",
        "tiktok_preview_action",
        "tiktok_action_receipt",
        "tiktok_draft_status",
        "tiktok_execute_approved",
    }
    writes = [n for n, t in tools.items() if not t.annotations.readOnlyHint]
    assert writes == ["tiktok_execute_approved"]


def test_writer_needs_full_configuration(tmp_path, monkeypatch):
    api, _, _ = world(tmp_path, monkeypatch, Fake())
    monkeypatch.delenv("TT_MEDIA")
    with pytest.raises(ToolError, match="writer configuration"):
        build(api, "writer")
