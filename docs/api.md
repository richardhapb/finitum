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
- **Lifecycle.** Optional expiry (1-3650 days). Revoking is immediate and keeps
  the row so audit entries still point at it. At most 20 active keys per user.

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

## Audit log

Every write, whether from the browser or a key, adds an entry to `audit_log`
in the same database transaction as the change:

- `actor_type` (`session` or `api_key`) and `api_key_id`
- `action` (e.g. `expense.update`, `category.recategorize`, `api_key.revoke`)
- `entity_type` / `entity_id`
- `before` / `after` JSON snapshots
- `ip` and `user_agent`

Read it with `GET /audit` (filters: `action`, `entity_type`, `entity_id`,
`api_key_id`). There is no endpoint that edits or deletes entries.

The recorded IP honors `CF-Connecting-IP` and then `X-Real-IP` only when the
direct peer is a loopback or private address (your reverse proxy). Make sure
your proxy overwrites those headers.
