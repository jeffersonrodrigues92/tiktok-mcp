import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

import oauth_operator as operator

OWNER = operator.SCOPES["owner"]


def grant(access, refresh, scope=OWNER, account="acc_1"):
    return {
        "access_token": access,
        "refresh_token": refresh,
        "open_id": account,
        "scope": ",".join(scope),
        "token_type": "Bearer",
        "expires_in": 7200,
        "refresh_expires_in": 15552000,
    }


class TikTokFake:
    def __init__(self):
        self.grants = [grant("initial", "r1")]
        self.forms = []

    def __call__(self, req):
        if req.url.path == "/v2/oauth/token/":
            self.forms.append(parse_qs(req.content.decode()))
            return httpx.Response(200, json=self.grants.pop(0))
        token = req.headers["Authorization"].removeprefix("Bearer ")
        return httpx.Response(
            200,
            json={"data": {"user": {"open_id": "acc_1"}}, "error": {}},
            headers={"x-token": token},
        )


def test_pkce_challenge_is_hex_sha256():
    verifier, challenge = operator.pkce()
    assert 43 <= len(verifier) <= 128 and set(verifier) <= set(operator.VERIFIER)
    assert challenge == hashlib.sha256(verifier.encode()).hexdigest()


def login(tmp_path, fake, monkeypatch):
    def browser(url):
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert q["code_challenge_method"] == "S256" and q["scope"] == ",".join(OWNER)
        httpx.get(q["redirect_uri"] + "?" + f"code=abc&state={q['state']}", timeout=5)

    import threading

    def background(url):
        threading.Thread(target=browser, args=(url,), daemon=True).start()

    return operator.issue(
        tmp_path, "owner", True, transport=httpx.MockTransport(fake), browser=background
    )


def test_login_then_refresh_rotates(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    (tmp_path / "client.json").write_text(json.dumps({"client_key": "k", "client_secret": "s"}))
    fake = TikTokFake()
    assert login(tmp_path, fake, monkeypatch) == "acc_1"
    access = tmp_path / "export" / "access"
    assert access.read_text() == "initial" and access.stat().st_mode & 0o077 == 0
    assert fake.forms[0]["grant_type"] == ["authorization_code"]
    assert "code_verifier" in fake.forms[0]

    fake.grants.append(grant("second", "r2"))
    operator.issue(tmp_path, "owner", False, transport=httpx.MockTransport(fake))
    assert fake.forms[1]["refresh_token"] == ["r1"]
    assert access.read_text() == "second"
    assert json.loads((tmp_path / "authorized.json").read_text())["refresh_token"] == "r2"


def test_refresh_refuses_wrong_scope_or_account(tmp_path):
    tmp_path.chmod(0o700)
    (tmp_path / "client.json").write_text(json.dumps({"client_key": "k", "client_secret": "s"}))
    saved = {"open_id": "acc_1", "scope": ",".join(sorted(OWNER)), "refresh_token": "r1"}
    (tmp_path / "authorized.json").write_text(json.dumps(saved))
    fake = TikTokFake()
    fake.grants = [grant("x", "r2", scope=OWNER + ["video.upload"])]
    with pytest.raises(ValueError, match="Scope"):
        operator.issue(tmp_path, "owner", False, transport=httpx.MockTransport(fake))
    fake.grants = [grant("x", "r3", account="other")]
    with pytest.raises(ValueError, match="Account"):
        operator.issue(tmp_path, "owner", False, transport=httpx.MockTransport(fake))
    assert not (tmp_path / "export").exists()
    with pytest.raises(ValueError, match="Scope"):
        operator.issue(tmp_path, "writer", False, transport=httpx.MockTransport(fake))


def test_writer_adds_upload_and_publisher_adds_direct_post():
    assert set(operator.SCOPES["writer"]) - set(OWNER) == {"video.upload"}
    assert set(operator.SCOPES["publisher"]) - set(operator.SCOPES["writer"]) == {"video.publish"}
