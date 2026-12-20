# TikTok MCP

A standalone Model Context Protocol server for one TikTok account: its profile and video numbers, and
individually approved uploads to the account's **drafts**. It exposes **7 tools** across two modes. The
default mode is read-only.

It can never publish, delete or change a posted video. A draft lands in the TikTok app's inbox and
the account owner posts it there.

[Methods](#methods-and-endpoints) · [Account reads](#account-reads) · [Writer tools](#writer-tools) ·
[TikTok app](#tiktok-app) · [OAuth](#account-access-with-oauth) · [Docker](#docker-and-private-http) ·
[Limits](#limits)

## Methods and endpoints

Clients use **stdio** by default. With `--http`, the server exposes one Streamable HTTP endpoint at
`http://127.0.0.1:8766/mcp`. Send `Authorization: Bearer <service-token>` on every HTTP request; a
request without it gets `401`, and a browser request (with `Origin`) gets `403`.

Start with `initialize`, then `tools/list` and `tools/call`. The server registers no resources or
prompts.

Every outbound request goes to `https://open.tiktokapis.com/v2`, except the chunk upload, which goes to
the `upload_url` TikTok returns (accepted only on `https://*.tiktokapis.com`).

### Account reads

Both `--mode owner` and `--mode writer` serve one account, the `open_id` in `TT_OPEN_ID`. Each call
first checks with `GET /user/info/` that the access token belongs to that account. A read that names no
account reads that one, so a gateway session can leave the account out of the model's hands; naming
another account is refused before any request leaves.

| Tool and arguments | HTTP request | Scope |
|---|---|---|
| `tiktok_profile(account?)` | `GET /user/info/` | `user.info.basic`, `user.info.profile`, `user.info.stats` |
| `tiktok_videos(cursor?, count?, account?)` | `POST /video/list/` (public videos, newest first, up to 20) | `video.list` |
| `tiktok_video_stats(ids, account?)` | `POST /video/query/` (up to 20 ids) | `video.list` |

### Writer tools

`--mode writer` adds the draft upload. A write needs a **ticket**: a JSON file an operator places in
`TT_APPROVALS`, never something a client can create through MCP. The video must sit in `TT_MEDIA`
under its SHA-256, and the hash is checked again before sending.

| Tool and arguments | What it does |
|---|---|
| `tiktok_preview_action(account, operation)` | Shows the ticket and its fingerprint. Contacts nothing. |
| `tiktok_execute_approved(account, operation, fingerprint)` | Sends the video to the account's drafts: `POST /post/publish/inbox/video/init/`, then the chunks with `PUT upload_url`. |
| `tiktok_action_receipt(account, operation)` | The local record: `absent`, `complete` or `reconcile`. A repeated execute returns it without uploading again. |
| `tiktok_draft_status(account, publish_id)` | `POST /post/publish/status/fetch/`: processing, in the inbox, posted or failed, with the reason. |

Ticket (`<operation>.json`):

```json
{
  "operation": "21d1af6c-91ca-4d47-9ac9-17f4c1a0333d",
  "account": "<open_id>",
  "revision": "episode-revision",
  "expires_at": "2027-01-10T00:00:00Z",
  "request": {"action": "upload_draft", "sha256": "<sha256 of the mp4>"}
}
```

The fingerprint is the SHA-256 of the ticket; a ticket changed after preview is refused. An expired
ticket, a disabled action (`TT_ACTIONS`), another account or a changed file is refused before any
upload. An upload that stops halfway is left as `reconcile`, never retried on its own.

## TikTok app

1. Create an app at [developers.tiktok.com](https://developers.tiktok.com), platform **Desktop**.
2. Add **Login Kit** with the redirect URI `http://127.0.0.1:*/callback/`.
3. Add the **Display API** (`user.info.basic`, `user.info.profile`, `user.info.stats`, `video.list`)
   and, for writer mode, the **Content Posting API** (`video.upload`).
4. Until TikTok audits the app, it serves only the accounts added as its testers, and uploads stay
   private.

## Account access with OAuth

The operator helper runs on your machine, never in the image. Put the app's credentials in a private
folder:

```sh
mkdir -m 700 ~/.tiktok-mcp
printf '{"client_key":"...","client_secret":"..."}' > ~/.tiktok-mcp/client.json
uv run python oauth_operator.py login --mode owner --folder ~/.tiktok-mcp
```

The browser opens TikTok's consent page (PKCE, `S256`); the helper checks the granted scopes and the
account, stores the rotating grant in `authorized.json` and writes the access token to
`export/access`. It prints the account's `open_id` for `TT_OPEN_ID`.

Access tokens last 2 hours. Renew before they expire:

```sh
uv run python oauth_operator.py refresh --mode owner --folder ~/.tiktok-mcp
```

Each refresh replaces the refresh token; the old one stops working, so the helper always keeps the
newest. Use `--mode writer` on both commands to add `video.upload`.

## Docker and private HTTP

```sh
mkdir -m 700 secrets
openssl rand -hex 32 > secrets/mcp-token
cp ~/.tiktok-mcp/export/access secrets/access
TT_OPEN_ID=<open_id> docker compose up -d --build
```

The container runs as an unprivileged user on a read-only filesystem with no capabilities and no
published port: attach your gateway to its private network. The ledger lives in the `ledger` volume.

## Limits

- TikTok keeps at most 5 unposted drafts per user in 24 hours. The server refuses a sixth locally
  (`TT_LIMIT_DRAFTS`, default 5) before spending an upload.
- Upload init: 6 requests per minute per token; status: 30 per minute; reads: 600 per minute.
- A video up to 64,000,000 bytes goes in one chunk; a larger one in 64,000,000-byte chunks, the last
  carrying the rest. Files up to 4 GiB.
- The longest video an account may post depends on the account; TikTok checks it and reports
  `duration_check_failed` in `draft_status`.

## Development

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

Tests never reach TikTok: every upstream answer is faked.

## License

Apache 2.0.
