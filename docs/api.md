# Programmatic access: API keys and the audit log

Finitum's HTTP API is the same one the web app uses. Scripts and agents
authenticate with an **API key** instead of the browser cookie.

## API keys

Create one in **Profile -> API Keys** (or `POST /api-keys` from a logged-in
browser session). The full key is shown once:

```
fin_<prefix>_<secret>
```

Send it as a bearer token:

```sh
curl -H "Authorization: Bearer $FINITUM_API_KEY" https://your-instance/api/expenses?limit=10
```

- **Scopes.** `read` lets a key read; `write` lets it create, edit, delete and
  restore transactions and manage categories. A write key always also reads.
- **Account endpoints are off limits to keys.** Keys cannot list, create or
  revoke keys, nor change the profile (`PATCH /me`): those need the browser
  session, so a leaked key cannot mint itself a replacement.
- **Storage.** Only the SHA-256 of the secret is stored. The `prefix` is public
  and identifies the key in lists and the audit log.
- **Lifecycle.** Optional expiry (1-3650 days; the UI defaults to 90). Revoking
  is immediate and keeps the row so audit entries still point at it. At most 20
  active keys per user.
- **Trimmed views.** For keys, `GET /me` omits the email and the ingest address,
  and `GET /audit` omits IPs and user agents.

## Endpoints available to keys

| Method | Path | Scope |
| --- | --- | --- |
| GET | `/me`, `/categories`, `/expenses`, `/expenses/{id}`, `/transferences`, `/transferences/{id}`, `/summary`, `/audit` | read |
| POST | `/expenses`, `/transferences` | write |
| PATCH | `/expenses/{id}`, `/transferences/{id}` | write |
| DELETE | `/expenses/{id}`, `/transferences/{id}` (soft delete) | write |
| POST | `/expenses/{id}/restore`, `/transferences/{id}/restore` | write |
| POST / PATCH / DELETE | `/categories`, `/categories/{id}`, `/categories/{id}/reset`, `/categories/recategorize` | write |

List endpoints take `limit`, `offset`, `since`, `until` (ISO 8601; `until` is
exclusive), `category_id` and `q` (case-insensitive text match on the commerce
or recipient). `GET /summary?since=&until=` returns totals per category and
currency.

Deletes are **soft**: the row is hidden from every read and can be restored.

Inputs are bounded: amounts must be finite, greater than 0 and at most 1e15;
names (commerce, recipient, category) at most 200 characters; descriptions
2000; at most 200 keywords of 100 characters per category.

## Audit log

Every write adds an entry to `audit_log` in the same database transaction as
the change, whether it comes from the browser (`session`), an API key
(`api_key`) or a forwarded bank email (`ingest`):

- `actor_type` and `api_key_id`
- `action` (e.g. `expense.update`, `category.recategorize`, `api_key.revoke`)
- `entity_type` / `entity_id`
- `before` / `after` JSON snapshots
- `ip`, `peer_ip` and `user_agent`

Bulk category operations (recategorize, deleting a custom category) add one
`<expense|transference>.recategorize` entry per moved transaction, so
`GET /audit?entity_type=expense&entity_id=N` shows a record's full history.

On PostgreSQL a trigger rejects UPDATE, DELETE and TRUNCATE on `audit_log`.
Downgrading the migration refuses to run while audit entries or soft-deleted
rows exist, unless `FINITUM_ALLOW_AUDIT_DROP=1` is set.

Read it with `GET /audit` (filters: `action`, `entity_type`, `entity_id`,
`api_key_id`). There is no endpoint that edits or deletes entries.

### Client IP behind a proxy

`peer_ip` is the address that connected to the app. To also record the
original client in `ip`, set `TRUSTED_PROXY_IP_HEADER` to the one header your
proxy sets (`X-Real-IP` for plain nginx, `CF-Connecting-IP` behind
Cloudflare). It is honored only when the peer is in `TRUSTED_PROXY_CIDRS`
(default: loopback and private ranges) and the value parses as an IP. Your
proxy must overwrite that header on every request, otherwise clients can
choose the logged address. Off by default.

`peer_ip` is what the ASGI server reports. Granian (used by the compose files)
reports the real socket peer; uvicorn rewrites it from `X-Forwarded-For` when
the peer is 127.0.0.1 unless started with `--no-proxy-headers`, so use that
flag if you run uvicorn behind a local proxy.

## MCP server

[finitum-mcp](https://github.com/richardhapb/finitum-mcp) exposes these
endpoints as MCP tools for AI agents.
