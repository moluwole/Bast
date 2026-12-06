# Refuse cross-site requests (CSRF)

Cross-site request forgery (CSRF) is a page on one site making a user's browser send a request to
another site. The request carries whatever trust the browser holds for that user, such as a cookie, and
the attacker does not need to know it.

Bast has a guard for this, and it is on by default. It refuses a state-changing request that a browser
marks as sent from another site, before any action runs. Servers, command-line tools, AI clients and
pages on the app's own origin are not affected.

## When CSRF applies to a Bast app

Bast sets no cookies. It reads credentials only from headers: `Authorization: Bearer` for access tokens
and personal MCP tokens, and `X-API-Key` for API keys. A browser never adds those headers by itself, and
Bast's [CORS](cors.md#no-credentials-no-cookies) never lets a page on another origin send cookies. So a
Bast app on its own gives a forged request nothing to spend.

An app can still add trust that the browser carries for its user. The guard is there for these cases:

1. **A caller step of your own that reads a cookie.** A cookie goes with every request the browser
   sends to your app, even one another site started.
2. **An auth proxy in front of the app**, such as oauth2-proxy, whose cookie session becomes an identity
   header the app trusts.
3. **An app on `localhost` or an intranet** whose public actions rely on who can reach the network. A
   page on any site, opened by a user on that network, can send requests to it.

If none of these applies, the guard costs you nothing: no request your clients send is refused.

## What the guard checks

The guard reads two headers that browsers add: `Origin`, the origin of the page that sent the request,
and `Sec-Fetch-Site`, which says whether that page is on the same origin, the same site or another site.
It decides each request in this order, and the first rule that applies wins:

1. **A safe method** (`GET`, `HEAD` or `OPTIONS`) passes.
2. **`Origin` or `Sec-Fetch-Site` sent more than once** is refused. Bast does not guess which value is
   meant.
3. **An `Authorization` or `X-API-Key` header**, with any value, passes. A browser sends one of these to
   another origin only after CORS approved a preflight, and that request carries no cookies, because Bast
   never sends `Access-Control-Allow-Credentials`. So bearer and API-key callers keep working, a page on
   another origin included.
4. **A trusted `Origin`** passes. Trusted origins are:
    - the origin of `APP_URL`;
    - an origin that an exact or pattern entry of `CORS_ALLOWED_ORIGINS` matches. A lone `*` there trusts
      nothing;
    - an origin that an entry of `CSRF_TRUSTED_ORIGINS` matches.

    An `Origin` of `null`, or one that is not a plain `http` or `https` origin, is never trusted.
5. **`Sec-Fetch-Site`** passes when it is `same-origin`, or `none` (the user typed the address or used a
   bookmark). Any other value, `same-site` and `cross-site` included, is refused.
6. **`Origin` without `Sec-Fetch-Site`** is refused, `null` and unreadable values included. Older browsers
   send this.
7. **Neither header** passes. That is a server, a CLI, an AI client or a very old browser.

The guard reads only headers. It never reads the request body.

## What a refusal looks like

A refused request gets a `403` with the usual error body:

```json
{"error": {"code": "forbidden", "message": "Cross-site request refused", "details": null}}
```

No action runs. Bast logs one line at `INFO` on the `bast` logger with the method, the path and the
`Origin`, and no other header.

A refused request still goes through CORS, so it carries the CORS headers when its origin is allowed, and
the page can read why it was refused. With the [`observability`](../deployment/observability.md) feature
on, it gets a request id, a span and a duration. The span has no `http.route`, because the request is
refused before routing. Your own [request middleware](../features/middleware.md) never sees a refused
request.

## Which paths it covers

| Path | Guarded |
|---|---|
| REST, under `/api` | Yes |
| GraphQL, `/graphql` | Yes. GraphiQL is a `GET`, so it is not affected |
| Storage links, under `/storage` | Yes, when the app has the `storage` feature. A browser upload to a local disk is a `PUT` |
| The AI tool door, `/mcp` | No. It has its own stricter check and accepts only the origin of `APP_URL`; see [AI tool door](../features/mcp.md#security-considerations) |
| `/health` | No |
| Any other path, such as an OAuth endpoint a feature module adds | No |

An OAuth token endpoint is left out on purpose: browser-based OAuth clients call it from another origin
with a form body, and it authenticates them without cookies.

## Where it runs

The guard is [request middleware](../features/middleware.md). It is the last, innermost, feature
middleware, after built-in CORS and after the middleware of every feature module, `observability`
included. Your own middleware (`middleware=`) runs inside it. While the guard is on, it is in
`app.middleware` as `bast.csrf.CrossSiteGuard`.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `CSRF_PROTECTION` | `true` | Refuse state-changing requests a browser marks as cross-site. `false` installs no guard. |
| `CSRF_TRUSTED_ORIGINS` | empty | Extra origins whose pages may send state-changing requests without credentials. Comma-separated, or a JSON list. |

Both are read when the app starts. They are also in the [settings reference](../reference/settings.md#csrf).

## Trust another origin

A page on another site that calls a public action without credentials is refused. A partner's sign-up
form that posts to your app is an example. To allow it, list the partner's origin:

```sh
CSRF_TRUSTED_ORIGINS=https://partner.example.com
```

`CSRF_TRUSTED_ORIGINS` takes the same forms as `CORS_ALLOWED_ORIGINS`: an exact origin such as
`https://partner.example.com`, or a pattern such as `https://*.partner.example.com`. The same entries are
refused at start-up, with a `ConfigurationError` that names `CSRF_TRUSTED_ORIGINS` and the entry (see
[What start-up refuses](cors.md#what-start-up-refuses)). A pattern under a shared-hosting domain, such as
`https://*.github.io`, is refused: it would let strangers' pages send state-changing requests.

A lone `*` is refused too. Trusting every origin is the same as turning the guard off, so do that instead
(below).

You do not need to list an origin that is already in `CORS_ALLOWED_ORIGINS` as an exact origin or a
pattern: the guard trusts those. It does not trust `CORS_ALLOWED_ORIGINS=*`.

### A front end with `CORS_ALLOWED_ORIGINS=*`

With `*`, a front end on another origin that calls a public action without a token is refused with a
`403`. Sign-in, registration and password reset are public actions, and so is an upload to a storage
link. To fix it, list the front end's origin in `CORS_ALLOWED_ORIGINS` or in `CSRF_TRUSTED_ORIGINS`:

```sh
CORS_ALLOWED_ORIGINS=https://app.example.com
# or keep * for reading, and trust the front end for state-changing requests
CORS_ALLOWED_ORIGINS=*
CSRF_TRUSTED_ORIGINS=https://app.example.com
```

Restart the app after you change either setting.

## Turn it off

```sh
CSRF_PROTECTION=false
```

Bast then installs no guard. Turn it off only if every caller sends a credential header or is not a
browser, and the app trusts nothing a browser carries for its user. With the guard off, a bad
`CSRF_TRUSTED_ORIGINS` entry is not checked.

## What changed

Before the guard, a browser on another site could send a state-changing request without credentials to
a public action, and the action ran. A plain HTML form that posts to your app, or a `fetch` with
`mode: "no-cors"`, are examples. Now that request is refused with a `403`.

Servers, CLIs, AI clients, pages on the app's own origin and callers that send a bearer token or an API
key are unaffected. To let a partner site's pages call your public actions, list its origin in
`CSRF_TRUSTED_ORIGINS`. An app with `CORS_ALLOWED_ORIGINS=*` whose front end calls sign-in, registration
or password reset without a token is affected: list the front end's origin in `CORS_ALLOWED_ORIGINS` or
`CSRF_TRUSTED_ORIGINS` ([how](#a-front-end-with-cors_allowed_origins)). See the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).

## Verify it

This app has one public action, `Subscribe` (`policy = "public"`), served at `POST /api/subscribe`.
Send a request the way a page on another site would:

```sh
curl -si -X POST http://127.0.0.1:8000/api/subscribe \
  -H "Origin: https://evil.example" \
  -H "Sec-Fetch-Site: cross-site" \
  -H "Content-Type: application/json" \
  -d '{"email": "ada@example.com"}'
```

The guard refuses it, and the action does not run:

```text
HTTP/1.1 403 Forbidden
content-type: application/json

{"error":{"code":"forbidden","message":"Cross-site request refused","details":null}}
```

Send it again without the `Origin` and `Sec-Fetch-Site` headers, as a server would. The guard lets it
through, and the action runs:

```text
HTTP/1.1 200 OK
content-type: application/json

{"subscribed":"ada@example.com"}
```

## Troubleshooting

| You see | Cause |
|---|---|
| `403` `Cross-site request refused` from a page on another origin | The page sends no credential header and its origin is not trusted. Add it to `CORS_ALLOWED_ORIGINS` (if it also needs to read responses) or to `CSRF_TRUSTED_ORIGINS`. |
| `403` `Cross-site request refused` from your own page, in an older browser | The browser sends `Origin` but not `Sec-Fetch-Site`, and `APP_URL` is not your page's origin. Set `APP_URL` to the address the app is served at. |
| `403` `Cross-site request refused` with `CORS_ALLOWED_ORIGINS=*` | A lone `*` trusts no origin. List the front end's origin in `CORS_ALLOWED_ORIGINS` or `CSRF_TRUSTED_ORIGINS` ([how](#a-front-end-with-cors_allowed_origins)). |
| The app stops at start-up with `CSRF_TRUSTED_ORIGINS entry ... is not valid` | An entry is in a form start-up refuses, or is `*`. |
| `403` `Origin not allowed` from `/mcp` | That is the AI tool door's own check, not this guard. It accepts only the origin of `APP_URL`. |

## Related

- [Call Bast from a browser (CORS)](cors.md)
- [Auth](../features/auth.md#security-considerations)
- [Middleware](../features/middleware.md)
- [Settings reference](../reference/settings.md#csrf)
