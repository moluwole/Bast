# Not in Bast yet

This page is the one place that lists what Bast does not have. It has two parts: what is planned
but not built, and what Bast does not do and has no plan on this page to do. Nothing here is a
promise or a date. If a page elsewhere in these docs describes something as working, it works today.

## Planned, not built

| Planned | What exists today |
|---|---|
| **Live push, per-user preferences and pruning for notifications** (a notification reaching an open browser or phone, a user switching a kind off, old rows removed) | The [`notifications` feature](../features/notifications.md) sends mail and keeps an in-app list that clients poll. It raises [events](../features/events.md) to build a push on, has no preferences, and never deletes a row: prune with a [scheduled job](../features/scheduling.md). |
| **Report exports and scheduled reports** (a report as a file, and reports delivered to recipients on a schedule) | The [`reports` feature](../features/reports.md) answers a report as rows or series. Call `Report.run` from a [scheduled job](../features/scheduling.md) and write the file yourself. |
| **Approval for the tool door** (a pending-approval step for mutating tools) | The [`mcp` feature](../features/mcp.md) serves marked actions as tools now; a mutating tool runs straight away. MCP clients sign in with [OAuth](../features/mcp-oauth.md), a [personal MCP token](../features/mcp-tokens.md), an access token or an API key. See [AI safety](../ai-safety.md). |
| **A per-address flood guard** on the middleware API, and **limiting of failed credentials** (a bad bearer token or API key is refused with `401` before the limiter runs and is not counted) | The [`rate_limits` feature](../features/rate-limiting.md) limits actions. Limit floods and repeated bad credentials at the proxy. |
| **Counting only failed sign-ins** for the per-email limits on `login` and `request_password_reset`, so a stranger who knows an email cannot lock its owner out | The built-in limits count every attempt. Override them to count the email per address ([the built-in auth limits](../features/rate-limiting.md#the-built-in-auth-limits)). |

Only eighteen features exist: `observability`, `database`, `auth`, `organizations`, `audit`, `jobs`, `mail`,
`storage`, `notifications`, `mcp`, `oauth`, `realtime`, `views`, `rate_limits`, `cache`, `reports`, `ai` and `search`.

## Not part of Bast

For each, the way to get the result today.

| Bast does not have | Use instead |
|---|---|
| **Cookies on the API.** The [cookie sign-in](../features/sign-in.md) is for pages only; `/api`, `/graphql` and `/mcp` never read the cookie. | Bearer tokens: a short-lived access token and a rotating refresh token, or an API key. See [Auth](../features/auth.md). |
| **Federated login for people** (sign in with Google, GitHub, SAML). | The `auth` feature has its own accounts (email and password) and API keys. MCP clients such as ChatGPT sign in to the app with [OAuth](../features/mcp-oauth.md), with the app as the authorization server; people do not sign in through an outside provider. |
| **Live queries, `@defer`/`@stream`, and GraphQL subscriptions over HTTP** (server-sent events or multipart). [GraphQL subscriptions](../features/graphql-subscriptions.md) are served over a WebSocket only, with `realtime`, and filter by `id` only. | Subscribe over the WebSocket at `/graphql`, and filter in the client or declare an event for the case you need. |
| **The older `subscriptions-transport-ws` protocol** (subprotocol `graphql-ws`). | The `graphql-ws` library (`graphql-transport-ws`), which Apollo Client, urql and GraphiQL use. |
| **Replay and delivery guarantees for pushes and GraphQL subscription events.** A push goes to whoever is connected and subscribed at that moment, and is not kept. | Read the current state when a client connects (a `call`, a query, or REST), then subscribe. See [what delivery promises](../features/realtime.md#what-delivery-promises). |
| **A frontend build pipeline** (bundling, minifying, hot reload). The [`views` feature](../features/views.md) renders Jinja2 templates and serves the static files you give it. | Build assets with your own tools into `static/`, or serve a separate frontend in front of Bast. |
| **Caching of writes, of raw SQL changes, and of GraphQL results that hold records.** The [`cache`](../features/cache.md) feature caches reads only, sees ORM writes but not raw SQL, and runs a record-shaped result uncached on GraphQL. | Invalidate by hand after raw SQL (`cache.invalidate`), or cache at the proxy. |
| **Internationalisation.** Messages are in English. | Translate in your client. |

## Smaller limits

Behaviours worth knowing before you depend on Bast are on [Known limitations](../limitations.md). A few
that people ask about:

- Jobs have no priorities. Delivery is at least once. The Redis queue needs one Redis or Valkey 7+
  server, not a cluster.
- GraphQL has depth, root-field and relation-load limits, and no finer cost analysis.
- Bast 2 is `2.0.0a1`, an alpha, and may change before 2.0.0 ([API stability](stability.md)).

## Asking for something

Open an issue that describes the problem you want solved, before describing a solution. See
[Contributing](contributing.md#suggest-a-feature).

## Related

- [Known limitations](../limitations.md)
- [FAQ](faq.md)
- [Releases](releases.md)
