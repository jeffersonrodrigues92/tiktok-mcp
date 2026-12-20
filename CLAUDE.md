# tiktok-mcp

Standalone MCP server, published as an open-source repository. Pinned by commit in a private engine that consumes it
(`tiktok=` in its platform script), so every change here is re-validated there before it is used.

## Branches

- **`develop` first, always.** Every change is integrated into `develop`, tested locally (`uv run pytest`,
  `uv run ruff check .`, `uv run ruff format --check .`, and the consumer's validation when its pin moves) and only
  then promoted to `main`. `develop` and `main` stay up to date: after each promotion both point at the same
  commit, and anything that reaches `main` another way is merged back into `develop` the same day.
- Sign commits (`git commit -S`); never rewrite published history.

## Rules

- English everywhere: code, identifiers, tests, commits, docs.
- Public repository: no credentials, account ids, private paths or channel data in code, tests, docs or history.
  Credentials are read from files at call time and never logged.
- Reads are read-only; any write runs only from an operator-approved ticket, is idempotent by receipt, and is refused
  when the approval, account or media does not match. Never widen what a write can do without saying so.
- Tests never reach the real API: upstream answers are faked.
