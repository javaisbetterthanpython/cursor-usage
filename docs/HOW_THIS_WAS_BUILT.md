# How this tool was built (a guide for the next LLM/engineer)

This is a reproducible recipe for rebuilding `cursor-usage` 0.3.0, following
the same layout as the sibling `claude-usage` and `codex-usage` projects. It
records how the Cursor dashboard protocol was discovered, including the
API-key attempts that led to using a local Cursor web session.

> Scope/ethics: this reads **your own** local Cursor session to query **your own**
> usage from Cursor's own servers. Don't use it against accounts you don't control.

## 1. The goal and the first wrong turn

Goal: "show my Cursor usage from the CLI." The obvious idea is to use a Cursor
**API key** (`crsr_…`). That's a dead end for usage:

- `GET https://api.cursor.com/v1/me` → `200` (key is valid, it's a *User* key).
- `GET https://api.cursor.com/v1/models` → `200`.
- Anything usage/spend/analytics (`/teams/daily-usage-data`,
  `/teams/filtered-usage-events`, `/analytics/team/*`) → `401 Invalid Team API Key`.

Conclusion: there are **two** key types. A *User/Agent* key (`crsr_…`) drives the
Agent/Background API only. Usage & spend live on the **Admin/Team API**, which
needs a different (team admin) key. If you only have a personal account, there is
**no API key** that returns your usage.

## 2. The insight: the dashboard uses a *session*, not an API key

The web dashboard at `cursor.com/dashboard` clearly shows usage, so an endpoint
exists — it's just gated differently. Probing:

- `GET https://cursor.com/api/usage?user=<id>` with the API key as a Bearer or
  cookie → `401 not_authenticated`. So it wants a real **session**, not the key.

Cursor authenticates the web app with a WorkOS session cookie named
`WorkosCursorSessionToken`. We need that token.

## 3. Finding the session token locally

The CLI collects credentials from every local source. It tries overrides
first (`CURSOR_SESSION_TOKEN` and the session file), then saved sign-ins from
macOS Keychain, `cursor-agent login`, and the optional OS keyring. Firefox
comes next, followed by the Cursor and Cursor Nightly state databases.
Within each group, the latest expiry comes first. The session file defaults
to `~/.config/cursor-usage/session` on macOS and Linux or
`%APPDATA%/cursor-usage/session` on Windows. `CURSOR_USAGE_SESSION_FILE`
overrides the path. On POSIX, the file must be private for reads. OS keyring
lookup waits up to five seconds.

On Linux, `cursor-agent login` saves credentials to `$XDG_CONFIG_HOME/cursor/auth.json`
or `~/.config/cursor/auth.json` by default. On Windows, the CLI tries
`%APPDATA%/cursor/auth.json` when available. The lookup uses `accessToken`.
On macOS, the Keychain lookup covers `cursor-agent login` sessions.

The JWT payload is the middle segment, encoded as base64url. App sessions
can have `type: "session"`, and Firefox dashboard cookies have `type: "web"`.
The `sub` claim provides the cookie ID when a source supplies only the JWT.

## 4. Cracking the cookie format

The cookie value is **not** just the JWT. Trying `/api/auth/me` with different
shapes:

| cookie value           | result                                   |
|------------------------|-------------------------------------------|
| `<jwt>`                | `204` (no identity)                       |
| `<numericUserId>::<jwt>` | `404 User not found`                    |
| `<sub>::<jwt>`         | **`200`** with `{email, id, sub, ...}`    |

So the format is `WorkosCursorSessionToken=<sub>::<jwt>`, where `<sub>` is the
JWT's `sub` claim (e.g. `user_01ABC…`). The `::` is sent URL-encoded as `%3A%3A`.

(Interesting wrinkle: `/api/usage` accepts both `numericUserId::jwt` and
`sub::jwt`, but `/api/auth/me` only accepts `sub::jwt`. Use `sub::jwt` — it works
for everything.)

## 5. The CSRF gotcha

The read endpoints (`GET /api/auth/me`, `GET /api/usage?user=…`) work with just
the cookie. The dashboard data is behind **POST** endpoints that add a CSRF
check:

- POST without an Origin header → `403 Invalid origin for state-changing request`.
- Add `Origin: https://cursor.com` → works.

## 6. The endpoints that matter

All on `https://cursor.com`, cookie `WorkosCursorSessionToken=<sub>::<jwt>`:

| method | path | purpose |
|--------|------|---------|
| GET  | `/api/auth/me` | identity: `email`, numeric `id`, `sub` |
| GET  | `/api/usage?user=<id>` | legacy request counter + `startOfMonth` (use for the billing-window start) |
| POST | `/api/dashboard/get-aggregated-usage-events` | per-model totals: `inputTokens`, `outputTokens`, `cacheReadTokens`, `cacheWriteTokens`, `totalCents` |
| POST | `/api/dashboard/get-filtered-usage-events` | per-event log + `totalUsageEventsCount` (paginate with `page`/`pageSize`) |
| POST | `/api/dashboard/get-current-period-usage` | current-cycle limits: `autoPercentUsed`, `apiPercentUsed`, included spend (`planUsage`) |
| GET  | `/api/usage-summary` | fallback cycle limits (older shape via `individualUsage.plan`) |

The aggregated and filtered event requests use this POST body.
```json
{"teamId": 0, "startDate": "<epoch_ms>", "endDate": "<epoch_ms>", "userId": <id>}
```
`get-filtered-usage-events` additionally takes `"page": 1, "pageSize": 1000`.
The current-period endpoint takes an empty JSON object.

Per-event entry (`usageEventsDisplay[]`) fields used here:
`timestamp` (ms string), `model`, `kind` (e.g. `USAGE_EVENT_KIND_INCLUDED_IN_ULTRA`),
`tokenUsage.{inputTokens,outputTokens,cacheReadTokens,cacheWriteTokens,totalCents}`,
`chargedCents`, `requestsCosts`, `isHeadless`, `owningUser`.

## 7. Turning the script into a package

`auth.py` accepts a raw JWT or a complete `sub::jwt` cookie with a literal or
URL-encoded separator. For Firefox, it copies `cookies.sqlite` and any
`cookies.sqlite-wal` into a private temporary directory, opens the copy in
read-only mode, and removes it after the query. It searches `moz_cookies`
for `WorkosCursorSessionToken` on `cursor.com`, `.cursor.com`, or
`www.cursor.com` across profiles. Firefox can store zero in the database
expiry column for session cookies, so the CLI uses the JWT's `exp` claim.

The CLI skips Agent API tokens, encrypted or undecodable values, and JWTs
that expire within 60 seconds. It calls `/api/auth/me` once per distinct JWT
until a response includes an account ID. HTTP 401 and 403 responses and missing
IDs fall through to the next candidate. The CLI reuses the successful identity
for reports that need an account ID. If all candidates fail, it prints one
status line per source and suggests `cursor-agent login`.

- **API client** (`api.py`) uses stdlib `urllib` and sends `Origin` with POST
  requests. `all_events` paginates until it reaches `totalUsageEventsCount`,
  receives an empty page, or hits the 1,000-page cap.
  Redirects are blocked so the cookie stays on `cursor.com`. HTTP errors
  report the status and endpoint, omitting the body.
- **Reporting** (`report.py`) uses the aggregated endpoint for the summary
  and the event log for CSV and per-day buckets grouped by local date.
- **CLI** (`cli.py`): default usage window from `startOfMonth`. The date flags
  are `--days`, `--month`, `--start`, and `--end`. `--by-day` and `--csv` share
  a paginated fetch with `--page-size`. `--format {plain,json,short}` selects
  summary, aggregated JSON, or a one-line cycle reading. `--json` is an alias
  for `--format json`. Short mode and `--limits-json` fetch cycle limits after
  the identity check.
  `--warn [N]` checks both cycle buckets at or above N% (default 70) after
  printing the requested output. Exit codes are 0 for success, 1 for a tripped
  threshold or an API or data error, and 2 for argument errors or when no
  session can be authenticated.

Cycle limits come from `POST /api/dashboard/get-current-period-usage`
(`planUsage`) or `GET /api/usage-summary` (`individualUsage.plan`).
`render_limits`, short output, and the warning check use the same
`autoPercentUsed` and `apiPercentUsed` fields for Composer / Auto and Other
models. Short and warning modes try the fallback when the primary response
has no usable percentage or unlimited status. Warnings use the reported
values before rounding and skip unlimited plans. The plain report uses `totalSpend`
or `used`, `limit`, and `remaining` for included dollars. These values are
in cents, and `remaining` defaults to `limit - used`, floored at zero. The
top-level `billingCycleEnd` accepts epoch milliseconds or ISO 8601, and
`isUnlimited` controls the unlimited display. Limits always refer to the
current billing cycle, independent of the selected usage window.

## 8. Cross-OS notes

- Keychain lookup is macOS-only. The optional `keyring` package supports
  OS credential stores. The SQLite state database and Firefox lookup use the
  standard library on all three platforms. Firefox lookup includes the standard
  profile locations and the Linux Snap location.
- Everything else (urllib, sqlite3, base64, csv) is stdlib and OS-agnostic.

## 9. How to re-verify quickly

Use the offline tests for routine checks. With an existing Cursor login,
these commands also let you check the cycle endpoints and the full report
once each. The CLI keeps the session in-process.

```bash
cursor-usage --format short
cursor-usage
```

## Reference links

- [Cursor dashboard](https://cursor.com/dashboard)
- [WorkOS AuthKit session documentation](https://workos.com/docs/authkit/sessions)
- [Sibling Claude CLI with the same package layout](https://github.com/javaisbetterthanpython/claude-usage)
- [Sibling Codex CLI with the same package layout](https://github.com/javaisbetterthanpython/codex-usage)
