# Testing pages

With the [`views` feature](../features/views.md), `client.browser()` gives a test a browser on the running
app: it keeps cookies between requests, signs in through the sign-in form, and fills in the CSRF token of the
last page it loaded when it posts a form. This page assumes the setup from [Testing a Bast app](index.md).

```python
from bast.testing import TestClient


async def test_a_clerk_sees_only_their_organizations_orders(client: TestClient) -> None:
    ada = await client.users.create(email="ada@example.com", password="a long passphrase")
    # Seed an organization with Ada as a member, and orders in it (#1) and in another organization (#9),
    # as your other tests do.

    browser = client.browser()
    (await browser.get("/orders")).assert_redirects_to("/sign-in?next=%2Forders")

    (await browser.sign_in("ada@example.com", "a long passphrase", next="/orders")).assert_redirects_to("/orders")
    page = await browser.get("/orders")
    page.assert_status(200).assert_contains("Order #1").assert_not_contains("Order #9")

    done = await browser.submit("/orders/1/approve", {"note": "<b>ok</b>"})
    done.assert_redirects_to("/orders/1")
    (await browser.get("/orders/1")).assert_contains("&lt;b&gt;ok&lt;/b&gt;")  # escaped
```

## The browser

| Call | What it does |
|---|---|
| `client.browser()` | A new browser, signed out, with its own cookies. Two browsers are two people (or one person's laptop and phone). |
| `await browser.get(path, params=...)` | Loads a page. Redirects are not followed: assert on them, or `get` the `location`. |
| `await browser.submit(path, data)` | Posts a form, with the CSRF token of the last page loaded. `token_from="/path"` loads that page first for its token; `csrf=False` posts without one, to test the refusal. |
| `await browser.sign_in(email, password, next="/")` | Loads the sign-in form and posts it. |
| `await browser.sign_out()` | Posts the sign-out form. |
| `browser.signed_in` | Whether the browser holds a session cookie. |
| `browser.http` | The underlying `httpx.AsyncClient`, for anything else. |

Each call returns a `PageResult`:

| Name | What it is |
|---|---|
| `status`, `html`, `location`, `response` | The status, the body, where a redirect goes, and the raw response. |
| `assert_status(code)` | Fails with the start of the page when the status differs. |
| `assert_contains(text)`, `assert_not_contains(text)` | Whether `text` appears in the HTML exactly as given, so `<` must be markup, not `&lt;`. |
| `assert_redirects_to(path)` | A redirect to exactly `path`. |
| `csrf_token()` | The token in the page's first form, if any. |

The assertions return the result, so they chain.

The browser uses `https` (the session cookie is `Secure`), or plain http when `DEBUG` is on and `APP_URL` is
on `localhost`, where the development cookie is used.

## Check every template

A template is not checked by Python's type checker. `check_templates()` compiles every template of the app
(yours and Bast's) and fails, listing each one with its line, on a syntax error, an unknown filter or test, or
escaping turned off:

```python
from bast.testing import TestClient, check_templates


async def test_every_template_compiles(client: TestClient) -> None:
    check_templates(client.app)
```

It does not render anything, so it cannot know which variables a page passes; a missing one fails the first
render of that page (templates are strict), which a page test finds. `panther views:check` does the same from
the command line.

## What to test

- **What a page shows is what the action allows.** Sign in as each role and check the page shows, and hides,
  the same records the action returns over REST: `client.as_user(...).call("list_orders")` next to
  `browser.get("/orders")`.
- **Escaping.** Save a value with markup in it and check the page shows it escaped.
- **Forms refuse a missing token.** `browser.submit(path, data, csrf=False)` is a `403`, and nothing changed.
- **Signed out means signed out.** After `browser.sign_out()`, the same browser gets the sign-in redirect.

## Related

- [Pages and templates](../features/views.md)
- [Cookie sign-in](../features/sign-in.md)
- [Auth, policies and tenancy](auth-and-tenancy.md)
