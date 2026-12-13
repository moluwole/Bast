# OAuth sign-in for MCP clients

Some AI clients, such as ChatGPT and a Claude workspace, cannot be given a header to send. They sign a
person in with **OAuth**. With the `oauth` feature on, your app is its own OAuth authorization server for
its [MCP door](mcp.md): the client sends the person's browser to your app, the person approves it, and the
client gets tokens that act **as that person**, in the organization they chose, through `/mcp` only.

The `oauth` feature **serves no page and sets no cookie**. The sign-in and consent pages are your own
front end's, in whatever stack you use. Bast gives that front end ordinary actions to call (read the
request, approve, deny, list, disconnect) and redirects the browser to it. This page says what the page must
do and shows a minimal one in plain HTML and `fetch`.

A consent page built with the [`views`](views.md) feature is not supported yet: the consent actions need
the person's Bast access token, which a page's cookie sign-in does not give, and a page cannot redirect to
the client's `redirect_to`, which is on another site. Serve the consent page from a front end that signs in
with Bast's access token.

A connection has the person's full rights, with no read-only mode and no per-tool permissions, exactly like a
[personal MCP token](mcp-tokens.md). [AI safety](../ai-safety.md) applies to it as it does to any credential.

## Turning it on

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "mcp", "oauth"]
```

```sh
pip install "Bast[oauth]"      # brings the MCP SDK, auth and httpx
panther migration:create -m "oauth" && panther migration:run
```

```sh
# .env
APP_URL=https://shop.example.com
OAUTH_CONSENT_URL=https://shop.example.com/connect
```

Needs: `auth` and `mcp` (and so `database`). `oauth` adds three tables (`bast_oauth_requests`,
`bast_oauth_connections`, `bast_oauth_tokens`). Startup stops with a `ConfigurationError` when:

- `OAUTH_CONSENT_URL` is not set. It is the page of your front end where a person approves a client. It must
  be https (plain http only to this machine: `localhost`, `127.0.0.1`, `::1`), because the request's key
  travels in its query.
- `APP_URL` is not https (plain http only to this machine) or has a path. **`APP_URL` must be the public https
  URL people and clients really reach the app at, with no path.** It is the OAuth issuer, the base of every
  URL in the discovery documents, and the origin the MCP door checks `Origin` against. A wrong value breaks
  sign-in without any other message.

With `oauth` off, nothing is imported, mounted or checked.

## How a client signs in

1. The client calls `/mcp` with no credentials and gets `401` with a `WWW-Authenticate` challenge that points
   at the discovery documents (below).
2. It sends the person's browser to `GET /oauth/authorize`. Bast reads the client's own description (below),
   stores a pending request for 10 minutes and redirects the browser to `OAUTH_CONSENT_URL?request=<key>`.
3. Your consent page signs the person in with your app's normal login, shows what is being asked, and calls
   **approve** or **deny**. The answer is a `redirect_to` URL; the page sends the browser there.
4. The browser reaches the client with a one-use authorization code, valid for 60 seconds. The client
   exchanges it at `POST /oauth/token` (PKCE with S256 is required) for an access token and a refresh token.
5. The client sends `Authorization: Bearer <access token>` to `/mcp`, and refreshes when it expires.

Clients are public clients: no client secret, no scopes, and no dynamic client registration. A client
identifies itself with a **client ID metadata document**, so a client that can only register itself with a
registration endpoint cannot sign in.

### Discovery documents

Bast serves two JSON documents, both with `Cache-Control: public, max-age=3600`:

| Document | Path |
|---|---|
| Protected resource metadata | `/.well-known/oauth-protected-resource/mcp` (also at `/.well-known/oauth-protected-resource`) |
| Authorization server metadata | `/.well-known/oauth-authorization-server` |

```sh
curl -s https://shop.example.com/.well-known/oauth-authorization-server
```

```json
{"issuer": "https://shop.example.com", "authorization_endpoint": "https://shop.example.com/oauth/authorize", "token_endpoint": "https://shop.example.com/oauth/token", "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"], "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"], "client_id_metadata_document_supported": true, "authorization_response_iss_parameter_supported": true}
```

They are built from `APP_URL` alone. Your proxy must pass `/.well-known/*` and `/oauth/*` to the app on the
public host. The two OAuth endpoints answer with `Cache-Control: no-store`.

### Lifetimes

These are fixed, not settings, and not the `ACCESS_TOKEN_TTL` and `REFRESH_TOKEN_TTL` of `auth`.

| What | Lasts |
|---|---|
| Access token | 1 hour |
| Refresh token | 30 days from its issue; each use replaces it |
| Authorization request (the consent page's `request` key) | 10 minutes |
| Authorization code | 60 seconds |

## What the consent page must do

The page is yours, but it is the only thing between a client and the person's rights.

### Show who is asking

Call **read** and show, at least:

- the **client name** (`client_name`),
- **where the person will be sent back to**: the host (`redirect_host`) for an `https` or `http` redirect, or,
  when `redirect_scheme` is neither, the app on their device that the scheme names ("the app
  `com.example.app` on your device"): for such a redirect `redirect_host` is empty or a word the app chose,
- with `organizations`, **which organization** the client will act in, as a choice among the organizations
  the person belongs to (`organizations`),
- a **warning when `localhost_only` is `true`**: the client is a program on the person's own machine, which
  is normal for a desktop tool and wrong for anything that claims to be a hosted service.

Both the name and the redirect come from the client's own document. Any client can call itself "ChatGPT", so
the name alone proves nothing: the redirect host and the `client_id` (the URL the document came from) are
what the person can check. Render them as text (`textContent`, never `innerHTML`): they are written by
whoever runs the client.

Before the page follows `redirect_to`, it must **check the scheme**: parse it (`new URL(...)` in a browser) and
navigate only when the protocol is `https:`, `http:`, or a private-use scheme that contains a dot (such as
`com.example.app:`). Anything else (`javascript:`, `data:` and the like) must show an error and not navigate.
Bast already refuses such addresses in a client's document (below), so this is a second line of defence: a
script scheme followed by a page of yours would run in your app's origin.

### Protect the page itself

The page holds a live request key in its address, and its Approve button hands the person's rights to a
client. Serve it with these response headers, and load **no third-party scripts** on it (no analytics, tag
managers or chat widgets):

```text
Content-Security-Policy: frame-ancestors 'none'
Referrer-Policy: no-referrer
```

- `frame-ancestors 'none'` stops another site showing your page in a frame and tricking the person into
  clicking Approve (clickjacking). It works only as a header, not in a `<meta>` tag.
- `Referrer-Policy: no-referrer` keeps the request key, which is in the page's address, out of the `Referer`
  header of anything the page loads or links to. A third-party script can read the address directly, which
  is why there must be none. A leaked key lets anyone signed in to your app read the request, and approve or
  deny it before the person does.

### Phishing

An attacker can start a sign-in and send the person the link. A person should **approve only a sign-in they
started themselves**: say so on the page ("Only continue if you just asked this app to connect"), make Deny
as easy as Approve, and never approve automatically. Bast cannot tell which sign-ins the person started.

### Errors in place of a request key

Bast never sends the browser to the client from `/oauth/authorize`. Any error it finds there goes to your page
as `?error=<code>` instead of `?request=<key>`, with no other parameter (not the client's `state`). A client
document can list any redirect address, so sending errors there would let anyone use your app's domain to
bounce a browser to any site. Only the person's decision (approve or deny) sends the browser to the client.
There is nothing to approve, so show a message, offer no Approve button, and offer no link back to the client.

These are all the codes your page can receive:

| `error` | Meaning | What the page should show |
|---|---|---|
| `invalid_request` | The link is malformed: no `client_id`, a parameter sent twice, no PKCE challenge or not `S256`, or a `state` over 1024 characters. | "This sign-in link is not valid. Go back to the app and start again." |
| `invalid_client` | The `client_id` or the document it names was refused: not an https URL, not reachable, not valid, its host resolves to a private address, or too many sign-ins are being checked at once. | "We could not verify the app asking to sign in, so nothing was connected." |
| `invalid_redirect_uri` | The address the client wants to send you back to is not one its document lists. | "This app asked to send you to an address it has not registered. Nothing was connected." Treat it as a likely attack. |
| `unsupported_response_type` | The client asked for something other than an authorization code (`response_type` is not `code`). | "This app asked to sign in in a way we do not support. Nothing was connected." |
| `invalid_target` | The client asked for tokens for something other than this app's MCP address (`resource`). | "This app asked for access to something this app does not offer. Nothing was connected." |
| `server_error` | Checking the client, or storing the request, failed unexpectedly (logged on the `bast.oauth` logger). | "Something went wrong on our side. Try again; if it keeps happening, contact support." |

Anything else gets the same generic message. A client therefore never learns from `/oauth/authorize` why a
sign-in failed: the person sees it on your page, and the client sees no answer.

### The consent actions

They are ordinary actions: REST, GraphQL and the [`/realtime`](realtime.md) door, **never tools**. Each takes `request`, the key from the page's
query. Only a **person signed in with Bast's own access token** may call them: an API key, an OAuth or personal
token and an anonymous caller are refused. Send `Authorization: Bearer <access token>`; no organization header
is needed.

| Action | REST | Body | Answers |
|---|---|---|---|
| Read | `POST /api/oauth/requests/read` | `{"request": "..."}` | `client_name`, `client_id`, `redirect_scheme`, `redirect_host`, `localhost_only`, and with `organizations` a list `organizations` of `{id, name}`. Does not use the request up. |
| Approve | `POST /api/oauth/requests/approve` | `{"request": "...", "organization_id": 1}` (`organization_id` only with `organizations`) | `{"redirect_to": "https://..."}`: the client's redirect with the code |
| Deny | `POST /api/oauth/requests/deny` | `{"request": "..."}` | `{"redirect_to": "https://..."}`: the client's redirect with `error=access_denied` |

An unknown, expired, approved or denied request is one `404 not_found` ("Sign-in request not found or
expired"). A request is decided once, however many calls race for it. Approving for an organization the person
does not belong to is `403 forbidden` ("You are not a member of this organization") and leaves the request
pending. `redirect_to` is the client's redirect address with the code or error added, but it comes from a document the
client wrote, so **check it before you follow it** (next section).

### A worked consent page

A page in plain HTML and `fetch`, with no framework. Serve it from the origin your API is on, put both behind
one proxy, or list the page's origin in `CORS_ALLOWED_ORIGINS` (see [CORS](../how-to/cors.md)). It assumes your
sign-in stored the person's Bast access token in `sessionStorage` under `access_token`, and that your sign-in
page is `/login`. Serve it with the headers above. Illustrative: adapt the wording and the styling.

```html
<!doctype html>
<meta charset="utf-8">
<meta name="referrer" content="no-referrer">
<title>Connect an app</title>
<main id="page">
  <p id="message"></p>
  <dl id="details" hidden>
    <dt>App</dt><dd id="client-name"></dd>
    <dt>Sends you back to</dt><dd id="redirect-host"></dd>
    <dt>Its client ID</dt><dd id="client-id"></dd>
  </dl>
  <p id="warning" hidden><strong>This app runs on your own computer</strong> (the address is localhost).</p>
  <label id="organization-row" hidden>Connect to organization
    <select id="organization"></select>
  </label>
  <p id="advice" hidden>Only continue if you just asked this app to connect to your account.</p>
  <button id="approve" hidden>Approve</button>
  <button id="deny" hidden>Deny</button>
</main>
<script>
const $ = (id) => document.getElementById(id);
const say = (text) => { $("message").textContent = text; };
const params = new URLSearchParams(location.search);

// What to say when Bast refused the sign-in before the person saw it: no request to approve.
const errors = {
  invalid_request: "This sign-in link is not valid. Go back to the app and start again.",
  invalid_client: "We could not verify the app asking to sign in, so nothing was connected.",
  invalid_redirect_uri: "This app asked to send you to an address it has not registered. Nothing was connected.",
  unsupported_response_type: "This app asked to sign in in a way we do not support. Nothing was connected.",
  invalid_target: "This app asked for access to something this app does not offer. Nothing was connected.",
  server_error: "Something went wrong on our side. Try again; if it keeps happening, contact support.",
};

// Your own sign-in page, then back here with the same query.
const signIn = () =>
  location.assign("/login?next=" + encodeURIComponent(location.pathname + location.search));

// Follow only https, http, or a reverse-domain app scheme (com.example.app:); never javascript:, data: and the like.
function followable(address) {
  const url = new URL(address);  // throws on a value that is not a URL
  if (url.protocol === "https:" || url.protocol === "http:" || url.protocol.slice(0, -1).includes(".")) {
    return url.href;
  }
  throw new Error("This app asked to send you somewhere that is not allowed. Nothing was followed.");
}

async function call(path, body) {
  const response = await fetch("/api/oauth/requests/" + path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Authorization": "Bearer " + sessionStorage.getItem("access_token"),
    },
    body: JSON.stringify(body),
  });
  if (response.status === 401) {  // the token expired or is not a person's: sign in again
    signIn();
    return null;
  }
  const answer = await response.json();
  if (!response.ok) throw new Error(answer.error.message);
  return answer;
}

async function main() {
  if (params.has("error")) {
    say(errors[params.get("error")] ?? errors.server_error);
    return;
  }
  const request = params.get("request");
  if (!request) { say(errors.invalid_request); return; }
  if (!sessionStorage.getItem("access_token")) { signIn(); return; }

  const decide = (path, body) => async () => {
    try {
      const { redirect_to } = await call(path, { request, ...body() });
      location.assign(followable(redirect_to));
    } catch (error) {
      say(error.message);
    }
  };

  const read = await call("read", { request });
  if (read === null) return;
  // textContent, never innerHTML: these values are written by whoever runs the client.
  $("client-name").textContent = read.client_name;
  // An https or http redirect goes to a host; a reverse-domain scheme (com.example.app) to an app on this device.
  const web = read.redirect_scheme === "https" || read.redirect_scheme === "http";
  $("redirect-host").textContent = web ? read.redirect_host : `the app ${read.redirect_scheme} on your device`;
  $("client-id").textContent = read.client_id;
  $("details").hidden = false;
  $("warning").hidden = !read.localhost_only;
  $("advice").hidden = false;
  if (read.organizations) {  // the `organizations` feature is on
    if (read.organizations.length === 0) {  // an empty list is truthy: check its length
      say("You are not a member of any organization, so this app cannot be connected.");
      $("deny").hidden = false;
      $("deny").onclick = decide("deny", () => ({}));
      return;
    }
    for (const organization of read.organizations) {
      const option = document.createElement("option");
      option.value = organization.id;
      option.textContent = organization.name;
      $("organization").append(option);
    }
    $("organization-row").hidden = false;
  }
  $("approve").hidden = false;
  $("deny").hidden = false;

  $("approve").onclick = decide("approve", () =>
    read.organizations ? { organization_id: Number($("organization").value) } : {});
  $("deny").onclick = decide("deny", () => ({}));
}

main().catch((error) => say(error.message));
</script>
```

Approve quickly after the page loads: the request lives 10 minutes and the code 60 seconds. If the request
has expired the page gets `404` and should say the sign-in timed out and the person should start again from
the app.

## Listing and disconnecting

A person sees and ends their own connections with two more ordinary actions (REST, GraphQL and `/realtime`, never tools),
under the same rule: a person signed in with Bast's own access token. With `organizations` they act in the
organization named by the organization header and see that organization's connections.

| Action | REST | Body | Answers |
|---|---|---|---|
| List | `POST /api/oauth/connections/list` | `{}` | a list of `{id, client_name, client_id, organization_id, created_at, last_used_at}` (`organization_id` only with `organizations`); never a token |
| Disconnect | `POST /api/oauth/connections/disconnect` | `{"id": 3}` | `{"ok": true}`; another person's connection, or one in another organization, is `404 not_found` |

```sh
curl -s localhost:8000/api/oauth/connections/list -H "Authorization: Bearer $TOKEN" \
  -H "X-Organization: 1" -H 'content-type: application/json' -d '{}'
```

```json
[{"id": 3, "client_name": "ChatGPT", "client_id": "https://chatgpt.com/oauth/client.json", "organization_id": 1, "created_at": "2026-12-05T09:15:00Z", "last_used_at": null}]
```

Illustrative values. Disconnecting deletes the connection and its tokens, so the client's next call gets the `401` sign-in
challenge and it must be approved again.

`last_used_at` is set **when the client refreshes its tokens**, not on every tool call. It is empty until the
first refresh (the first access token lasts an hour), and afterwards it lags the client's real activity by up to an access token's
lifetime (an hour). Use the audit log for what the client actually did.

## What a connection can do

With `oauth` on, the connected client acts as the person who approved it:

- **In the organization they chose** (with `organizations`), with that membership's role as it is **on each
  call**: a changed role applies at once. Without `organizations`, in no organization, with the person's
  app-wide roles.
- **Through `/mcp` only.** REST, GraphQL and both WebSocket doors refuse an OAuth token (`unauthenticated`).
- With every policy, validation and audit rule that applies to the person. A header naming another
  organization is `forbidden` ("This token belongs to another organization"), as for a personal token.

Bast checks the person's account on every call and every refresh:

| What happens to the person | The connection |
|---|---|
| Is **deactivated** (`users.is_active = false`) | Refreshes are refused with `invalid_grant` and tool calls come back as `unauthenticated` ("Invalid OAuth token"). The connection and its tokens are kept; nothing is deleted. **Reactivating the person restores the connection** (a client whose refresh token has not expired refreshes again). |
| **Leaves the organization** | Calls are `forbidden` ("You are not a member of this organization") and refreshes are refused. |
| Leaves and **rejoins** | The old connection stays refused: a connection counts only for a membership no newer than itself, so the person must approve the client again. |
| **Signs out everywhere**, or resets their password | **Nothing changes.** Connections are not touched, as with [personal MCP tokens](mcp-tokens.md#organizations). |
| **Disconnects** a client (above) | Ends at once. |

Signing out everywhere and a password reset do **not** disconnect OAuth clients. After a suspected
compromise, list the person's connections and disconnect them as well as resetting the password.

### A refresh token used twice ends the connection

Every refresh replaces the refresh token and the old one stops working. Presenting an old one a second time
means someone else has a copy, so Bast **deletes the whole connection**: all its tokens stop working and the
person must approve the client again. Reuse is strict, with no grace window, so a client that retries a
refresh after losing the answer loses its connection too. The same applies to an authorization code used
twice: the connection it made is ended.

## The MCP door with `oauth` on

- **Every request needs credentials.** A request to `/mcp` with neither an `Authorization` nor an
  `X-API-Key` header gets `401 unauthenticated` ("Sign in required") with
  `WWW-Authenticate: Bearer resource_metadata="https://.../.well-known/oauth-protected-resource/mcp"`. It
  applies to every request, `initialize` and `tools/list` included, **even if your own `mcp_caller_steps`
  would accept some other header**, and even for public tools. Anonymous MCP use is no longer possible with
  the feature on. An app that signs MCP clients in with a custom header must either leave `oauth` off, or have
  those clients send `Authorization`.
- **A dead OAuth access token** (unknown, wrong secret, expired, or its connection deleted) gets the same
  `401` challenge, so the client signs in again. A deactivated person's token, and other credentials Bast
  does not recognise as an OAuth token, are answered by the caller steps as a tool error instead.
- **Other credentials keep working.** A personal MCP token, an API key, an access token and your own
  `mcp_caller_steps` are handled as before, for requests that carry `Authorization` or `X-API-Key`.
- **One credential per request.** Both refusals are `validation_error` and happen before any other caller step
  runs. An OAuth token sent together with `X-API-Key` gets "Send either an Authorization header or an X-API-Key
  header, not both". A repeated `Authorization` or `X-API-Key` header gets "The <name> header must be sent
  only once". Bast's own steps refuse the other
  combinations; a custom `mcp_caller_steps` step that reads both headers must make that choice itself.

### Audit

An audited call made through a connection is an audit entry with `via = "tool"`, the person as the actor, and
`credential` set to the client: its name and the host of its `client_id`, such as `ChatGPT (chatgpt.com)`. The
host comes from the URL, which a client cannot fake; the name it can. The token exchange and refresh are
audited too, for the system actor `oauth`, in the connection's organization. Approving is audited as the
person with `organization_id` empty: the organization they chose is in the entry's inputs (`organization_id`),
and the exchange that follows is filed under it. Disconnecting is audited as the person. A refusal records the client once its token's secret matched. See [Audit](audit.md).

## Client documents, and testing locally

A client's `client_id` is an **https URL**, and the JSON document there names the client (`client_name`), the
same `client_id`, the `redirect_uris` it may be sent back to, and `token_endpoint_auth_method: none`. A
redirect URI may be only one of: an `https` URL with a host; an `http` URL to a loopback host (`localhost`,
`127.0.0.1`, `[::1]`); or a private-use scheme containing a dot, a reverse-domain name such as
`com.example.app:/callback`. Everything else is refused, and so is the whole document: `javascript:`, `data:`,
`vbscript:`, `file:`, `blob:`, `about:`, a custom scheme without a dot, plain `http` to any other host, and any
address with control, whitespace or non-ASCII characters or a backslash. For `https` and `http` the part after
`//` must be exactly a host name, an IPv4 address or an `[IPv6]` address, with an optional `:port`: no user name
or password (`https://chatgpt.com@evil.example/`), no `%` (`https://a%2eb.example/`). Browsers and servers
read such addresses differently, so the host your consent page shows could differ from where the browser
goes. The page then gets `error=invalid_client`. Bast
fetches it, caches it (as the document's `Cache-Control` says: five minutes by default, an hour at most, so a
change to its redirect addresses can take that long to show), and only ever redirects to an address the
document lists **exactly**.

Because the person's browser lets an outsider choose a URL for your server to fetch, the fetch is guarded:

- The `client_id` must be an `https` URL with a host name (not an IP address, no user name, no fragment).
- The host must resolve to **public addresses only**. A private, loopback or link-local address, in any form,
  is refused (an SSRF guard), as `invalid_client`.
- It does not follow redirects, takes at most 64 KiB, and gives up after 10 seconds.
- At most four documents are fetched at once (their host lookups run on four threads of their own); a sign-in
  arriving while four are in flight is refused at once as `invalid_client`, and the client can try again.
- It uses `trust_env=False`: **proxy environment variables (`HTTPS_PROXY` and the rest) and
  `SSL_CERT_FILE` / `SSL_CERT_DIR` are ignored.** An app that can reach the internet only through a proxy, or
  that trusts a private certificate authority, cannot fetch client documents.

What this means for testing on your machine: a client at `http://localhost`, or a document served from a local
address or a private network, is refused. To try the flow, serve the client's document from a public https
host (a tunnel or a test server), and keep the app itself on `http://localhost` if you like (`APP_URL` and
`OAUTH_CONSENT_URL` may be plain http to this machine). A client's *redirect* may be to `localhost`, which is
how desktop clients work; your consent page warns about it.

## Deploying

- **Rate limit `/oauth/*` at your proxy.** `/oauth/authorize`, `/oauth/token` and the metadata documents are
  plain routes, so the [`rate_limits`](rate-limiting.md) feature does not reach them (it limits actions:
  the consent and connection actions only), and `GET /oauth/authorize` makes your server fetch a URL an
  outsider chose. Limit by client address.
  [Middleware](middleware.md) reaches them only partly: request middleware limited with `doors=` cannot name
  `/oauth/*` or `/.well-known/*` (they belong to no door), so only request middleware **without** `doors`
  sees them; action middleware wraps the consent and connection actions (REST and GraphQL) but not the
  authorize and token endpoints, whose actions run internally. A proxy, or unscoped request middleware, is
  the place for these limits.
- Keep `/.well-known/*` and `/oauth/*` reachable on the public host, and use TLS everywhere.
- A client that runs in a browser reads the metadata documents and the token endpoint's answers only if its
  origin is in `CORS_ALLOWED_ORIGINS` ([CORS](../how-to/cors.md)). Clients that run on a server, such as
  ChatGPT and Claude, need no CORS.
- A person who is not signed in to your app is sent to your own sign-in by your consent page, as in the example.

## Common errors

| Message | Where | Cause and fix |
|---|---|---|
| `OAUTH_CONSENT_URL is not set: it is the page of your front end where a person approves an MCP client` | start-up | set `OAUTH_CONSENT_URL` |
| `OAUTH_CONSENT_URL must be an https URL (http only to localhost): the request's id travels in it` | start-up | use https |
| `APP_URL must be an https URL (http only to localhost) with oauth: tokens are issued from it` | start-up | set the public https URL |
| `APP_URL must have no path with oauth: the well-known metadata is served at the root` | start-up | use the bare origin |
| `'oauth' needs: pip install 'Bast[oauth]'` | start-up | install the extra |
| `error=invalid_client` on the consent page | `/oauth/authorize` | the client's document was refused (above) |
| `Sign-in request not found or expired` | consent actions | the request is older than 10 minutes, or already decided |
| `401` with `WWW-Authenticate`, error "Sign in required" | `/mcp` | no credentials, or an OAuth access token that is unknown, expired or whose connection was deleted; the client signs in or refreshes |
| `Invalid OAuth token` (a tool error, `unauthenticated`) | `/mcp` | a deactivated person's token, or a refresh token sent as an access token. Reactivate the person, or the client must use its access token |

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `OAUTH_CONSENT_URL` | none | the consent page of your front end; required with `oauth`; https, or http to this machine |
| `APP_URL` | `http://127.0.0.1:8000` | the public URL of the app, with no path; the OAuth issuer |

## Related

- Features: [MCP](mcp.md), [Personal MCP tokens](mcp-tokens.md), [Auth](auth.md),
  [Organizations](organizations.md), [Audit](audit.md).
- Concepts: [AI safety](../ai-safety.md), [Reverse proxy and HTTPS](../deployment/reverse-proxy.md).
