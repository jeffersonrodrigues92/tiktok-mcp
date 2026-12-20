import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from tiktok_mcp.api import Ledger, TikTok
from tiktok_mcp.server import build

ACC = "acc_123"
OK = {"code": "ok", "message": "", "log_id": "x"}


def env(monkeypatch, tmp_path, token="secret"):
    (tmp_path / "access").write_text(token)
    monkeypatch.setenv("TT_ACCESS_TOKEN_FILE", str(tmp_path / "access"))
    monkeypatch.setenv("TT_OPEN_ID", ACC)


def server(tmp_path, handler, mode="owner"):
    api = TikTok(Ledger(tmp_path / "ledger.sqlite"), httpx.MockTransport(handler))
    return api, build(api, mode)


def call(m, name, **args):
    _, result = asyncio.run(m.call_tool(name, args))
    return result


def answer(seen, extra=None):
    def handler(req):
        assert req.headers["Authorization"] == "Bearer secret"
        seen.append(req)
        if req.url.path == "/v2/user/info/":
            return httpx.Response(200, json={"data": {"user": {"open_id": ACC}}, "error": OK})
        return extra(req)

    return handler


def test_owner_tools_are_read_only(tmp_path):
    _, m = server(tmp_path, lambda r: None)
    tools = asyncio.run(m.list_tools())
    assert {t.name for t in tools} == {"tiktok_profile", "tiktok_videos", "tiktok_video_stats"}
    assert all(t.annotations.readOnlyHint for t in tools)


def test_videos_list_and_paging(tmp_path, monkeypatch):
    env(monkeypatch, tmp_path)
    seen = []

    def list_(req):
        assert req.method == "POST" and req.url.path == "/v2/video/list/"
        assert "view_count" in req.url.params["fields"]
        assert json.loads(req.content) == {"max_count": 5, "cursor": 1643332803000}
        data = {"videos": [{"id": "7"}], "cursor": 1, "has_more": True}
        return httpx.Response(200, json={"data": data, "error": OK})

    _, m = server(tmp_path, answer(seen, list_))
    result = call(m, "tiktok_videos", account=ACC, count=5, cursor=1643332803000)
    assert result["videos"] == [{"id": "7"}] and result["next_cursor"] == 1


def test_stats_dedupes_ids(tmp_path, monkeypatch):
    env(monkeypatch, tmp_path)

    def query(req):
        assert json.loads(req.content) == {"filters": {"video_ids": ["1", "2"]}}
        return httpx.Response(200, json={"data": {"videos": []}, "error": OK})

    _, m = server(tmp_path, answer([], query))
    assert call(m, "tiktok_video_stats", account=ACC, ids=["1", "2", "1"])["videos"] == []


def test_foreign_account_never_reaches_tiktok(tmp_path, monkeypatch):
    env(monkeypatch, tmp_path)
    seen = []
    api, _ = server(tmp_path, answer(seen, lambda r: None))
    with pytest.raises(ToolError, match="Account denied"):
        api.identity("someone_else")
    assert seen == []


def test_token_for_another_account_is_refused(tmp_path, monkeypatch):
    env(monkeypatch, tmp_path)

    def other(req):
        return httpx.Response(200, json={"data": {"user": {"open_id": "other"}}, "error": OK})

    api, _ = server(tmp_path, other)
    with pytest.raises(ToolError, match="mismatch"):
        api.identity(ACC)


def test_error_in_a_200_envelope_is_an_error(tmp_path, monkeypatch):
    env(monkeypatch, tmp_path)

    def capped(req):
        err = {"code": "reached_active_user_cap", "message": "m", "log_id": "x"}
        return httpx.Response(200, json={"data": {}, "error": err})

    api, _ = server(tmp_path, capped)
    with pytest.raises(ToolError, match="HTTP 200 reached_active_user_cap"):
        api.call("user/info/", {}, method="GET")


def test_unknown_error_codes_stay_generic(tmp_path):
    def odd(req):
        err = {"code": "leak <b>details</b>", "message": "secret text", "log_id": "x"}
        return httpx.Response(400, json={"error": err})

    api, _ = server(tmp_path, odd)
    with pytest.raises(ToolError) as e:
        api.call("video/list/", {})
    assert str(e.value) == "TikTok HTTP 400"


def test_reads_default_to_the_configured_account(tmp_path, monkeypatch):
    env(monkeypatch, tmp_path)
    seen = []

    def list_(req):
        return httpx.Response(200, json={"data": {"videos": [], "has_more": False}, "error": OK})

    _, m = server(tmp_path, answer(seen, list_))
    assert call(m, "tiktok_videos")["videos"] == []
    assert [r.url.path for r in seen] == ["/v2/user/info/", "/v2/video/list/"]


def test_unconfigured_server_refuses_without_an_account(tmp_path, monkeypatch):
    env(monkeypatch, tmp_path)
    monkeypatch.delenv("TT_OPEN_ID")
    seen = []
    api, _ = server(tmp_path, answer(seen, lambda r: None))
    from tiktok_mcp.reads import configured

    with pytest.raises(ToolError, match="Account denied"):
        api.identity(configured(None))
    assert seen == []
