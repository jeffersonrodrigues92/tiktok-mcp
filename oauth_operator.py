"""Operator-only TikTok desktop OAuth helper for Linux/macOS. Excluded from the image.

The private folder holds client.json ({"client_key", "client_secret"}), the rotating grant
(authorized.json) and export/access, the short-lived access token the server reads.
"""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import secrets
import string
import sys
import tempfile
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from tiktok_mcp.api import API

AUTHORIZE = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN = API + "oauth/token/"
SCOPES = {
    "owner": ["user.info.basic", "user.info.profile", "user.info.stats", "video.list"],
    "writer": [
        "user.info.basic",
        "user.info.profile",
        "user.info.stats",
        "video.list",
        "video.upload",
    ],
    # Direct Post: needs Direct Post turned on in the developer app, so drafts never depend on it.
    "publisher": [
        "user.info.basic",
        "user.info.profile",
        "user.info.stats",
        "video.list",
        "video.upload",
        "video.publish",
    ],
}
VERIFIER = string.ascii_letters + string.digits + "-._~"


def atomic(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def pkce():
    """TikTok desktop PKCE: the challenge is the hex SHA-256 of the verifier, not base64url."""
    verifier = "".join(secrets.choice(VERIFIER) for _ in range(64))
    return verifier, hashlib.sha256(verifier.encode()).hexdigest()


def callback(timeout=180):
    """Serve one request on 127.0.0.1 and return (redirect_uri, wait) where wait() gives its query."""
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlsplit(self.path).path == "/callback/":
                seen.update({k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"You can close this window.")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = timeout

    def wait():
        deadline = time.monotonic() + timeout
        while not seen and time.monotonic() < deadline:
            server.handle_request()
        server.server_close()
        return seen

    return f"http://127.0.0.1:{server.server_port}/callback/", wait


def token(client, form, transport=None):
    with httpx.Client(transport=transport, trust_env=False, timeout=30) as http:
        r = http.post(
            TOKEN,
            data={
                "client_key": client["client_key"],
                "client_secret": client["client_secret"],
                **form,
            },
        )
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not r.is_success or "access_token" not in body:
        raise ValueError("Token request refused")
    return body


def verify(grant, scopes, expected, transport=None):
    if set(grant.get("scope", "").split(",")) != set(scopes) or grant.get("token_type") != "Bearer":
        raise ValueError("Scope mismatch")
    if expected and grant.get("open_id") != expected:
        raise ValueError("Account mismatch")
    with httpx.Client(transport=transport, trust_env=False, timeout=30) as http:
        r = http.get(
            API + "user/info/",
            params={"fields": "open_id"},
            headers={"Authorization": "Bearer " + grant["access_token"]},
        )
    r.raise_for_status()
    if r.json()["data"]["user"]["open_id"] != grant["open_id"]:
        raise ValueError("Account mismatch")


def show(url):
    """Print the consent link as well: the default browser may be another one, or none may open."""
    print(
        "Open this link and authorize with the channel's account:\n" + url,
        file=sys.stderr,
        flush=True,
    )
    webbrowser.open(url)


def issue(root, mode, login, account=None, transport=None, browser=None):
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("Unsafe credentials folder")
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    if root.stat().st_mode & 0o077:
        raise ValueError("Directory must be private")
    scopes = SCOPES[mode]
    client = json.loads((root / "client.json").read_text())
    source = root / "authorized.json"
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if login:
            verifier, challenge = pkce()
            state = secrets.token_urlsafe(24)
            redirect, wait = callback()
            (browser or show)(
                AUTHORIZE
                + "?"
                + urlencode(
                    {
                        "client_key": client["client_key"],
                        "scope": ",".join(scopes),
                        "response_type": "code",
                        "redirect_uri": redirect,
                        "state": state,
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                    }
                )
            )
            answer = wait()
            if answer.get("state") != state or "code" not in answer:
                raise ValueError("Authorization refused")
            grant = token(
                client,
                {
                    "code": answer["code"],
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect,
                    "code_verifier": verifier,
                },
                transport,
            )
        else:
            saved = json.loads(source.read_text())
            if saved["scope"] != ",".join(sorted(scopes)):
                raise ValueError("Scope mismatch")
            account = account or saved["open_id"]
            grant = token(
                client,
                {"grant_type": "refresh_token", "refresh_token": saved["refresh_token"]},
                transport,
            )
        verify(grant, scopes, account, transport)
        # Refresh tokens rotate: the old one is dead once a new one is issued, so keep the new one.
        atomic(
            source,
            json.dumps(
                {
                    "open_id": grant["open_id"],
                    "scope": ",".join(sorted(scopes)),
                    "refresh_token": grant["refresh_token"],
                    "refresh_expires_at": int(time.time())
                    + int(grant.get("refresh_expires_in", 0)),
                }
            ),
        )
        access = root / "export"
        access.mkdir(mode=0o700, exist_ok=True)
        atomic(access / "access", grant["access_token"])
        return grant["open_id"]


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["login", "refresh"])
    p.add_argument("--mode", choices=sorted(SCOPES), default="owner")
    p.add_argument("--account", help="expected open_id; login prints it when omitted")
    p.add_argument("--folder", type=Path, required=True)
    args = p.parse_args()
    try:
        account = issue(args.folder, args.mode, args.command == "login", args.account)
    except Exception:
        raise SystemExit(
            "Grant failed. Verify the private directory, client, account and scopes."
        ) from None
    print("Access token renewed for the verified account " + account + ".")
