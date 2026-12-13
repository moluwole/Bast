# Views

Import these from `bast.views` (the `views` feature, `pip install "Bast[views]"`). They are described, with
examples, in [Pages and templates](../features/views.md) and [Cookie sign-in](../features/sign-in.md).

## Pages

::: bast.views.pages.page

::: bast.views.pages.form

::: bast.views.pages.Page

::: bast.views.pages.Values

::: bast.views.pages.Rendered

::: bast.views.pages.Redirect

::: bast.views.cookies.SignedInUser

## Templates

::: bast.views.engine.trusted_html

::: bast.views.render

`panther views:check` and `bast.testing.check_templates()` compile every template; see
[Testing pages](../testing/pages.md#check-every-template).

## Testing

`TestClient.browser()` returns a `bast.testing.browser.Browser`; see [Testing pages](../testing/pages.md).

::: bast.testing.browser.Browser

::: bast.testing.browser.PageResult

::: bast.testing.browser.check_templates
