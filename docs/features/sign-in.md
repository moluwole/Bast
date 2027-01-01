# Cookie sign-in

With the [`views` feature](views.md) and `auth` on, people sign in to your pages with their email and
password, and the browser keeps them signed in with a cookie. The API is unchanged: it still takes only
bearer tokens and API keys, never the cookie.

```python
# config/app.py
features = ["database", "auth", "views"]
```

Run a migration after turning it on: sessions are kept in a `browser_sessions` table.

## What you get

| Route | What it does |
|---|---|
| `GET /sign-in` | The sign-in form (`bast/sign_in.html`). A visitor already signed in is sent on to `next`. |
| `POST /sign-in` | Checks the email and password, starts a session, sets the cookie, and redirects to `next` (a path on this site) or `/`. |
| `POST /sign-out` | Ends this browser's session on the server, clears the cookie, redirects to `/sign-in`. |
| `POST /sign-out-everywhere` | Ends every session and every token of the account, redirects to `/sign-in`. |
| `GET /change-password`, `POST /change-password` | Changes the password (the current one is required), ends every other session and token, and keeps this browser signed in with a new session. |
| `POST /organization` | With `organizations`: moves this browser to another of the user's organizations (field `organization`, an id). |

Every `POST` needs the CSRF field, so sign-out is a form, not a link:

```html+jinja
<form method="post" action="/sign-out">
  {{ csrf_field() }}
  <button>Sign out</button>
</form>
```

To restyle the sign-in or change-password page, write `templates/bast/sign_in.html` or
`templates/bast/change_password.html`; copy the built-in ones from `bast/views/templates/bast/` to start.
`SIGN_IN_PATH` moves the sign-in page.

A page that needs someone signed in needs nothing extra: when an anonymous visitor reaches an action that
refuses them, they are sent to the sign-in page and back to the page afterwards.

## How the session works

- **An opaque id.** Signing in makes a new 256-bit random id. Only its sha256 is stored, with the user, the
  organization the browser acts in, and a CSRF secret. The id itself is only ever in the cookie; it is never
  read from a URL or a form.
- **The cookie** is `__Host-bast_session`: `HttpOnly` (no script can read it), `Secure` (https only),
  `SameSite=Lax`, `Path=/`, and no `Domain`, so it belongs to this host alone. It has no expiry of its own:
  the server decides when a session ends. With `DEBUG` on and a plain-http `localhost` `APP_URL`, it is
  `bast_session` without `Secure`, so it works on your machine.
- **Checked on every request.** Each page request looks the session up with the user and their role, in one
  query, and is anonymous (and clears the cookie) when the session is unknown or ended.
- **New id on every change.** Signing in always makes a new session and deletes the one the browser had, so
  an id planted in a browser before sign-in is never adopted (no session fixation). Changing the password and
  switching organization replace the session too. Signing in or out also changes the CSRF token.

A session ends:

| When | How |
|---|---|
| The browser is idle for `SESSION_IDLE_TIMEOUT` seconds (30 minutes), unless it was remembered | On its next request. Activity is written at most once a minute. |
| `SESSION_ABSOLUTE_TIMEOUT` seconds after sign-in (8 hours), however active; `REMEMBER_SESSION_MAX_AGE` when remembered | On its next request. |
| The user signs out | At once, on the server: replaying the old cookie gets nothing. |
| The user signs out everywhere, changes or resets their password, or a reused refresh token is detected | Every session of the account, on its next request: they share the account's session generation with the API's tokens. |
| The user is deactivated, or deleted | On the next request. |
| `EMAIL_VERIFICATION=required` and the address is not verified | On the next request, as for refresh tokens. |

**Cleaning up.** An ended session signs nobody in, and is deleted when its browser comes back or when the user
next signs in. The rows of browsers that never come back stay in `browser_sessions` until you run
`panther sessions:purge` ([CLI](../cli/commands.md#sessionspurge)), which deletes every ended one; run it daily from
cron or your scheduler. With `SESSION_STORE=redis` each session's key expires by itself.

**Organizations.** A user in exactly one organization acts in it from sign-in. A user in several signs in to
none, and picks one with `POST /organization` (their membership is checked). The role is read from the
membership on every request, so a role change applies at once; a removed member stays signed in but in no
organization, and every action of that organization is refused from their next request.

## Signing in, and failing to

The sign-in check is the API login's, line for line: the same message for an unknown email, a wrong
password and a deactivated account (`Invalid email or password`), the same time taken whether the email
exists or not, and under `EMAIL_VERIFICATION=required` the same `Email address not verified` refusal, given
only after the password is right.

With the [`rate_limits` feature](rate-limiting.md), the sign-in form has the API login's built-in limits
**and shares its counters**: guesses through the form and through `POST /api/auth/login` count against the
same budget, per address and per email. With `LOGIN_LOCKOUT_ATTEMPTS` set, the form also counts against the
[lockout](auth.md#lockout), the same subject as the API login: a locked-out email gets a `429` page with
`Retry-After`.

## Remember me

The sign-in form has a "Keep me signed in" checkbox (`remember`). Unticked, the cookie has no `Max-Age` (it ends
with the browser) and the session lasts at most `SESSION_ABSOLUTE_TIMEOUT`. Ticked, the cookie is persistent, with
a `Max-Age` of `REMEMBER_SESSION_MAX_AGE` (or `SESSION_ABSOLUTE_TIMEOUT` when that is unset), and the session lasts
that long. A remembered session is exempt from `SESSION_IDLE_TIMEOUT`: it lasts until that cap, used or not.

A password change or an organization switch starts a new session for the browser. When the old one was remembered,
so is the new one, and it keeps the old one's expiry: its cookie's `Max-Age` is the seconds left. Neither ever
extends a sign-in, so a switch made a second before the end still ends with it. A new sign-in in the same browser starts afresh: it
is remembered only if its own box is ticked, and then for a full `REMEMBER_SESSION_MAX_AGE`.

## The audit log

With `audit` on, every sign-in, failed sign-in, sign-out, sign-out everywhere, password change and
organization switch is an audit entry with `via` set to `page` and the outcome. Passwords, session ids and
their hashes never appear in it.

## The API and the cookie

**API routes do not accept the cookie.** `/api/...`, `/graphql` and `/mcp` read only `Authorization` and
`X-API-Key`; a request with just the session cookie is anonymous there. Pages, the other way round, ignore
`Authorization`, `X-API-Key` and the organization header: a page reads only its cookie. Keeping the two apart
means a cookie can never be spent on the API by a forged cross-site request, and the API's CSRF story
([the cross-site guard](../how-to/csrf.md)) is unchanged.

Two actions are new on the API too, for apps that sign people in there: `POST /api/auth/sign-out-everywhere`
and `POST /api/auth/change-password` (`current_password`, `new_password`). Both need a signed-in user and
end every token and every browser session of the account.

## Settings

| Setting | Default | What it does |
|---|---|---|
| `SESSION_STORE` | `database` | Where sessions are kept: the `browser_sessions` table, or `redis` (needs `REDIS_URL`; each session is a key that expires with it). With `redis` a page request still reads the user and their role from the database: Redis adds a round trip rather than saving one, and when it is down a signed-in page fails (after at most a second). |
| `SESSION_IDLE_TIMEOUT` | `1800` | Seconds of inactivity that end a session (at least 60); a remembered session is exempt. |
| `SESSION_ABSOLUTE_TIMEOUT` | `28800` | Seconds after sign-in that end a session however active (at least 60). |
| `REMEMBER_SESSION_MAX_AGE` | unset | Seconds a remembered session (and its cookie) lasts; unset, `SESSION_ABSOLUTE_TIMEOUT`. |
| `SIGN_IN_PATH` | `/sign-in` | The sign-in page. |

## Limitations

- Email and password only: no federated login (Google, GitHub, SAML), magic links or two-factor authentication.
- There is no list of a user's sessions to end one by one; end them all with sign-out everywhere.
- The built-in pages have no styling; they are meant to be replaced.

## Related

- [Pages and templates](views.md)
- [Auth](auth.md)
- [Testing pages](../testing/pages.md)
