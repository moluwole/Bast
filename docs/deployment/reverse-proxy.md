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

Bast reads `X-Forwarded-For` **only** from the proxies you list in `TRUSTED_PROXIES` (comma-separated addresses
or CIDR ranges), and only to count calls by client address for the [`rate_limits`](../features/rate-limiting.md)
feature. From any other peer it ignores the header, so a client cannot choose its own address. It does not read
`X-Forwarded-Proto`, `X-Real-IP`, `Forwarded` or `Host`, and it uses the client's address and the request's scheme
for nothing else: not for the audit log (an audit entry records the actor, the door, the action and the record, with
no address) and not for building links. Links to local storage files are built from `APP_URL`,
so set `APP_URL` to the public address, such as `https://api.example.com`.

Set `TRUSTED_PROXIES` to the proxy's address (for example `TRUSTED_PROXIES=10.0.0.5`) and make the proxy send
`X-Forwarded-For`. Without it the app sees the proxy as the client, and with `rate_limits` on, one client can use up an
address limit for everyone. `X-Forwarded-For` entries with a port (`1.2.3.4:5678`, `[2001:db8::1]:443`) are understood; `TRUSTED_PROXIES` itself takes
bare addresses or CIDR ranges, with no port.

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
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Proto $scheme;
```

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
