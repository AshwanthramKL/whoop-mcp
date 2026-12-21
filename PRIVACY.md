# Privacy

The WHOOP MCP server runs **entirely on your local machine**. It is not
a hosted service. No telemetry leaves your computer.

## What this server reads

- Your WHOOP OAuth tokens from `~/.whoop-mcp-server/tokens.json`
  (encrypted with a key at `~/.whoop-mcp-server/.encryption_key`).
- Cached WHOOP records from `~/.whoop-mcp-server/whoop.db` (SQLite).
- Environment variables `WHOOP_CLIENT_ID`, `WHOOP_CLIENT_SECRET`,
  `WHOOP_DB_PATH` (optional), and the `WHOOP_LOG_*` variables.

## What this server writes

- New WHOOP tokens (encrypted) on refresh.
- WHOOP record/snapshot rows in the local SQLite cache.
- Sync audit rows in `sync_runs`.
- Health-check sentinel rows in a `_health` table (immediately deleted).
- Log lines on stderr and to
  `~/.whoop-mcp-server/logs/whoop-mcp.log` (rotating, 5 backups of ~1 MB
  each, disable with `WHOOP_LOG_FILE=""`).
- Optional exports, only to paths you explicitly pass to
  `export_whoop`.
- Optional Markdown/Obsidian daily notes, only inside the directory you
  explicitly pass to `sync_whoop_notes` / `whoop-mcp-sync-notes` or
  configure via `WHOOP_NOTES_DIR`.

## What this server sends over the network

- OAuth refresh POSTs to `https://api.prod.whoop.com/oauth/oauth2/token`
  (and optional revoke DELETEs to
  `https://api.prod.whoop.com/developer/v2/user/access` when you run
  `whoop-mcp-oauth --revoke`).
- Authenticated `GET` requests to the WHOOP v2 API at
  `https://api.prod.whoop.com/developer/v2`.
- When calling `health_check(live=True)` (and unless
  `WHOOP_UPDATE_CHECK=false`), an unauthenticated `GET` to
  `https://pypi.org/pypi/whoop-mcp/json` to check whether a newer
  release is available.
- When you manually run `whoop-mcp-install-skills` (without `--source`),
  unauthenticated `GET`s to `raw.githubusercontent.com` to fetch the
  bundled skill files.

No WHOOP data, identifiers, tokens, or telemetry ever leave your machine
to any third-party service, analytics backend, crash reporter, or ad
network. There is no webhook endpoint and no inbound network socket by
default (optional `--transport streamable-http` binds only to
`127.0.0.1` unless you explicitly override `--host`).

## What this server does NOT log

- Access tokens, refresh tokens, OAuth client secret.
- The encryption key or its filename contents.
- Raw WHOOP response bodies.
- Full URLs with query parameters that might contain sensitive tokens.
- User email addresses as structured log fields (they may appear in
  cached data, but not in log lines).

Log lines do include: endpoint paths (`/cycle`, `/activity/sleep`),
HTTP status codes, record counts, timing, IDs of records
upserted / retrieved, and high-level event names
(`sync_start`, `api_retry`, `health_check`, …).

## How to delete everything

```
rm -rf ~/.whoop-mcp-server
```

That removes tokens, encryption key, cache, logs, and all derived
artifacts. Your WHOOP account on whoop.com is unaffected.

## Scope of access

The OAuth scopes requested are the read-only set:

- `read:profile`
- `read:body_measurement`
- `read:cycles`
- `read:recovery`
- `read:sleep`
- `read:workout`
- `offline` (for refresh tokens)

The server has no write access to your WHOOP account and no way to
modify data on WHOOP's side.

## Export behavior

`export_whoop` writes flat record rows (CSV / JSONL / Parquet) to a
path you provide. The exported file contains your raw fitness data and
should be protected like any other sensitive file — the server does
not add extra encryption, set `chmod 600`, or upload the export
anywhere.
