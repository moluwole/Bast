# Refuse cross-site requests (CSRF)

Cross-site request forgery (CSRF) is a page on one site making a user's browser send a request to
another site. The request carries whatever trust the browser holds for that user, such as a cookie, and
the attacker does not need to know it.

Bast has a guard for this, and it is on by default. It refuses a state-changing request that a browser
marks as sent from another origin, before any action runs. Another origin includes a sibling subdomain
of the same site: a page at `https://www.example.com` is another origin to an app at
`https://api.example.com`. Servers, command-line tools and AI clients are not affected, and neither are
pages on the app's own origin, as long as `APP_URL` is set to that origin (an older browser that sends
no `Sec-Fetch-Site` relies on it).

## When CSRF applies to a Bast app

Bast's API sets and reads no cookies. (The [`views` feature](../features/views.md)'s pages do: they have
their own checks, a CSRF token on every form on top of this guard's rules, and the API never accepts their
cookie.) The API reads credentials only from headers: `Authorization: Bearer` for access tokens
and personal MCP tokens, and `X-API-Key` for API keys. A browser never adds a bearer token or an API key
by itself. So a Bast app on its own gives a forged request nothing to spend.

A browser does add one kind of `Authorization` header by itself: HTTP authentication (`Basic`, `Digest`,
`Negotiate` or `NTLM`), for a site the user signed in to that way, such as an intranet behind a proxy that
asks for a password. The guard does not count those as credentials.

CORS does not stop a cookie. Bast never sends `Access-Control-Allow-Credentials`, so a page on another
origin cannot send a cookie-carrying request that needs a preflight, nor read any answer sent with
cookies (see [CORS](cors.md#no-credentials-no-cookies)). But a plain HTML form post, or a `fetch` with
`mode: "no-cors"`, needs no preflight, and the browser can attach the user's cookies to it.

An app can still add trust that the browser carries for its user. The guard is there for these cases:

1. **A caller step of your own that reads a cookie.** The browser can attach that cookie to a request
   another site's page started.
2. **An auth proxy in front of the app**, such as oauth2-proxy, whose cookie session becomes an identity
   header the app trusts. The guard covers this only if that header is not a credential the guard lets
   through. If the proxy turns the user's cookie session into an `Authorization: Bearer` or `X-API-Key`
   header (oauth2-proxy's `pass_authorization_header`, for example), the guard cannot tell that request
   from an API caller's, and lets it through. Have the proxy pass the identity in a different header, such
   as `X-Forwarded-User`, read by a caller step of your own, or have the proxy check `Origin` itself.
3. **An app on `localhost` or an intranet** whose public actions rely on who can reach the network. A
   page on any site, opened by a user on that network, can send requests to it.

If none of these applies, the guard costs you nothing: no request your clients send is refused.

With `CORS_ALLOWED_ORIGINS=*`, every page may send `Authorization` after a preflight. If your own caller
steps ignore `Authorization`, a page on any site can send a junk bearer token to get past the guard. So
such an app must not rely on network position (case 3) to protect its actions.

## What the guard checks

The guard reads two headers that browsers add: `Origin`, the origin of the page that sent the request,
and `Sec-Fetch-Site`, which says whether that page is on the same origin, the same site or another site.
It decides each request in this order, and the first rule that applies wins:

1. **A safe method** (`GET`, `HEAD` or `OPTIONS`) passes.
2. **`Origin` or `Sec-Fetch-Site` sent more than once** is refused. Bast does not guess which value is
   meant.
3. **A bearer token or an API key** passes: an `Authorization` header whose scheme is `Bearer` (in any
   case) followed by a token, or an `X-API-Key` header with any value. A browser never adds either by
   itself. It sends one to another origin only after CORS approved a preflight, and that request carries
   no cookies, because Bast never sends `Access-Control-Allow-Credentials`. So bearer and API-key callers
   keep working, a page on another origin included. Two exceptions:
    - HTTP authentication a browser adds by itself, `Authorization: Basic`, `Digest`, `Negotiate` or
      `NTLM`, does not pass this step. Neither does an `Authorization` header with no token.
    - In an app with no caller steps, which checks no credential (no `auth` feature and no caller step
      of your own), nothing passes this step: a credential nobody checks proves nothing.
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

The guard picks requests by path, not by what the router matches.

| Path | Guarded |
|---|---|
| `/api` and every path under `/api/` (REST) | Yes, a route a feature module adds under `/api/` included |
| `/graphql` | Yes. GraphiQL is a `GET`, so it is not affected |
| Every path under `/storage/` | Yes, when the app has the `storage` feature. A browser upload to a local disk is a `PUT` to a signed link there |
| `/mcp`, the AI tool door | No. It has its own stricter check and accepts only the origin of `APP_URL`; see [AI tool door](../features/mcp.md#security-considerations) |
| `/health` | No |
| `/oauth/` and `/.well-known/` ([OAuth sign-in](../features/mcp-oauth.md)), and any other path | No |

The OAuth token endpoint is left alone: browser-based OAuth clients call it from another origin with a
form body, and it authenticates them without cookies. The consent page's calls go to actions under
`/api/` and carry the person's bearer token, so they pass.

## Where it runs

The guard is [request middleware](../features/middleware.md). It is the last, innermost, feature
middleware, after built-in CORS and after the middleware of every feature module, `observability`
included. Your own middleware (`middleware=`) runs inside it. While the guard is on, it is in
`app.middleware` as `bast.csrf.CrossSiteGuard`.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `CSRF_PROTECTION` | `true` | Refuse state-changing requests a browser marks as sent from another origin. `false` installs no guard. |
| `CSRF_TRUSTED_ORIGINS` | empty | Extra origins whose pages may send state-changing requests without credentials. Comma-separated, or a JSON list. |

Both are read when the app starts. They are also in the [settings reference](../reference/settings.md#csrf).

## Trust another origin

A page on another origin that calls a public action without credentials is refused. A partner's sign-up
form that posts to your app is an example. So is a form on a sibling subdomain of your own site: an HTML
form at `https://www.example.com` that posts to a public action at `https://api.example.com`. It needs no
CORS, so it worked before the guard; the browser marks it `same-site`, and it is now refused. To allow
either, list the page's origin:

```sh
CSRF_TRUSTED_ORIGINS=https://partner.example.com,https://www.example.com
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
`403`. Sign-in, registration and password reset are public actions. A browser upload to a signed storage
link (a `PUT`, with no token) is refused the same way. To fix it, list the front end's origin in
`CORS_ALLOWED_ORIGINS` or in `CSRF_TRUSTED_ORIGINS`:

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

Before the guard, a page on another origin could make a browser send a state-changing request without
credentials to a public action, and the action ran. A plain HTML form that posts to your app, or a `fetch`
with `mode: "no-cors"`, are examples. Now that request is refused with a `403`. This includes a sibling
subdomain of the same site, such as a form at `https://www.example.com` that posts to
`https://api.example.com`.

Servers, CLIs, AI clients and callers that send a bearer token or an API key are unaffected, and so are
pages on the app's own origin with `APP_URL` set to that origin. To let another origin's pages call your
public actions, list it in `CSRF_TRUSTED_ORIGINS`. An app with `CORS_ALLOWED_ORIGINS=*` whose front end
calls sign-in, registration or password reset without a token is affected: list the front end's origin
in `CORS_ALLOWED_ORIGINS` or `CSRF_TRUSTED_ORIGINS` ([how](#a-front-end-with-cors_allowed_origins)). See
the [upgrade guide](https://github.com/moluwole/Bast/blob/main/UPGRADE.md).

## Verify it

This uses the [notes example app](https://github.com/moluwole/Bast/tree/main/examples/notes), run as its
README shows (with `QUEUE_DRIVER=memory`, so it needs no Redis), at `http://127.0.0.1:8000`. Run the
README's migration steps, `panther migration:create -m start` and `panther migration:run`, first:
registration needs the tables. Registration, `POST /api/auth/register`, is a public action. Send it the
way a page on another site would:

```sh
curl -si -X POST http://127.0.0.1:8000/api/auth/register \
  -H "Origin: https://evil.example" \
  -H "Sec-Fetch-Site: cross-site" \
  -H "Content-Type: application/json" \
  -d '{"email": "ada@example.com", "password": "correct horse battery", "name": "Ada", "organization_name": "Ada Co"}'
```

The guard refuses it, and no account is created:

```text
HTTP/1.1 403 Forbidden
content-type: application/json

{"error":{"code":"forbidden","message":"Cross-site request refused","details":null}}
```

The same request with `Origin: https://www.example.com` and `Sec-Fetch-Site: same-site`, a sibling
subdomain, gets the same `403`. Send it again without the `Origin` and `Sec-Fetch-Site` headers, as a
server would. The guard lets it through, and the account is created (tokens shortened here):

```text
HTTP/1.1 200 OK
content-type: application/json

{"access_token":"…","refresh_token":"…","token_type":"bearer","organization_id":1}
```

## Troubleshooting

| You see | Cause |
|---|---|
| `403` `Cross-site request refused` from a page on another origin, a sibling subdomain included | The page sends no credential header and its origin is not trusted. Add it to `CORS_ALLOWED_ORIGINS` (if it also needs to read responses) or to `CSRF_TRUSTED_ORIGINS`. |
| `403` `Cross-site request refused` from your own page, in an older browser | The browser sends `Origin` but not `Sec-Fetch-Site`, and `APP_URL` is not your page's origin. Set `APP_URL` to the address the app is served at. |
| `403` `Cross-site request refused` with `CORS_ALLOWED_ORIGINS=*` | A lone `*` trusts no origin. List the front end's origin in `CORS_ALLOWED_ORIGINS` or `CSRF_TRUSTED_ORIGINS` ([how](#a-front-end-with-cors_allowed_origins)). |
| `403` `Cross-site request refused` for a page on another origin that sends a bearer token or an API key | The app has no caller steps (no `auth` feature and none of your own), so the guard does not count the header as a credential. Trust the page's origin instead. The same goes for `Authorization: Basic`, `Digest`, `Negotiate` or `NTLM` in any app. |
| The app stops at start-up with `CSRF_TRUSTED_ORIGINS entry ... is not valid` | An entry is in a form start-up refuses, or is `*`. |
| `403` `Origin not allowed` from `/mcp` | That is the AI tool door's own check, not this guard. It accepts only the origin of `APP_URL`. |

## Related

- [Call Bast from a browser (CORS)](cors.md)
- [Auth](../features/auth.md#security-considerations)
- [Middleware](../features/middleware.md)
- [Settings reference](../reference/settings.md#csrf)
