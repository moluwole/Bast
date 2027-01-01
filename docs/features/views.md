# Pages and templates

The `views` feature serves **server-rendered HTML pages** from the same app as your API. A page is a
small function that runs your actions and renders a Jinja2 template. It adds static files (CSS, images,
scripts) with cache-friendly names, HTML error pages, and, with `auth`, a
[cookie sign-in](sign-in.md) so people can use the pages in a browser.

A page never reads the database itself. It runs actions, through the same pipeline as REST and
GraphQL, so the policy, the tenancy rules, the rate limits and the audit log apply exactly as they do
on the API. A page can only show what the same person could fetch over REST.

## Turning it on

```python
# config/app.py
features = ["views"]                       # pages for anonymous visitors only
features = ["database", "auth", "views"]   # pages with a cookie sign-in
```

```sh
pip install "Bast[views]"
```

Without the extra, start-up stops with `'views' needs: pip install 'Bast[views]'`.

`panther new NAME --pages` starts a project with the feature on, a home page, `templates/` and `static/`;
`panther new NAME --sign-in` adds the sign-in too. `panther create:view NAME` adds one page to a project
([CLI](../cli/commands.md#createview)).

Add the package that holds your pages to `modules` in `app.py`, as you do for actions:

```python
def create_app(settings: Settings | None = None) -> Bast:
    return Bast(modules=["models", "policies", "actions", "views"], settings=settings)
```

## A basic example

```python
# views/orders.py
from bast.views import Page, Rendered, Redirect, form, page


@page("/orders/{order_id:int}")
async def show_order(page: Page, order_id: int) -> Rendered:
    order = await page.run("get_order", order_id=order_id)
    return await page.render("orders/show.html", order=order)


@form("/orders/{order_id:int}/approve")
async def approve_order(page: Page, order_id: int) -> Redirect:
    await page.run("approve_order", order=order_id, note=page.form.get("note"))
    return page.redirect(f"/orders/{order_id}")
```

```html+jinja
{# templates/orders/show.html #}
{% extends "base.html" %}
{% block content %}
<h1>Order {{ order.id }}</h1>
<p>{{ order.status }} — {{ order.total }}</p>
<form method="post" action="/orders/{{ order.id }}/approve">
  {{ csrf_field() }}
  <input name="note">
  <button>Approve</button>
</form>
{% endblock %}
```

`GET /orders/7` runs `get_order` as the signed-in user. If their policy refuses it, or the order is in
another organization, the visitor gets the same answer REST gives (a 403 or 404 page). The form posts to
`/orders/7/approve`, which checks the CSRF token, runs `approve_order`, and redirects back.

## Pages and forms

- `@page(path)` registers a `GET` handler (`HEAD` too); `@form(path)` a `POST` one. The path uses
  Starlette's syntax (`/orders/{order_id:int}`), and each path parameter must be a parameter of the handler.
  A handler is an `async def` that takes the `Page` first. With [public ids](../models.md#public-ids), take
  the id as text (`/orders/{order_id}`, `order_id: str`) and pass it to `page.run`: the action resolves the
  public id, and an integer gets the action's `422` page. A template sees `id` as the public id.
- A handler returns `await page.render(...)` or `page.redirect(...)`. Nothing else: there is no way to
  return a raw response.
- Two pages on the same method and path, or a page on a path another part of the app serves (`/api/...`,
  `/graphql`, `/health`, `/ready`, `/mcp`, `STATIC_URL`, a sign-in route), stop the app at start-up.

What the `Page` gives a handler:

| Name | What it is |
|---|---|
| `await page.run(action, **inputs)` | Runs a served action (its name, or its class) as the visitor and returns its result as a template sees it (plain dicts and lists, through the action's output model, so a Model's hidden fields never reach a template; for other classes see [where no type names the class](../limitations.md#where-no-type-names-the-class)). Errors are raised as on any door. |
| `await page.render(template, status=200, **context)` | The template rendered with `context`, plus `current_user`, `csrf_token()` and `csrf_field()`. |
| `page.redirect(path)` | A `303` to `path`, which must be a path on this site (`/...`). Anything else is a `ValueError`: no open redirects. |
| `page.query` | The query string: `page.query["q"]`, `page.query.get("q")`, `page.query.getlist("tag")`. |
| `page.form` | The posted form (a `@form` handler only), the same way. |
| `page.user` | The signed-in user (`id`, `email`, `name`), or `None`. |
| `page.actor`, `page.organization_id` | Who actions run as, and in which organization. |

Rules that keep a page honest:

- **Only `page.run` reads data.** No context is open in a handler, so `Model.where(...)` there raises, as it
  does anywhere outside an action.
- **A `@page` (a `GET`) cannot run a mutating action**: it is a server error (500). A `GET` is not
  CSRF-checked and a browser may prefetch it. Change things in a `@form` handler.
- **Internal actions are never run by a page** (`internal = True` actions stay internal).
- **Every action a page runs is audited with `via="page"`**, and rate-limited on the `page` door.

A form is read as `application/x-www-form-urlencoded`, at most `VIEWS_FORM_MAX_BYTES` (one million bytes), and never
more than the app's `REQUEST_MAX_BYTES` (one MiB): the smaller of the two applies.
A larger one is a `413` page and a multipart form a `415` page: to upload a file from a page, use a
[direct-to-storage upload link](storage.md).

## Templates

Templates live in `templates/` (`VIEWS_TEMPLATES_DIR`), relative to where the app runs. Bast's own
templates (`bast/sign_in.html`, `bast/error.html`, ...) come after yours: write a file of the same name to
replace one.

**Escaping is always on.** Every value is HTML-escaped, in text and in attributes, and nothing turns that off
for a whole template:

- `{% autoescape false %}` is refused when the template is compiled.
- Jinja's `|safe` filter does not exist.
- To show HTML you built from trusted parts, mark that one value: `{{ value|trusted_html }}` in a template, or
  `trusted_html(value)` from `bast.views` in Python. Search your code for `trusted_html` to find every place a
  page shows unescaped HTML. Never use it on anything a user typed.
- A `markupsafe.Markup` value is not escaped either: it makes the same promise under another name.

**A missing value is an error.** A variable the page did not pass, or a field the value does not have
(`{{ order.totl }}`), stops the render with an error (a 500 page) instead of printing nothing. To make a value
optional, ask: `{% if note is defined %}`. With `DEBUG` off the error page says nothing about the cause; with it
on, it shows the error's message, never the template's source or the settings.

**Check every template in CI.** Python's type checker cannot see inside templates, so check them:

```sh
panther views:check
```

compiles every template (yours and Bast's) without rendering it and lists the problems with their lines: every
unknown filter or test, and a template's first syntax error or attempt to turn escaping off (Jinja stops reading a
template there). Hidden files such as `.DS_Store` are skipped. It exits 1 when there is a problem. In a test suite,
`check_templates()` from `bast.testing` does the same ([Testing pages](../testing/pages.md#check-every-template)).
Neither can know which variables a page passes: a page test that renders it finds those.

A template whose name ends in `.txt` is plain text: not escaped, served as `text/plain`. Use it for the text
part of an email, never for HTML. An HTML template cannot include, extend or import a `.txt` one (it would put
unescaped text in the page): the template does not compile, or, for a name worked out while rendering, the render
fails. Put what both share in an `.html` template.

What every template gets:

| Name | What it is |
|---|---|
| `current_user` | The signed-in user, or `None` (in a page). |
| `csrf_field()` | The hidden `_csrf` input a form needs (in a page). |
| `csrf_token()` | The token alone, for an `X-CSRF-Token` header when a script posts with `fetch`. |
| `static(path)` | The URL of a static file (below). |

With `DEBUG` on, an edited template is picked up on the next request; otherwise each is compiled once.
`VIEWS_TEMPLATES_DIR` is relative to the directory the app starts in; when you set it and it is not there, start-up
logs a warning and only Bast's own templates are found.

`render(template, **context)` from `bast.views` renders a template outside a request (no user, no CSRF
token), for a preview or a document.

## Static files

Files in `static/` (`VIEWS_STATIC_DIR`) are served under `/static` (`STATIC_URL`). Link them with
`static()`:

```html+jinja
<link rel="stylesheet" href="{{ static('css/app.css') }}">
```

Outside `DEBUG` that gives `/static/css/app.3f2a1b9c0d4e.css`: the name carries the start of the file's
sha256, and the file is served with `Cache-Control: public, max-age=31536000, immutable`. A changed file
gets a new name, so a browser or CDN may keep a name forever. The names are read once at start-up: a file
added later is served after a restart. In `DEBUG` the plain name is used and served with `no-cache` and an
`ETag`, so an edit shows on reload.

Never served (a `404`): a path with `..` or `.` in it (encoded or not), a hidden file or directory (a name
starting with `.`, such as `.env` or `.git`), a backslash, and anything that, once symbolic links are
followed, is outside the static directory.

In production, put your reverse proxy or a CDN in front of `STATIC_URL`. Files your users upload belong in
[storage](storage.md), served through its expiring links, not in `static/`.

## Errors

An error a handler does not catch becomes an HTML page with the matching status. (A path no page, API route or
static file serves, or a method a path does not take, gets the app's JSON `404` or `405`, as on the API.)

| Error | Page |
|---|---|
| Nobody is signed in and the action needs someone | `303` to the sign-in page, then back (with `auth`) |
| `PolicyDenied` | `403` |
| `NotFound` (also another organization's record) | `404` |
| `InvalidInput` | `422` |
| `RateLimited` | `429`, with `Retry-After` |
| Anything else | `500`, "Something went wrong on our side." |

The page is your `templates/errors/<status>.html` if you have one, else `bast/error.html`. It gets
`status`, `message` and `detail`. A client error shows its message (escaped). A server error shows nothing
about the cause and logs the traceback; with `DEBUG` on, `detail` holds the exception's class and message.
A template's source and the settings are never shown.

A handler may catch an error to answer differently, such as showing a form again with its message:

```python
from bast.errors import InvalidInput


@form("/customers")
async def create_customer(page: Page) -> Rendered | Redirect:
    try:
        customer = await page.run("create_customer", name=page.form.get("name", ""))
    except InvalidInput as error:
        return await page.render("customers/new.html", status=422, error=error.message)
    return page.redirect(f"/customers/{customer['id']}")
```

## Security headers

Every page response has:

- `Content-Security-Policy`: `VIEWS_CSP`, by default
  `default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'`. No
  inline scripts or styles: put them in static files. A policy without `frame-ancestors` stops the app at
  start-up.
- `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`.
- `Cache-Control: no-store` when someone is signed in or a cookie is set, so a shared cache never keeps a
  personal page.

## CSRF on forms

Every `POST` to a page is checked before its handler runs, and refused with a `403` page when it fails:

1. The [cross-site guard's](../how-to/csrf.md) rules: a request a browser marks as sent from another site is
   refused. A bearer token does not exempt a page post (pages never read one).
2. A CSRF token, in the `_csrf` form field (`csrf_field()`) or the `X-CSRF-Token` header. For a signed-in
   visitor it is tied to their session; for an anonymous one (the sign-in form) to a `__Host-bast_csrf`
   cookie. A token from another session, or none, is refused.

The token check cannot be turned off. `CSRF_PROTECTION=false` turns off only the first step.

## Mail from templates

With `views` and `mail` on, `send` renders its bodies from your templates:

<!-- skip: next "needs a built app with views and mail on" -->
```python
from bast.mail import send

await send("ada@example.com", "Welcome", template="mail/welcome", context={"name": "Ada"})
```

That renders `templates/mail/welcome.html` (escaped) as the HTML body and `templates/mail/welcome.txt`, if it
exists, as the text body. See [Mail](mail.md).

## Settings

| Setting | Default | What it does |
|---|---|---|
| `VIEWS_TEMPLATES_DIR` | `templates` | Your templates, relative to where the app runs. |
| `VIEWS_STATIC_DIR` | `static` | Your static files. |
| `STATIC_URL` | `/static` | Where static files are served. A path of its own (not `/`). |
| `VIEWS_CSP` | see above | Every page's `Content-Security-Policy`. Must have `frame-ancestors`. |
| `VIEWS_FORM_MAX_BYTES` | `1000000` | The largest form a page accepts. |

The [sign-in's settings](sign-in.md#settings) are on its page. All are in the
[settings reference](../reference/settings.md#views).

## Testing

`client.browser()` gives a browser that keeps cookies and fills in CSRF tokens. See
[Testing pages](../testing/pages.md).

## Limitations

- Pages cannot return JSON, files or streams: that is what the API is for.
- No multipart forms on pages. Upload with a storage link.
- One template directory and one static directory per app.
- No asset pipeline: Bast hashes and serves the files you give it, it does not build or minify them.
- No helpers for any front-end library: pages are plain HTML and form posts. A script of your own can post
  with `fetch` and the `X-CSRF-Token` header.

## Related

- [Cookie sign-in](sign-in.md)
- [Refuse cross-site requests (CSRF)](../how-to/csrf.md)
- [API reference: views](../reference/views.md)
