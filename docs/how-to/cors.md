# Call Bast from a browser (CORS)

A browser lets a page read a response from another origin only if the server says so. That is CORS.
Bast does it for you, and it is closed until you name the origins.

An origin is the scheme, host and port of a page: `https://app.example.com`. A page at
`https://app.example.com` that calls `https://api.example.com` is a cross-origin call.

CORS is enforced by the browser, not by Bast. Bast does not refuse an ordinary request because of its
`Origin`; it only withholds the CORS headers, and the browser then keeps the response from the page. A
preflight that is not allowed gets a `403`. A script outside a browser, such as `curl`, is not affected
by any of this. Authentication and policies still decide who may do what.

## Prerequisites

- An app that serves its API to a front end on another origin.
- The exact origins of that front end, for example `https://app.example.com`.

## Allow an origin

1. Set `CORS_ALLOWED_ORIGINS`. It takes a comma-separated list, or a JSON list:

    ```sh
    CORS_ALLOWED_ORIGINS=https://app.example.com,http://localhost:5173
    # the same, as JSON
    CORS_ALLOWED_ORIGINS='["https://app.example.com", "http://localhost:5173"]'
    ```

2. Restart the app. The settings are read at start-up.

With `CORS_ALLOWED_ORIGINS` empty, which is the default, CORS is off. Bast sends no CORS header, and a
preflight request gets a `405`.

## The three forms of an origin

| Form | Example | Matches |
|---|---|---|
| An exact origin | `https://app.example.com` | That scheme, host and port. Scheme and host are compared in lower case. The default port (80 for `http`, 443 for `https`) may be left out or given. |
| A pattern | `https://*.example.com` | One label in front of `example.com`: `https://pr-123.example.com`. Not `https://a.b.example.com`, and not `https://example.com` itself. |
| `*` alone | `*` | Any `http` or `https` origin. Start-up logs a warning. |

The rules for a pattern:

- `*` is only ever the whole leftmost label of the host. `https://app-*.example.com` and
  `https://app.*.example.com` are refused.
- It matches exactly one label.
- At least two labels must follow it. `https://*.com` is refused.
- What follows it may not be a shared-hosting domain anyone can host a site under, such as `github.io`,
  `pages.dev`, `vercel.app`, `netlify.app` or `co.uk`: `https://*.github.io` would let every GitHub Pages
  site read your responses. A pattern under your own part of one, `https://*.myapp.pages.dev`, is
  accepted. Bast's list is a guard, not a full public-suffix list: never use a pattern under a domain you
  do not control.
- Scheme and port must match, as for an exact origin.

A request whose `Origin` is `null` never matches, not even `*`. A page opened from a local file, or from a
sandboxed frame, sends `null`. An `Origin` that is not a plain `http` or `https` origin does not match either.

Use `*` only for an API that is public and holds nothing private to the caller. Name the origins
otherwise. Other entries listed beside `*` change nothing.

`*` means public over the internet, even for an app that only a private network can reach. Once it is
set, any page a user on that network opens, from any site, can call the app's anonymous and public
actions through that user's browser and read the result. The network no longer protects those actions.

### What start-up refuses

Bast checks every entry when the app starts and stops with a `ConfigurationError` that names the entry. It
refuses an entry with:

- no scheme (`app.example.com`);
- a scheme other than `http` or `https`;
- a path, including a trailing slash (`https://app.example.com/`);
- a query or a fragment;
- user information (`https://user@app.example.com`);
- an empty port (`https://app.example.com:`);
- a `*` anywhere but the whole leftmost label;
- a pattern under a [shared-hosting domain](#the-three-forms-of-an-origin) (`https://*.github.io`).

It also refuses an entry that no browser could ever send, so it would never match:

- a host that is not ASCII (`https://bücher.example`): a browser sends the punycode form, so give that,
  `https://xn--bcher-kva.example`;
- a host with a trailing dot (`https://app.example.com.`);
- a host with a backslash;
- port `0`.

`CORS_ALLOWED_METHODS`, `CORS_ALLOWED_HEADERS` and `CORS_EXPOSED_HEADERS` are checked too. Each entry must
be a header token: ASCII letters, digits and ``!#$%&'*+-.^_`|~``, with no space, comma or line break. `*`
is refused in `CORS_ALLOWED_METHODS` and `CORS_ALLOWED_HEADERS`; list each name. The error names the
setting and the entry.

## What an allowed origin sees

With CORS on, every response carries `Vary: Origin`, added to any `Vary` it already has (a `Vary: *` is
left as it is). That holds for a call from any origin and for a call with no `Origin` at all, so a shared
cache never hands the answer meant for one caller to another.

A call from an allowed origin also gets these headers on every response, an error or a `500` included:

- `Access-Control-Allow-Origin` with that origin, as the page sent it. Bast never sends `*` here, even when
  the setting is `*`.
- `Access-Control-Expose-Headers`, when `CORS_EXPOSED_HEADERS` is not empty.

A call from an origin that is not allowed gets no CORS header. The request still runs, and the browser
hides the response from the page.

### Preflights

For a call that is not simple, such as one with an `Authorization` header or a `PUT`, the browser first
sends a preflight: an `OPTIONS` request with `Origin` and `Access-Control-Request-Method`. Bast answers it
and does not pass it on to the app.

| Preflight | Answer |
|---|---|
| The origin, the method and every requested header are allowed | `204`, with `Access-Control-Allow-Origin`, `Access-Control-Allow-Methods`, `Access-Control-Allow-Headers` and `Access-Control-Max-Age` |
| Anything else | `403` with the usual error body, code `forbidden` |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `CORS_ALLOWED_ORIGINS` | empty (CORS off) | The origins that may read responses. |
| `CORS_ALLOWED_METHODS` | `GET, POST, PUT, PATCH, DELETE` | The methods a preflight may ask for. `*` is refused. |
| `CORS_ALLOWED_HEADERS` | `Authorization, Content-Type` | The request headers a preflight may ask for. The `ORGANIZATION_HEADER` (`X-Organization` by default) is always allowed too, even when you set this. Add `X-API-Key` if a page sends an API key. `*` is refused. |
| `CORS_EXPOSED_HEADERS` | `Retry-After` | The response headers a page may read. `*` alone exposes every response header. |
| `CORS_MAX_AGE` | `600` | Seconds a browser may cache a preflight answer. Zero or more. |

All four list settings take a comma-separated value or a JSON list. They are in the
[settings reference](../reference/settings.md#cors).

### Expose more response headers

A page can read only the headers in `CORS_EXPOSED_HEADERS`, plus the few every browser allows. To let a
page read the file name of a storage download, add `Content-Disposition`. Keep `Retry-After`, or a page
cannot tell how long to wait after a `503`:

```sh
CORS_EXPOSED_HEADERS=Retry-After,Content-Disposition
```

Setting it replaces the default, so list `Retry-After` again if you still want it. `CORS_EXPOSED_HEADERS=*`
on its own exposes every response header.

## No credentials, no cookies

Bast never sends `Access-Control-Allow-Credentials`. So a call must not set `credentials: 'include'`:
the browser would refuse the response. A call that does not set `credentials: 'include'` sends no
cookies to another origin, and the page gets its response.

That costs nothing for the way Bast signs callers in. The page adds the credential to the request itself,
as a header, so no credentials mode is needed. Bast has no cookie sign-in; see
[Not in Bast yet](../project/not-yet.md). Bast also refuses a state-changing request without
credentials that a browser marks as sent from another origin, unless its origin is trusted: see
[Refuse cross-site requests (CSRF)](csrf.md). The origins you list here, as exact origins or patterns,
are trusted; `*` is not.

- A bearer token travels in `Authorization`, which `CORS_ALLOWED_HEADERS` allows by default.
- An API key travels in `X-API-Key`, not `Authorization`. A page that sends an API key needs `X-API-Key`
  added to `CORS_ALLOWED_HEADERS`, or its preflight gets a `403`:

    ```sh
    CORS_ALLOWED_HEADERS=Authorization,Content-Type,X-API-Key
    ```

```js
const response = await fetch("https://api.example.com/api/notes", {
  headers: { Authorization: `Bearer ${accessToken}` },
});
```

## Which doors it covers

| Door | CORS |
|---|---|
| REST, under `/api` | Covered |
| GraphQL, `/graphql` | Covered |
| GraphiQL, `GET /graphql` when it is on | Covered |
| Storage links, under `/storage` | Covered. A browser upload to a local disk is a `PUT` to one of these, so it needs a preflight answer |
| `GET /health` | Covered |
| `/oauth/*` and `/.well-known/*`, with [`oauth`](../features/mcp-oauth.md) | Covered. A client that runs in a browser needs its origin here to read the metadata and the token answers |
| The AI tool door, `/mcp` | Not covered. It keeps its own check and accepts only the origin of `APP_URL`; see [AI tool door](../features/mcp.md#security-considerations) |

Links to an S3, Spaces or MinIO bucket point at the provider, not at Bast. The bucket needs its own CORS
rule: see [Use S3, Spaces or MinIO](s3.md).

## Where it runs

Bast's CORS runs as [request middleware](../features/middleware.md): the first, outermost one, outside
every other middleware, yours included. So a preflight is answered before any of your middleware sees
it, and every response your middleware lets through, an error included, gets the CORS headers. It is in
the app's `middleware` list (`app.middleware[0]`) only while `CORS_ALLOWED_ORIGINS` is set. Do not add a
CORS middleware of your own as well: two layers would each add `Access-Control-Allow-Origin`, and
browsers refuse a response that has two.

## Verify it

Send a preflight the way a browser does, from the origin you allowed:

```sh
curl -si -X OPTIONS https://api.example.com/api/notes \
  -H "Origin: https://app.example.com" \
  -H "Access-Control-Request-Method: POST" \
  -H "Access-Control-Request-Headers: authorization, content-type"
```

Expect `204` and an `Access-Control-Allow-Origin: https://app.example.com` header. Repeat it with an
origin you did not list: expect `403`.

## Troubleshooting

| You see | Cause |
|---|---|
| The browser says the response has no `Access-Control-Allow-Origin` header | The page's origin is not in `CORS_ALLOWED_ORIGINS`, or CORS is off. Compare the scheme, the host and the port exactly. |
| The preflight gets a `405` | `CORS_ALLOWED_ORIGINS` is empty. |
| The preflight gets a `403` | The method is not in `CORS_ALLOWED_METHODS`, or a header the page sends is not in `CORS_ALLOWED_HEADERS`. A page that sends an API key needs `X-API-Key` there. |
| The browser refuses a response with two `Access-Control-Allow-Origin` values | The reverse proxy adds CORS headers as well. Remove them from the proxy: see [Reverse proxy and HTTPS](../deployment/reverse-proxy.md#cors). |
| The app stops at start-up with `CORS_... entry ... is not valid` | An entry is in a form [start-up refuses](#what-start-up-refuses). |
| A page cannot read a response header | Add it to `CORS_EXPOSED_HEADERS`. |

## Related

- [Refuse cross-site requests (CSRF)](csrf.md)
- [Middleware](../features/middleware.md)
- [Reverse proxy and HTTPS](../deployment/reverse-proxy.md)
- [Settings reference](../reference/settings.md#cors)
- [Storage](../features/storage.md)
