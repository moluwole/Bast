# Reverse proxy and HTTPS

Run Bast behind a reverse proxy or load balancer. Bast leaves some jobs to the thing in front of
it, and you have to do them there. This page lists those jobs and shows example configuration for
nginx and Caddy.

## What Bast does not do

`panther run` serves the app with [Granian](https://github.com/emmett-framework/granian), in plain
HTTP. Bast has a [middleware](../features/middleware.md) API you can add some of these with, but none
of them is built in. So these are not in Bast:

| Job | What to do |
|---|---|
| **TLS (HTTPS)** | End TLS at the proxy. `panther run` does not pass a certificate to Granian, so it cannot serve HTTPS itself. |
| **Flood limits** | Bast's [rate limits](../features/rate-limiting.md) are opt-in and limit actions, not raw requests: failed credentials and floods are not counted. Keep a limit at the proxy on the routes an attacker would guess at. |
| **Request size limits** | Set them at the proxy. Remember local storage uploads: see [below](#upload-size). |
| **Access logs** | `panther run` does not print an access log. The proxy's is the record of who asked for what. |
| **Compression, caching, static files** | Bast serves JSON from an API; do these in the proxy if you want them. |

## The shape of it

```mermaid
flowchart LR
    client["Client"] -->|HTTPS| proxy["Reverse proxy<br/>TLS, rate limits"]
    proxy -->|HTTP| app["panther run<br/>127.0.0.1:8000"]
```

The proxy and the app usually share a host or a private network. Bind the app to an address only
the proxy can reach. `panther run` listens on `127.0.0.1` unless you pass `--host`, so on one host
you can leave the default; across hosts or containers, pass `--host 0.0.0.0` and keep the port
closed to the outside with your firewall or network rules.

To serve more traffic, run more app processes on different ports or hosts and let the proxy balance
between them. They share the database and Redis. They do not share files: see [Deploying](../deploying.md#the-app).

## What Bast reads from a request

Know this when you choose what the proxy passes on and what it adds:

- **`Authorization: Bearer ...`**: access tokens and API keys. The proxy must pass it through
  unchanged.
- **The organization header**, `X-Organization` by default (`ORGANIZATION_HEADER`), when the
  `organizations` feature is on. Send it once: Bast refuses a request that has it twice, and,
  with `organizations` off, refuses a request that has it at all. Do not let the proxy add it.
- **The URL, method and body**, of course.

Bast reads the client's address from **one** header, and **only** from the proxies you list in `TRUSTED_PROXIES`
(comma-separated addresses or CIDR ranges). From any other peer it ignores the header, so a client cannot choose
its own address. The header is `X-Forwarded-For` by default. Set `TRUSTED_PROXY_HEADER=forwarded` if your proxy
writes the standard `Forwarded` header ([RFC 7239](https://www.rfc-editor.org/rfc/rfc7239)) instead. Only the header
you name is read, and the other is ignored: a proxy that writes one passes a client's own copy of the other
through untouched, so reading both would believe the client. It does not read `X-Forwarded-Proto`, `X-Real-IP`
or `Host`, and it does not use the scheme for anything: links to local storage files are built from `APP_URL`,
so set `APP_URL` to the public address, such as `https://api.example.com`.

The answer is the nearest address that is not itself a trusted proxy. Bast gives it to every action as
`ctx.client_address`, to [action middleware](../features/middleware.md) as `call.client_address`, to request
middleware as `bast.middleware.client_address(request)`, and to the [rate limiter](../features/rate-limiting.md#client-addresses-and-trusted-proxies),
which counts that same value. It is the same on REST, GraphQL over HTTP, MCP, the realtime WebSocket and pages.
With [`audit`](../features/audit.md) on, every entry records it in `client_address`; that is personal data, so
decide how long to keep it. It is `None` for a job (even one a request queued), a `bast.context()` block, a system
actor and a report, because none of them has a network caller. The GraphQL WebSocket (subscriptions) runs no
actions, so it has no `ctx`; its connection limit uses the same address.

Rules for what Bast will believe:

- **List only the proxies you run.** The walk goes from the right, over the entries the proxies wrote, and stops at
  the first address that is not a trusted proxy. List a proxy that does not write the header, or a network a client
  can reach, and the client's own entries are believed.
- **Make the proxy add to the header, not trust it.** A proxy that forwards a client's `X-Forwarded-For` without
  appending the peer it saw lets the client choose its address. nginx's `$proxy_add_x_forwarded_for` appends.
- **A malformed entry ends the walk.** An entry that is not an IP address (`unknown`, an obfuscated `_hidden`),
  an address value over 64 characters, an empty entry (a trailing comma), a `Forwarded` element with no `for` or
  with two, or one left inside an unclosed quote, all stop the walk at the last address Bast trusted: a proxy's,
  never one a client wrote. Bast examines at most 32 entries; at that point too it answers the last address it
  trusted.
- **Entries with a port** (`1.2.3.4:5678`, `[2001:db8::1]:443`) are understood; the port is dropped, and so is an
  IPv6 scope id. An IPv4-mapped IPv6 address is written as IPv4. `TRUSTED_PROXIES` itself takes bare addresses or
  CIDR ranges, with no port.
- **A proxy that adds a port to an IPv6 address must bracket it** (`[2001:db8::1]:443`). Unbracketed,
  `2001:db8::1:443` is itself a valid IPv6 address, so Bast reads it as that address, not as `2001:db8::1` with a
  port.
- **With `TRUSTED_PROXY_HEADER=forwarded`, the proxy must quote every value as RFC 7239 requires, or write `for`
  only.** Bast reads each `Forwarded` line from the right, understands quoted strings (with `\` escapes), and reads
  only the `for` parameter of each element; `by`, `proto` and `host` are ignored, whatever their length. So a
  proxy's own `host="a,b"` stays inside its element. A proxy that writes `host` **unquoted** copies a client's
  `Host: x,for=6.6.6.6` into the header as `host=x,for=6.6.6.6`, which reads as an element of its own that nothing
  can tell apart from one a proxy wrote: the client then chooses its address. That configuration is not supported.
  With HAProxy, `option forwarded for` writes `for` only; if you also want `host`, check that your version quotes
  it. nginx has no variable that appends to `Forwarded`, so with nginx use `X-Forwarded-For` (the default) and
  `$proxy_add_x_forwarded_for`, as below.

Without `TRUSTED_PROXIES` the app sees the proxy as the client, and with `rate_limits` on, one client can use up an
address limit for everyone, and every audit entry holds the proxy's address.

Connect the proxy to the app over TCP (`proxy_pass http://127.0.0.1:8000`), not a unix socket. Over a unix
socket the app has no peer address at all, so there is no proxy to trust and every client is counted as the
same one: with `rate_limits` on, a per-address limit then applies to the whole site at once.

## Example: nginx

This is an example to adapt, not a tested production configuration. It ends TLS, forwards to the app,
limits the account routes and raises the body limit for uploads.

```nginx
# /etc/nginx/conf.d/bast.conf (example)

# One shared zone: 5 requests per second per client address, for the account routes.
limit_req_zone $binary_remote_addr zone=bast_auth:10m rate=5r/s;

upstream bast_app {
    server 127.0.0.1:8000;
    keepalive 16;
}

server {
    listen 80;
    server_name api.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    http2 on;
    server_name api.example.com;

    ssl_certificate     /etc/ssl/example/fullchain.pem;
    ssl_certificate_key /etc/ssl/example/privkey.pem;

    # Bast's default upload ceiling (UPLOAD_MAX_BYTES) is 10 MiB; nginx's default is 1 MiB.
    client_max_body_size 11m;

    # Rate-limit the routes an attacker would guess at.
    location ~ ^/api/auth/(login|register|password-reset) {
        limit_req zone=bast_auth burst=10 nodelay;
        proxy_pass http://bast_app;
        include /etc/nginx/bast_proxy_headers.conf;
    }

    location / {
        proxy_pass http://bast_app;
        include /etc/nginx/bast_proxy_headers.conf;
    }
}
```

```nginx
# /etc/nginx/bast_proxy_headers.conf (example)
proxy_http_version 1.1;
proxy_set_header Connection "";
proxy_set_header Host $host;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
```

`$proxy_add_x_forwarded_for` is the client's own `X-Forwarded-For` with the peer nginx saw (`$remote_addr`)
appended. Bast walks from the right, so the client's entries are never reached unless every entry after them is
a proxy you listed. With nginx as the only proxy, `$remote_addr` alone (replacing the header) gives the same
answer; use `$proxy_add_x_forwarded_for` when another proxy or load balancer may sit in front of nginx, so its
entry survives, and list that proxy in `TRUSTED_PROXIES` too.

nginx passes the `Authorization` and `X-Organization` headers through by default.

### CORS

Do not add CORS headers at the proxy. Bast answers preflights and adds the headers itself when
`CORS_ALLOWED_ORIGINS` is set: see [Call Bast from a browser](../how-to/cors.md). If the proxy adds
`Access-Control-Allow-Origin` as well, the response carries two values and browsers refuse it.

The proxy must pass the `Origin` header and the `OPTIONS` method through to the app, and must not strip
the CORS headers from its answers. nginx and Caddy do this by default.

## Example: Caddy

Also an example. Caddy gets and renews certificates for the site name on its own, and sets the
`X-Forwarded-*` headers by default.

```text
# Caddyfile (example)
api.example.com {
    request_body {
        max_size 11MB
    }
    reverse_proxy 127.0.0.1:8000
}
```

Caddy has no built-in rate limiter. For rate limiting, use a Caddy plugin, or put a limiting service
or your platform's load balancer in front.

## Upload size

With the `storage` feature, a local disk accepts uploads at `PUT /storage/{disk}/{path}` through a
signed link, and the app caps the file at `UPLOAD_MAX_BYTES` (10 MiB by default). A proxy with a
smaller body limit refuses the request before Bast sees it. nginx's default is 1 MiB, so raise
`client_max_body_size` to a little over `UPLOAD_MAX_BYTES`. An S3-compatible disk sends uploads
straight to the provider, so the proxy never carries them. See [Storage](../features/storage.md).

## Health checks

Point your load balancer at `GET /health`. It returns `200` with `{"status":"ok"}` whenever the
process is serving. It does not check the database or Redis; `GET /ready` does, with the `observability` feature on. See [Observability](observability.md#the-health-and-ready-endpoints).

## Verify

From outside the host, after the proxy is up:

```sh
curl -si https://api.example.com/health
```

You should see `200` and the body `{"status":"ok"}`:

```text
HTTP/2 200
content-type: application/json

{"status":"ok"}
```

Then check that plain HTTP redirects to HTTPS. If a browser app calls the API, also check a preflight
through the proxy: [Call Bast from a browser](../how-to/cors.md#verify-it).

## Related

- [Deploying](../deploying.md)
- [Production checklist](checklist.md)
- [Configuration and secrets](configuration.md)
- [Observability](observability.md)
