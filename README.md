# TikTok MCP

A standalone Model Context Protocol server for one TikTok account: its profile and video numbers, and
individually approved uploads, either to the account's **drafts** or as a **private post** with its
caption. It exposes **8 tools** across two modes. The default mode is read-only.

It can never publish publicly, delete or change a posted video. A draft lands in the TikTok app's
inbox and the account owner posts it there. A private post goes to the profile visible only to the
owner (`SELF_ONLY`, fixed in the code, never an argument), who widens it in the app.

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

`--mode writer` adds the two writes. A write needs a **ticket**: a JSON file an operator places in
`TT_APPROVALS`, never something a client can create through MCP. The video must sit in `TT_MEDIA`
under its SHA-256, and the hash is checked again before sending.

| Tool and arguments | What it does |
|---|---|
| `tiktok_preview_action(account, operation)` | Shows the ticket and its fingerprint. Contacts nothing. |
| `tiktok_execute_approved(account, operation, fingerprint)` | Sends the video to the account's drafts: `POST /post/publish/inbox/video/init/`, then the chunks with `PUT upload_url`. |
| `tiktok_action_receipt(account, operation)` | The local record: `absent`, `complete`, `refused` or `reconcile`, the last two with `failure` (`stage`, `cause`, `publish_id`). A repeated execute returns it without uploading again. |
| `tiktok_post_private(account, operation, fingerprint)` | Posts the video with the ticket's caption, visible only to the owner: `POST /post/publish/creator_info/query/` (refused unless `SELF_ONLY` is offered), `POST /post/publish/video/init/` with `privacy_level: SELF_ONLY`, then the chunks with `PUT upload_url`. |
| `tiktok_draft_status(account, publish_id)` | `POST /post/publish/status/fetch/` for a draft or a post: processing, in the inbox, posted or failed, with the reason. |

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

A private post's ticket carries the approved caption (TikTok's `title`, at most 2200 UTF-16 units,
refused if longer), whether the video is AI-generated (`is_aigc`) and its length in seconds
(`duration_sec`, refused when longer than the creator's `max_video_post_duration_sec`). There is no
privacy field: a ticket with one is refused.

```json
"request": {
  "action": "post_private",
  "sha256": "<sha256 of the mp4>",
  "caption": "The approved caption #tag",
  "is_aigc": true,
  "duration_sec": 59.5
}
```

Each tool executes only its own action (`upload_draft` with `tiktok_execute_approved`, `post_private`
with `tiktok_post_private`), and only when it is listed in `TT_ACTIONS`. Comments, duets and stitches
follow what the creator set in the app; brand-content toggles are off.

The fingerprint is the SHA-256 of the ticket; a ticket changed after preview is refused. An expired
ticket, a disabled action (`TT_ACTIONS`), another account or a changed file is refused before any
upload.

An operation that did not finish keeps where it stopped, and is never retried on its own:

| `state` | `failure.stage` | Meaning |
|---|---|---|
| `refused` | `init_refused` | TikTok answered the init with an error. Nothing was sent, no draft or post exists; a new ticket may try again. |
| `reconcile` | `transfer_failed` | The init was accepted and a chunk failed. Settle it with `tiktok_draft_status` and `failure.publish_id`. |
| `reconcile` | `unknown` | No clear answer (transport failure, a gateway error, the process died), or an operation recorded before causes were kept. |

`failure.cause` holds only the HTTP status and TikTok's error code (`[a-z_]`, up to 64 characters),
never a token, an upload URL or a response body.

## TikTok app

1. Create an app at [developers.tiktok.com](https://developers.tiktok.com), platform **Desktop**.
2. Add **Login Kit** with the redirect URI `http://127.0.0.1:*/callback/`.
3. Add the **Display API** (`user.info.basic`, `user.info.profile`, `user.info.stats`, `video.list`)
   and, for writer mode, the **Content Posting API** (`video.upload`, and `video.publish` with
   **Direct Post** turned on in the product's configuration).
4. Until TikTok audits the app, it serves only the accounts added as its testers, and every post is
   restricted to `SELF_ONLY`, which is all `tiktok_post_private` ever asks for. TikTok's
   [Content Sharing Guidelines](https://developers.tiktok.com/doc/content-sharing-guidelines) add
   two limits for an unaudited app: at most 5 posting users per 24 hours, and the posting account
   must itself be set to private at the time of posting (otherwise
   `unaudited_client_can_only_post_to_private_accounts`). To show a post later, the owner makes the
   account public and sets the post to Everyone in the app.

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
newest. Use `--mode writer` on both commands to add `video.upload` (drafts), or `--mode publisher` to
add `video.upload` and `video.publish` (drafts and private posts). A grant is refreshed only in the
mode it was issued for (`Scope mismatch` otherwise): moving from writer to publisher takes a new
`login --mode publisher`, after Direct Post is turned on in the app.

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
- Drafts and private posts share that local 24-hour limit; a `refused` operation does not count. TikTok also caps direct posts per creator
  (typically about 15 in 24 hours, shared across apps).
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
