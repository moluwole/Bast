# Not in Bast yet

This page is the one place that lists what Bast does not have. It has two parts: what is planned
but not built, and what Bast does not do and has no plan on this page to do. Nothing here is a
promise or a date. If a page elsewhere in these docs describes something as working, it works today.

## Planned, not built

| Planned | What exists today |
|---|---|
| **Notifications** (a feature for telling users about events, on top of mail and jobs) | Nothing. Send [mail](../features/mail.md) from an action, or queue a [job](../features/jobs.md). |
| **Reports** (a feature for building and delivering reports) | Nothing. Write an action that returns the data, or a [scheduled job](../features/scheduling.md) that produces it. |
| **Revoking an API key** (an action to list and revoke a user's keys) | Delete the key's row from a script; a deleted key is refused on its next use. See [Manage API keys and roles](../how-to/api-keys-and-roles.md). |
| **Approval and OAuth for the tool door** (a pending-approval step for mutating tools, OAuth sign-in for MCP clients) | The [`mcp` feature](../features/mcp.md) serves marked actions as tools now; a mutating tool runs straight away, and a client uses a [personal MCP token](../features/mcp-tokens.md), an access token or an API key. See [AI safety](../ai-safety.md). |
| **A per-address flood guard** on the middleware API, and **limiting of failed credentials** (a bad bearer token or API key is refused with `401` before the limiter runs and is not counted) | The [`rate_limits` feature](../features/rate-limiting.md) limits actions. Limit floods and repeated bad credentials at the proxy. |
| **Counting only failed sign-ins** for the per-email limits on `login` and `request_password_reset`, so a stranger who knows an email cannot lock its owner out | The built-in limits count every attempt. Override them to count the email per address ([the built-in auth limits](../features/rate-limiting.md#the-built-in-auth-limits)). |

Only nine features exist: `database`, `auth`, `organizations`, `audit`, `jobs`, `mail`,
`storage`, `mcp` and `rate_limits`.

## Not part of Bast

For each, the way to get the result today.

| Bast does not have | Use instead |
|---|---|
| **CORS handling.** No CORS headers; a preflight request gets a 405. | Add Starlette's `CORSMiddleware` as request middleware, `Middleware(CORSMiddleware, ...)` (see [Middleware](../features/middleware.md#what-builds-on-this)), or answer preflight requests and add the headers at the proxy. |
| **Sessions and cookies.** | Bearer tokens: a short-lived access token and a rotating refresh token, or an API key. See [Auth](../features/auth.md). |
| **OAuth or single sign-on.** | The `auth` feature has its own accounts (email and password) and API keys. Federated login is not provided. |
| **Email verification.** Registering does not send a confirmation mail. | Password reset by mail exists (with `mail` on). Anything beyond that is yours to build in an action. |
| **WebSockets or GraphQL subscriptions.** GraphQL has queries and mutations only. | Poll, or run a separate real-time service. |
| **Templating, views or static files.** Bast serves APIs. | Serve a frontend from your own server, in front of Bast. |
| **Caching.** | Cache in your own code, or at the proxy. |
| **Internationalisation.** Messages are in English. | Translate in your client. |
| **A test client.** | Test the app over HTTP with `httpx` and an ASGI transport. See [Testing](../testing/index.md). |
| **Structured logging, metrics or tracing.** Bast uses Python's `logging`. | Configure handlers and formatters yourself. See [Logging and health checks](../deployment/observability.md). |
| **A deep health check.** `GET /health` is liveness only. | Your own check; see [the health endpoint](../deployment/observability.md#the-health-endpoint). |

## Smaller limits

Behaviours worth knowing before you depend on Bast are on [Known limitations](../limitations.md). A few
that people ask about:

- Jobs have no priorities. Delivery is at least once. The Redis queue needs one Redis or Valkey 7+
  server, not a cluster.
- GraphQL has depth, root-field and relation-load limits, and no finer cost analysis.
- `field(hidden=True)` keeps a field out of outputs and list filters. A model exposed for create or
  update still accepts it as input.
- A key cannot be rotated without invalidating tokens, queued jobs and storage links: see
  [Configuration and secrets](../deployment/configuration.md#rotating-app_key).
- Bast 2 is `2.0.0.dev0`, not on PyPI, and may change before 2.0.0.

## Asking for something

Open an issue that describes the problem you want solved, before describing a solution. See
[Contributing](contributing.md#suggest-a-feature).

## Related

- [Known limitations](../limitations.md)
- [FAQ](faq.md)
- [Releases](releases.md)
