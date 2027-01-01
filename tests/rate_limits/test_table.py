"""The limit table: built-in auth limits, the precedence rule, and `config/rate_limits.py`."""

import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

import bast.auth.actions  # noqa: F401  (registers the auth actions)
from bast.actions import ActionSpec, registry
from bast.config import load_rate_limits_config
from bast.errors import ConfigurationError
from bast.rate_limits import RateLimit
from bast.rate_limits.table import BUILT_IN, resolve_table

DEFAULT = (RateLimit("100/minute"),)


def _spec(name: str, own: tuple[RateLimit, ...] | None = None) -> ActionSpec:
    return replace(registry["login"], name=name, rate_limits=own)


def test_table_precedence() -> None:
    override = (RateLimit("1/minute"),)
    own = (RateLimit("2/minute"),)
    table = resolve_table(
        registered=[_spec("a"), _spec("b"), _spec("login"), _spec("c"), _spec("d")],
        served=[_spec("a", own), _spec("b", own), _spec("login"), _spec("c"), _spec("d", own)],
        default=DEFAULT,
        overrides={"a": override, "d": ()},
    )
    assert table["a"] == override  # override beats own
    assert table["b"] == own  # own beats default
    assert table["login"] == BUILT_IN["login"]  # built-in beats default
    assert table["c"] == DEFAULT  # default last
    assert "d" not in table  # () override removes (even over own)


def test_empty_override_removes_built_in() -> None:
    table = resolve_table(registry.values(), [registry["login"]], DEFAULT, {"login": ()})
    assert "login" not in table


def test_empty_default_omits_actions() -> None:
    assert resolve_table([_spec("x")], [_spec("x")], (), {}) == {}


def test_unknown_override_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"config/rate_limits\.py: no action named 'nope'"):
        resolve_table(registry.values(), [registry["login"]], (), {"nope": DEFAULT})


def test_unknown_input_field_in_override_refused() -> None:
    bad = (RateLimit("5/minute", by="input:emial"),)
    with pytest.raises(ConfigurationError, match=r"config/rate_limits\.py: login has no input field named 'emial'"):
        resolve_table(registry.values(), [registry["login"]], (), {"login": bad})


def test_unknown_input_field_in_unserved_override_refused() -> None:
    bad = (RateLimit("5/minute", by=("ip", "input:emial")),)
    with pytest.raises(ConfigurationError, match=r"register has no input field named 'emial'"):
        resolve_table(registry.values(), [registry["register_without_organizations"]], (), {"register": bad})


def test_unknown_input_field_in_own_limits_refused() -> None:
    own = _spec("mine", (RateLimit("5/minute", by="input:emial"),))
    with pytest.raises(ConfigurationError, match=r"Login\.rate_limits: mine has no input field named 'emial'"):
        resolve_table([own], [own], (), {})


def test_unknown_input_field_in_built_in_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(BUILT_IN, "refresh", (RateLimit("5/minute", by="input:emial"),))  # pyright: ignore[reportArgumentType]
    with pytest.raises(ConfigurationError, match=r"built-in limits: refresh has no input field named 'emial'"):
        resolve_table(registry.values(), [registry["refresh"]], (), {})


def test_default_input_field_checked_per_action() -> None:
    default = (RateLimit("5/minute", by="input:email"),)
    # The default reaches every served action without limits of its own; `x` is login's spec, so has `email`.
    no_email = replace(registry["refresh"], name="y", rate_limits=None)
    assert resolve_table([_spec("x"), no_email], [_spec("x")], default, {}) == {"x": default}
    with pytest.raises(ConfigurationError, match=r"config/rate_limits\.py \(default\): y has no input field named 'email'"):
        resolve_table([_spec("x"), no_email], [_spec("x"), no_email], default, {})


class Aliased(BaseModel):
    email: str = Field(alias="emailAddress")
    code: str = Field(validation_alias="codeIn")
    pick: str = Field(validation_alias=AliasChoices("pickIn", "pick2"))
    plain: str = ""


class AliasedByName(Aliased):
    model_config = ConfigDict(populate_by_name=True)


def _limited(model: type[BaseModel], part: str) -> dict[str, tuple[RateLimit, ...]]:
    spec = replace(registry["login"], name="x", input_model=model, rate_limits=None)
    return resolve_table([spec], [spec], (), {"x": (RateLimit("5/minute", by=part),)})


@pytest.mark.parametrize("key", ["emailAddress", "codeIn", "pickIn", "pick2", "plain"])
def test_input_keys_the_client_sends_accepted(key: str) -> None:
    # The limiter reads the raw input, keyed as the client sent it: the alias, never the field name.
    assert "x" in _limited(Aliased, f"input:{key}")


@pytest.mark.parametrize("name", ["email", "code", "pick"])
def test_aliased_field_name_refused(name: str) -> None:
    with pytest.raises(ConfigurationError, match=rf"x has no input field named '{name}'"):
        _limited(Aliased, f"input:{name}")


@pytest.mark.parametrize("name", ["email", "code", "pick", "emailAddress"])
def test_field_name_accepted_when_the_model_validates_by_name(name: str) -> None:
    assert "x" in _limited(AliasedByName, f"input:{name}")


def test_alias_refused_when_the_model_does_not_validate_by_alias() -> None:
    class NamesOnly(BaseModel):
        model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)
        email: str = Field(alias="emailAddress")

    assert "x" in _limited(NamesOnly, "input:email")
    with pytest.raises(ConfigurationError, match="no input field named 'emailAddress'"):
        _limited(NamesOnly, "input:emailAddress")


def test_config_package_named_in_errors() -> None:
    with pytest.raises(ConfigurationError, match=r"myapp/config/rate_limits\.py: no action named 'nope'"):
        resolve_table(registry.values(), [], (), {"nope": DEFAULT}, where="myapp/config/rate_limits.py")


def test_registered_unserved_override_accepted() -> None:
    table = resolve_table(registry.values(), [registry["register_without_organizations"]], (), {"register": DEFAULT})
    assert "register" not in table
    assert "register_without_organizations" in table


def test_register_variants_have_builtins() -> None:
    assert BUILT_IN["register"] == BUILT_IN["register_without_organizations"] == (RateLimit("10/hour", by="ip", fail="closed"),)
    for name in BUILT_IN:
        assert name in registry


def test_built_in_values() -> None:
    assert BUILT_IN["login"] == (
        RateLimit("20/minute", by="ip", fail="closed"),
        RateLimit("10/hour", by="input:email", burst=5, fail="closed"),
    )
    assert BUILT_IN["refresh"] == (RateLimit("30/minute", by="ip", fail="closed"),)
    assert BUILT_IN["request_password_reset"] == (
        RateLimit("5/hour", by="ip", fail="closed"),
        RateLimit("3/hour", by="input:email", fail="closed"),
    )
    assert BUILT_IN["reset_password"] == (RateLimit("10/hour", by="ip", fail="closed"),)
    assert BUILT_IN["accept_invitation"] == (
        RateLimit("20/minute", by="ip", fail="closed"),
        RateLimit("10/hour", by="input:token", fail="closed"),
    )
    assert BUILT_IN["lookup_invitation"] == (RateLimit("20/minute", by="ip", fail="closed"),)


# --- config/rate_limits.py -------------------------------------------------------------------------


def _write(root: Path, source: str) -> None:
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "__init__.py").write_text("")
    (root / "config" / "rate_limits.py").write_text(source)


def _config_modules() -> dict[str, Any]:
    return {n: m for n, m in sys.modules.items() if n == "config" or n.startswith("config.")}


@pytest.fixture
def fresh_config_modules() -> Iterator[None]:
    """No `config` package imported before the test, and none left behind by it."""
    saved = _config_modules()
    for name in saved:
        del sys.modules[name]
    try:
        yield
    finally:
        for name in _config_modules():
            del sys.modules[name]
        sys.modules.update(saved)


def test_config_file_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_rate_limits_config() is None
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    assert load_rate_limits_config() is None


def test_config_file_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    _write(
        tmp_path,
        "from bast import RateLimit\n"
        'default = (RateLimit("60/minute", by="ip"),)\n'
        'limits = {"login": (RateLimit("5/minute", by="ip"),), "refresh": ()}\n',
    )
    monkeypatch.chdir(tmp_path)
    assert load_rate_limits_config() == (
        (RateLimit("60/minute", by="ip"),),
        {"login": (RateLimit("5/minute", by="ip"),), "refresh": ()},
    )
    assert str(tmp_path) not in sys.path


def test_config_file_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    _write(tmp_path, "")
    monkeypatch.chdir(tmp_path)
    assert load_rate_limits_config() == ((), {})


@pytest.mark.parametrize(
    "source",
    [
        "default = 'x'\n",
        "default = [1]\n",
        "limits = ['a']\n",
        "limits = {1: ()}\n",
        "limits = {'a': 'x'}\n",
        "limits = {'a': (1,)}\n",
    ],
)
def test_config_file_bad_types_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None, source: str
) -> None:
    _write(tmp_path, source)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError, match=r"config/rate_limits\.py"):
        load_rate_limits_config()


def test_sign_in_follows_logins_override_and_own_limits() -> None:
    import bast.views.signin  # noqa: F401  (registers sign_in)

    tight = (RateLimit("3/hour", by="input:email", fail="closed"),)
    table = resolve_table(registry.values(), [registry["login"], registry["sign_in"]], DEFAULT, {"login": tight})
    assert table["sign_in"] == table["login"] == tight  # same limits, so one counter
    table = resolve_table(registry.values(), [registry["login"], registry["sign_in"]], DEFAULT, {"login": ()})
    assert "sign_in" not in table and "login" not in table
    own = (RateLimit("5/hour", by="ip"),)
    sign_in_own = (RateLimit("7/hour", by="ip"),)
    table = resolve_table(
        [_spec("login", own), registry["sign_in"]], [_spec("login", own), registry["sign_in"]], DEFAULT, {}
    )
    assert table["sign_in"] == own
    table = resolve_table(registry.values(), [registry["sign_in"]], DEFAULT, {"sign_in": sign_in_own, "login": tight})
    assert table["sign_in"] == sign_in_own  # its own override still wins
    assert resolve_table(registry.values(), [registry["sign_in"]], DEFAULT, {})["sign_in"] == BUILT_IN["sign_in"]


def test_limits_whose_doors_leave_out_pages_are_named() -> None:
    from bast.rate_limits.table import without_pages

    table = {
        "a": (RateLimit("1/minute"),),
        "b": (RateLimit("1/minute", doors=("rest", "graphql", "tool")),),
        "c": (RateLimit("1/minute"), RateLimit("2/minute", doors=("rest",))),
    }
    assert without_pages(table) == ["b", "c"]


def test_limits_whose_doors_leave_out_the_websocket_door_are_named() -> None:
    from bast.rate_limits.table import without_door

    table = {
        "a": (RateLimit("1/minute"),),
        "b": (RateLimit("1/minute", doors=("rest", "graphql", "tool")),),
        "c": (RateLimit("1/minute", doors=("rest", "websocket")),),
    }
    assert without_door(table, "websocket") == ["b"]
    assert without_door(table, "page") == ["b", "c"]


PASS = (RateLimit("5/minute", refuse="pass"),)


class AppOwn:
    """Stands in for an app's own action class (its module is not under `bast`)."""


def _app_spec(name: str, own: tuple[RateLimit, ...] | None = None) -> ActionSpec:
    return replace(registry["login"], name=name, action_cls=AppOwn, overrides=None, rate_limits=own)


def test_pass_in_default_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"config/rate_limits\.py: a 'pass' limit cannot be the default"):
        resolve_table([_app_spec("x")], [_app_spec("x")], PASS, {})


def test_pass_in_default_refused_even_when_no_action_gets_it() -> None:
    with pytest.raises(ConfigurationError, match="cannot be the default"):
        resolve_table([_app_spec("x", ())], [_app_spec("x", ())], PASS, {})


def test_pass_on_a_built_in_through_an_override_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"config/rate_limits\.py: 'login' is Bast's built-in"):
        resolve_table(registry.values(), [registry["login"]], (), {"login": PASS})


def test_pass_on_an_unserved_built_in_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"'register' is Bast's built-in"):
        resolve_table(registry.values(), [registry["register_without_organizations"]], (), {"register": PASS})


def test_pass_on_sign_in_through_logins_override_refused() -> None:
    import bast.views.signin  # noqa: F401  (registers sign_in)

    with pytest.raises(ConfigurationError, match=r"'login' is Bast's built-in"):
        resolve_table(registry.values(), [registry["sign_in"]], (), {"login": PASS})


def test_pass_on_an_override_extension_refused() -> None:
    # An app's `override=True` of a built-in is the built-in, extended (`is_bast_spec`): it cannot pass either.
    extension = replace(registry["login"], action_cls=AppOwn, overrides=registry["login"], rate_limits=PASS)
    with pytest.raises(ConfigurationError, match=r"AppOwn\.rate_limits: 'login' is Bast's built-in"):
        resolve_table([extension], [extension], (), {})


def test_pass_on_an_apps_own_action_accepted() -> None:
    own, entry = _app_spec("own", PASS), _app_spec("entry")
    table = resolve_table([own, entry], [own, entry], (), {"entry": PASS})
    assert table == {"own": PASS, "entry": PASS}


def test_pass_reaching_sign_in_through_an_unserved_login_extension_refused() -> None:
    import bast.views.signin  # noqa: F401  (registers sign_in)

    extension = replace(registry["login"], action_cls=AppOwn, overrides=registry["login"], rate_limits=PASS)
    with pytest.raises(ConfigurationError, match=r"'sign_in' is Bast's built-in"):
        resolve_table([extension, registry["sign_in"]], [registry["sign_in"]], (), {})


def _cached_spec(name: str, own: tuple[RateLimit, ...] | None = None) -> ActionSpec:
    from bast.cache import Cached

    return replace(_app_spec(name, own), cached=Cached(ttl=60))


def test_pass_on_a_cached_action_refused() -> None:
    # A cached answer would reach other callers, and a cache hit never runs `handle` to see the limit.
    spec = _cached_spec("cached_own", PASS)
    with pytest.raises(ConfigurationError, match=r"AppOwn\.rate_limits: 'cached_own' is cached"):
        resolve_table([spec], [spec], (), {})


def test_pass_on_a_cached_action_through_its_limits_entry_refused() -> None:
    spec = _cached_spec("cached_entry")
    with pytest.raises(ConfigurationError, match=r"config/rate_limits\.py: 'cached_entry' is cached"):
        resolve_table([spec], [spec], (), {"cached_entry": PASS})


def test_raise_on_a_cached_action_accepted() -> None:
    limits = (RateLimit("5/minute"),)
    spec = _cached_spec("cached_raise", limits)
    assert resolve_table([spec], [spec], (), {}) == {"cached_raise": limits}


# --- scope: one counter several actions share (17tnw2bv7wf) ------------------------------------------------------

SCOPED = RateLimit("60/10minutes", by="ip", scope="onboarding")


def test_scope_in_default_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"config/rate_limits\.py: a scoped limit cannot be the default"):
        resolve_table([_app_spec("x")], [_app_spec("x")], (SCOPED,), {})


def test_scope_in_default_refused_even_when_no_action_gets_it() -> None:
    with pytest.raises(ConfigurationError, match="a scoped limit cannot be the default"):
        resolve_table([_app_spec("x", ())], [_app_spec("x", ())], (SCOPED,), {})


def test_one_scope_on_several_actions_accepted() -> None:
    a, b = _app_spec("update_step", (SCOPED,)), _app_spec("complete")
    table = resolve_table([a, b], [a, b], (), {"complete": (SCOPED,)})
    assert table == {"update_step": (SCOPED,), "complete": (SCOPED,)}


def test_doors_fail_and_refuse_may_differ_within_a_scope() -> None:
    other = RateLimit("60/10minutes", by="ip", scope="onboarding", doors=("rest",), fail="closed", refuse="pass")
    a, b = _app_spec("update_step", (SCOPED,)), _app_spec("complete", (other,))
    assert resolve_table([a, b], [a, b], (), {}) == {"update_step": (SCOPED,), "complete": (other,)}


@pytest.mark.parametrize(
    ("other", "described"),
    [
        (RateLimit("30/10minutes", by="ip", scope="onboarding"), "30/10minutes by ip"),
        (RateLimit("60/10minutes", by="ip", burst=5, scope="onboarding"), "60/10minutes by ip, burst 5"),
        (RateLimit("60/10minutes", by="caller", scope="onboarding"), "60/10minutes by caller"),
    ],
    ids=["rate", "burst", "by"],
)
def test_a_scope_whose_limits_differ_refused_naming_both_actions(other: RateLimit, described: str) -> None:
    a, b = _app_spec("update_step", (SCOPED,)), _app_spec("complete", (other,))
    with pytest.raises(ConfigurationError) as caught:
        resolve_table([a, b], [a, b], (), {})
    assert str(caught.value) == (
        "Rate limits in scope 'onboarding' differ: update_step counts 60/10minutes by ip, complete counts "
        f"{described}; give every limit in one scope the same rate, burst and by"
    )


def test_a_scope_whose_by_parts_are_in_another_order_refused() -> None:
    # The parts' order is part of the counter, so ("ip", "actor") and ("actor", "ip") would count apart.
    a = _app_spec("a", (RateLimit("5/minute", by=("ip", "actor"), scope="s"),))
    b = _app_spec("b", (RateLimit("5/minute", by=("actor", "ip"), scope="s"),))
    with pytest.raises(ConfigurationError, match=r"a counts 5/minute by ip\+actor, b counts 5/minute by actor\+ip"):
        resolve_table([a, b], [a, b], (), {})


def test_two_rates_in_one_scope_on_one_action_refused() -> None:
    a = _app_spec("a", (RateLimit("5/minute", by="ip", scope="s"), RateLimit("50/hour", by="ip", scope="s")))
    with pytest.raises(ConfigurationError, match=r"scope 's' differ: a counts 5/minute by ip, a counts 50/hour by ip"):
        resolve_table([a], [a], (), {})


def test_a_scope_on_unserved_actions_is_not_checked() -> None:
    # Only what the app serves counts; a registered action it does not serve has no counter.
    a, b = _app_spec("a", (SCOPED,)), _app_spec("b", (RateLimit("1/minute", by="ip", scope="onboarding"),))
    assert resolve_table([a, b], [a], (), {}) == {"a": (SCOPED,)}


def test_a_scope_on_built_ins_through_overrides_accepted() -> None:
    shared = (RateLimit("10/hour", by="ip", fail="closed", scope="auth"),)
    table = resolve_table(
        registry.values(),
        [registry["login"], registry["request_password_reset"]],
        (),
        {"login": shared, "request_password_reset": shared},
    )
    assert table == {"login": shared, "request_password_reset": shared}


def test_limits_on_one_counter_written_differently_accepted() -> None:
    # The counter is the count, period, burst and parts: `burst` left out is the whole count, and 10minutes is 600s.
    a = _app_spec("a", (RateLimit("60/10minutes", by="ip", scope="onboarding"),))
    b = _app_spec("b", (RateLimit("60/600seconds", by=("ip",), burst=60, scope="onboarding"),))
    assert set(resolve_table([a, b], [a, b], (), {})) == {"a", "b"}


def test_sign_in_follows_a_scoped_login_override() -> None:
    import bast.views.signin  # noqa: F401  (registers sign_in)

    scoped = (RateLimit("3/hour", by="input:email", fail="closed", scope="auth"),)
    table = resolve_table(registry.values(), [registry["login"], registry["sign_in"]], DEFAULT, {"login": scoped})
    assert table["sign_in"] == table["login"] == scoped  # one scope, so one counter


# sign_in shares login's counters (SHARED_COUNTERS): a scope on only one of them would split that budget.
LOGIN_IP = RateLimit("20/minute", by="ip", fail="closed")
LOGIN_IP_AUTH = RateLimit("20/minute", by="ip", fail="closed", scope="auth")


def _sign_in_and_login(overrides: dict[str, tuple[RateLimit, ...]]) -> dict[str, tuple[RateLimit, ...]]:
    import bast.views.signin  # noqa: F401  (registers sign_in)

    return resolve_table(registry.values(), [registry["login"], registry["sign_in"]], DEFAULT, overrides)


@pytest.mark.parametrize(
    ("login", "sign_in", "described"),
    [
        (LOGIN_IP_AUTH, LOGIN_IP, "login counts 20/minute by ip in scope 'auth', sign_in counts it outside any scope"),
        (LOGIN_IP, LOGIN_IP_AUTH, "login counts 20/minute by ip outside any scope, sign_in counts it in scope 'auth'"),
        (
            LOGIN_IP_AUTH,
            replace(LOGIN_IP_AUTH, scope="other"),
            "login counts 20/minute by ip in scope 'auth', sign_in counts it in scope 'other'",
        ),
    ],
    ids=["login-only", "sign_in-only", "two-scopes"],
)
def test_a_scope_splitting_sign_in_from_login_refused(login: RateLimit, sign_in: RateLimit, described: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        _sign_in_and_login({"login": (login,), "sign_in": (sign_in,)})
    assert str(caught.value) == (
        f"Rate limits on sign_in and login would count apart: {described}. sign_in shares login's counters, so give "
        "both the same scope, or drop sign_in's own limits so it follows login's"
    )


def test_sign_in_and_login_in_one_scope_accepted() -> None:
    table = _sign_in_and_login({"login": (LOGIN_IP_AUTH,), "sign_in": (LOGIN_IP_AUTH,)})
    assert table["sign_in"] == table["login"] == (LOGIN_IP_AUTH,)


def test_sign_in_with_a_different_limit_than_a_scoped_login_accepted() -> None:
    # A different rate counts apart with or without scopes: nothing the scope split.
    other = RateLimit("5/minute", by="ip")
    table = _sign_in_and_login({"login": (LOGIN_IP_AUTH,), "sign_in": (other,)})
    assert table["sign_in"] == (other,)


def test_sign_in_beside_an_apps_own_login_is_not_checked() -> None:
    # An app's own `login` shares no counters with sign_in, so a scope on it splits nothing.
    import bast.views.signin  # noqa: F401  (registers sign_in)

    own_login = _app_spec("login", (LOGIN_IP_AUTH,))
    table = resolve_table([own_login, registry["sign_in"]], [own_login, registry["sign_in"]], (), {"sign_in": (LOGIN_IP,)})
    assert table == {"login": (LOGIN_IP_AUTH,), "sign_in": (LOGIN_IP,)}
