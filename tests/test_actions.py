import asyncio
import hashlib
import json
import sqlite3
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
        "tiktok_post_private",
    }
    writes = [n for n, t in tools.items() if not t.annotations.readOnlyHint]
    assert writes == ["tiktok_execute_approved", "tiktok_post_private"]


def test_writer_needs_full_configuration(tmp_path, monkeypatch):
    api, _, _ = world(tmp_path, monkeypatch, Fake())
    monkeypatch.delenv("TT_MEDIA")
    with pytest.raises(ToolError, match="writer configuration"):
        build(api, "writer")


CAPTION = "Synthetic caption #shorts"
CREATOR = {
    "creator_username": "someone",
    "privacy_level_options": ["PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY"],
    "comment_disabled": False,
    "duet_disabled": True,
    "stitch_disabled": False,
    "max_video_post_duration_sec": 600,
}


class PostFake(Fake):
    def __init__(self, creator=CREATOR, **kw):
        super().__init__(**kw)
        self.creator = creator
        self.queries = 0

    def __call__(self, req):
        if req.url.path == "/v2/post/publish/creator_info/query/":
            self.queries += 1
            return httpx.Response(200, json={"data": self.creator, "error": OK})
        if req.url.path == "/v2/post/publish/video/init/":
            assert req.headers["Authorization"] == "Bearer secret"
            self.inits.append(json.loads(req.content))
            data = {"publish_id": "v_pub_file~v2.1", "upload_url": self.upload_url}
            return httpx.Response(200, json={"data": data, "error": OK})
        if req.url.path == "/v2/post/publish/inbox/video/init/":
            raise AssertionError("a private post never goes to the inbox")
        return super().__call__(req)


def post_world(tmp_path, monkeypatch, fake, caption=CAPTION, is_aigc=True, **extra):
    api, op, _ = world(tmp_path, monkeypatch, fake)
    path = tmp_path / f"{op}.json"
    ticket = json.loads(path.read_text())
    ticket["request"] = {
        "action": "post_private",
        "sha256": SHA,
        "caption": caption,
        "is_aigc": is_aigc,
        "duration_sec": 59.5,
        **extra,
    }
    path.write_text(json.dumps(ticket))
    monkeypatch.setenv("TT_ACTIONS", "upload_draft,post_private")
    from tiktok_mcp.actions import Ticket

    try:
        return api, op, digest(Ticket.model_validate(ticket).model_dump(mode="json"))
    except ValueError:
        return api, op, "0" * 64  # an invalid ticket has no fingerprint


def test_private_post_end_to_end(tmp_path, monkeypatch):
    fake = PostFake()
    api, op, fp = post_world(tmp_path, monkeypatch, fake)
    result = execute(api, op, ACC, fp, "post_private")
    assert result["state"] == "complete"
    assert result["result"] == {
        "publish_id": "v_pub_file~v2.1",
        "sha256": SHA,
        "destination": "self_only",
    }
    size = len(MEDIA)
    assert fake.inits == [
        {
            "post_info": {
                "title": CAPTION,
                "privacy_level": "SELF_ONLY",
                "disable_comment": False,
                "disable_duet": True,
                "disable_stitch": False,
                "is_aigc": True,
                "brand_content_toggle": False,
                "brand_organic_toggle": False,
            },
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": size,
                "total_chunk_count": 1,
            },
        }
    ]
    assert fake.puts == [(f"bytes 0-{size - 1}/{size}", MEDIA)]


def test_private_post_repeat_returns_receipt(tmp_path, monkeypatch):
    fake = PostFake()
    api, op, fp = post_world(tmp_path, monkeypatch, fake)
    first = execute(api, op, ACC, fp, "post_private")
    assert execute(api, op, ACC, fp, "post_private") == first
    assert len(fake.puts) == 1 and fake.queries == 1


def test_private_post_refused_without_self_only(tmp_path, monkeypatch):
    fake = PostFake(creator={**CREATOR, "privacy_level_options": ["PUBLIC_TO_EVERYONE"]})
    api, op, fp = post_world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError, match="Private posting unavailable"):
        execute(api, op, ACC, fp, "post_private")
    assert fake.inits == [] and receipt(api, op, ACC)["state"] == "absent"


def test_private_post_privacy_cannot_be_widened(tmp_path, monkeypatch):
    fake = PostFake()
    api, op, fp = post_world(tmp_path, monkeypatch, fake, privacy_level="PUBLIC_TO_EVERYONE")
    with pytest.raises(ToolError, match="Invalid approval"):
        execute(api, op, ACC, fp, "post_private")
    assert fake.inits == []


def test_private_post_caption_limit_counts_utf16_units(tmp_path, monkeypatch):
    fake = PostFake()
    # 1100 emoji = 2200 UTF-16 units: the most TikTok takes.
    api, op, fp = post_world(tmp_path, monkeypatch, fake, caption="\U0001f3ac" * 1100)
    assert execute(api, op, ACC, fp, "post_private")["state"] == "complete"
    (tmp_path / "ledger.sqlite").unlink()
    api, op, fp = post_world(tmp_path, monkeypatch, PostFake(), caption="\U0001f3ac" * 1100 + "x")
    with pytest.raises(ToolError, match="Invalid approval"):
        execute(api, op, ACC, fp, "post_private")


def test_private_post_needs_its_own_tool_and_enabled_action(tmp_path, monkeypatch):
    fake = PostFake()
    api, op, fp = post_world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError, match="Wrong tool"):
        execute(api, op, ACC, fp)
    monkeypatch.setenv("TT_ACTIONS", "upload_draft")
    with pytest.raises(ToolError, match="disabled"):
        execute(api, op, ACC, fp, "post_private")
    assert fake.inits == []


def test_draft_ticket_is_refused_by_the_post_tool(tmp_path, monkeypatch):
    fake = Fake()
    api, op, fp = world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError, match="Wrong tool"):
        execute(api, op, ACC, fp, "post_private")
    assert fake.inits == []


def test_private_post_refused_when_longer_than_the_creator_may_post(tmp_path, monkeypatch):
    fake = PostFake(creator={**CREATOR, "max_video_post_duration_sec": 59})
    api, op, fp = post_world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError, match="too long for this account"):
        execute(api, op, ACC, fp, "post_private")
    assert fake.inits == [] and receipt(api, op, ACC)["state"] == "absent"


def test_unaudited_client_refusal_names_its_code(tmp_path, monkeypatch):
    class Unaudited(PostFake):
        def __call__(self, req):
            if req.url.path == "/v2/post/publish/video/init/":
                error = {"code": "unaudited_client_can_only_post_to_private_accounts"}
                return httpx.Response(403, json={"error": error})
            return super().__call__(req)

    api, op, fp = post_world(tmp_path, monkeypatch, Unaudited())
    with pytest.raises(ToolError, match="unaudited_client_can_only_post_to_private_accounts"):
        execute(api, op, ACC, fp, "post_private")
    assert receipt(api, op, ACC)["state"] == "refused"


class InitAnswers(Fake):
    """The draft init answers with this response, or fails with this exception."""

    def __init__(self, answer):
        super().__init__()
        self.answer = answer

    def __call__(self, req):
        if req.url.path != "/v2/post/publish/inbox/video/init/":
            return super().__call__(req)
        self.inits.append(json.loads(req.content))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class TransferAnswers(Fake):
    def __init__(self, answer):
        super().__init__()
        self.answer = answer

    def __call__(self, req):
        if req.method != "PUT":
            return super().__call__(req)
        self.puts.append(req.headers["Content-Range"])
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def refusal(code, status=403, **body):
    error = {"code": code, "message": "secret text", "log_id": "x"}
    return httpx.Response(status, json={"error": error, **body})


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        (refusal("spam_risk_too_many_pending_share"), "HTTP 403 spam_risk_too_many_pending_share"),
        (refusal("a_code_nobody_documented", 200), "HTTP 200 a_code_nobody_documented"),
        (refusal("Leak <b>x</b>", 400), "HTTP 400"),
        (refusal("line_break\n", 400), "HTTP 400"),
        (refusal("a" * 65, 400), "HTTP 400"),
        (refusal(7, 400), "HTTP 400"),
        (httpx.Response(401, text="secret text"), "HTTP 401"),
    ],
)
def test_refused_init_is_final_and_keeps_its_cause(tmp_path, monkeypatch, answer, cause):
    fake = InitAnswers(answer)
    api, op, fp = world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError) as e:
        execute(api, op, ACC, fp)
    assert cause in str(e.value) and "No draft or post exists" in str(e.value)
    got = receipt(api, op, ACC)
    assert got["state"] == "refused"
    assert got["failure"] == {
        "stage": "init_refused",
        "cause": "TikTok " + cause,
        "publish_id": None,
    }
    assert execute(api, op, ACC, fp) == got  # a repeat only reads the receipt
    assert len(fake.inits) == 1 and fake.puts == []
    assert "secret" not in str(e.value) + json.dumps(got)


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        (httpx.ConnectError("secret text"), "TikTok transport failure"),
        (httpx.Response(502, text="secret text"), "TikTok HTTP 502"),
        # An error that still names a publish_id is not a clean refusal.
        (
            refusal("internal_error", 500, data={"publish_id": "v1"}),
            "TikTok HTTP 500 internal_error",
        ),
    ],
)
def test_uncertain_init_stays_to_reconcile(tmp_path, monkeypatch, answer, cause):
    api, op, fp = world(tmp_path, monkeypatch, InitAnswers(answer))
    with pytest.raises(ToolError, match="reconcile") as e:
        execute(api, op, ACC, fp)
    got = receipt(api, op, ACC)
    assert got["state"] == "reconcile"
    assert got["failure"] == {"stage": "unknown", "cause": cause, "publish_id": None}
    assert cause in str(e.value) and "secret" not in str(e.value)


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        (httpx.ReadTimeout("secret text"), "TikTok transport failure"),
        (httpx.Response(416, text="secret text"), "TikTok upload HTTP 416"),
    ],
)
def test_failed_transfer_keeps_the_publish_id(tmp_path, monkeypatch, answer, cause):
    fake = TransferAnswers(answer)
    api, op, fp = world(tmp_path, monkeypatch, fake)
    with pytest.raises(ToolError, match="reconcile") as e:
        execute(api, op, ACC, fp)
    got = receipt(api, op, ACC)
    assert got["state"] == "reconcile"
    assert got["failure"] == {
        "stage": "transfer_failed",
        "cause": cause,
        "publish_id": "v_inbox_file~v2.1",
    }
    assert execute(api, op, ACC, fp) == got
    assert len(fake.puts) == 1
    text = str(e.value) + json.dumps(got)
    assert "secret" not in text and "upload_token" not in text


def test_publish_id_is_kept_even_when_the_process_dies_in_the_transfer(tmp_path, monkeypatch):
    class Killed(BaseException):
        pass

    class Dies(Fake):
        def __call__(self, req):
            if req.method == "PUT":
                raise Killed
            return super().__call__(req)

    api, op, fp = world(tmp_path, monkeypatch, Dies())
    with pytest.raises(Killed):
        execute(api, op, ACC, fp)
    got = receipt(api, op, ACC)
    assert got["state"] == "reconcile"
    assert got["failure"] == {"stage": "unknown", "cause": None, "publish_id": "v_inbox_file~v2.1"}


def test_unexpected_error_keeps_only_its_type(tmp_path, monkeypatch):
    api, op, fp = world(tmp_path, monkeypatch, InitAnswers(RuntimeError("secret text")))
    with pytest.raises(ToolError) as e:
        execute(api, op, ACC, fp)
    got = receipt(api, op, ACC)
    assert (got["state"], got["failure"]["cause"]) == ("reconcile", "Unexpected RuntimeError")
    assert "secret" not in str(e.value)


def test_refused_init_does_not_use_up_the_draft_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("TT_LIMIT_DRAFTS", "1")
    api, op, fp = world(tmp_path, monkeypatch, InitAnswers(refusal("rate_limit_exceeded", 429)))
    with pytest.raises(ToolError, match="rate_limit_exceeded"):
        execute(api, op, ACC, fp)
    api, op, fp = world(tmp_path, monkeypatch, Fake())
    assert execute(api, op, ACC, fp)["state"] == "complete"


def test_ledger_of_an_earlier_version_keeps_working(tmp_path, monkeypatch):
    with sqlite3.connect(tmp_path / "ledger.sqlite") as db:
        db.execute(
            "CREATE TABLE operations("
            "id TEXT PRIMARY KEY, account TEXT, hash TEXT, result TEXT, created TEXT)"
        )
        old = "INSERT INTO operations VALUES(?,?,?,?,?)"
        db.execute(old, ("cut", ACC, "h", None, "2026-12-29T05:10:27+00:00"))
        db.execute(old, ("sent", ACC, "h", '{"publish_id": "p"}', "2026-12-28T05:10:27+00:00"))
    api, op, fp = world(tmp_path, monkeypatch, Fake())
    assert receipt(api, "cut", ACC) == {
        "state": "reconcile",
        "fingerprint": "h",
        "result": None,
        "failure": {"stage": "unknown", "cause": None, "publish_id": None},
    }
    assert receipt(api, "sent", ACC)["state"] == "complete"
    assert execute(api, op, ACC, fp)["state"] == "complete"
    with sqlite3.connect(tmp_path / "ledger.sqlite") as db:
        # The earlier version inserts five values by position: rolling back must stay possible.
        db.execute(old, ("rolled-back", ACC, "h", None, "2026-12-30T00:00:00+00:00"))
