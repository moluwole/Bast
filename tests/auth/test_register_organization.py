"""`REGISTER_ORGANIZATION` (17tnw2bv5tj): with `organizations` on, `required` (the default) serves `Register`, which
creates the organization; `off` serves the user-only `RegisterWithoutOrganizations` under the same name, path and
GraphQL field. And an override's `Extra` reaches every door through `bast.testing`."""

from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import ValidationError

from bast import Bast, Context, ExtraInput, Settings
from bast._context import context, system
from bast.auth import User
from bast.auth.actions import Register, RegisterWithoutOrganizations
from bast.errors import ConfigurationError
from bast.organizations import Membership, Organization
from tests.auth.test_auth_actions_switch import FEATURES, ORGANIZATIONS, _app, _mutations, _names, _running  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")
PASSWORD = "a-long-password-1"
SIGN_UP = {"email": "ada@example.com", "password": PASSWORD, "name": "Ada"}


def _register(app: Bast) -> Any:
    [spec] = [spec for spec in app.specs if spec.switch == "register"]
    return spec


def test_the_default_is_required(settings: Settings) -> None:
    assert Settings().register_organization == "required"


def test_the_setting_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REGISTER_ORGANIZATION", "off")
    assert Settings().register_organization == "off"


def test_an_unknown_value_is_refused() -> None:
    with pytest.raises(ValidationError):
        Settings(register_organization="optional")  # type: ignore[arg-type]


def test_required_serves_register_with_organizations(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, features=ORGANIZATIONS)
    spec = _register(app)
    assert (spec.name, spec.action_cls) == ("register", Register)
    assert "organization_name" in spec.input_model.model_fields


def test_off_serves_the_user_only_register_on_the_same_name_path_and_field(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    off = settings.model_copy(update={"register_organization": "off"})
    app = _app(off, tmp_path, features=ORGANIZATIONS)
    spec = _register(app)
    assert spec.action_cls is RegisterWithoutOrganizations
    assert "organization_name" not in spec.input_model.model_fields
    assert spec.path == "/auth/register"
    assert "register" in _mutations(app)
    assert "register" not in _names(app)  # Register itself is not served


def test_off_has_no_effect_without_organizations(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    for value in ("required", "off"):
        app = _app(settings.model_copy(update={"register_organization": value}), tmp_path, features=FEATURES)
        assert _register(app).action_cls is RegisterWithoutOrganizations


def test_the_switch_still_turns_off_the_user_only_register(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    off = settings.model_copy(update={"register_organization": "off"})
    app = _app(off, tmp_path, features=ORGANIZATIONS, auth_actions={"register": False})
    assert [spec for spec in app.specs if spec.switch == "register"] == []


async def test_off_signs_up_without_an_organization(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    off = settings.model_copy(update={"register_organization": "off"})
    app = _app(off, tmp_path, features=ORGANIZATIONS)
    async with _running(app) as client:
        answered = await client.rest.post("/api/auth/register", json=SIGN_UP)
        assert answered.status_code == 200, answered.text
        assert "access_token" in answered.json() and "organization_id" not in answered.json()
        refused = await client.rest.post("/api/auth/register", json={**SIGN_UP, "email": "b@example.com", "organization_name": "Acme"})
        assert refused.status_code == 422, refused.text
        async with context(actor=SYSTEM, org=None):
            assert await User.where(email="ada@example.com").first() is not None
            assert await Organization.where().get() == []
            assert await Membership.where().get() == []


class _Terms(ExtraInput):
    accept_terms: Literal[True]
    referral_code: str | None = None


@pytest.mark.parametrize("register_organization", ["required", "off"])
async def test_an_override_extra_on_every_door_through_the_test_client(
    settings: Settings, tmp_path: Path, fresh_process: None, register_organization: str
) -> None:
    builtin = Register if register_organization == "required" else RegisterWithoutOrganizations
    seen: list[str] = []

    class TermsRegister(builtin, override=True):  # type: ignore[valid-type,misc]
        """Sign up, accepting the terms."""

        Extra = _Terms

        async def new_account(self, ctx: Context, user: User, extra: ExtraInput) -> None:
            assert isinstance(extra, _Terms)
            seen.append(f"{user.email} {extra.referral_code}")

    configured = settings.model_copy(update={"register_organization": register_organization})
    app = _app(configured, tmp_path, features=ORGANIZATIONS)
    assert _register(app).action_cls is TermsRegister
    payload = {**SIGN_UP, **({"organization_name": "Acme"} if builtin is Register else {})}
    async with _running(app) as client:
        refused = await client.rest.post("/api/auth/register", json={**payload, "accept_terms": False})
        assert refused.status_code == 422, refused.text
        assert "accept_terms" in refused.text
        answered = await client.rest.post("/api/auth/register", json={**payload, "accept_terms": True})
        assert answered.status_code == 200, answered.text
        org = ', organizationName: "Beta"' if builtin is Register else ""
        sign_up = f'email: "grace@example.com", password: "{PASSWORD}", name: "Grace"{org}, acceptTerms: true, referralCode: "R-1"'
        result = await client.graphql(f"mutation {{ register({sign_up}) }}")
        assert "errors" not in result, result
    assert seen == ["ada@example.com None", "grace@example.com R-1"]


async def test_register_run_directly_under_off_is_refused_by_name(database: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import run_action
    from bast._context import ANONYMOUS
    from bast.actions import spec_for
    from bast.hooks import get_hooks

    monkeypatch.setattr(get_hooks(), "register_user_only", True)  # as an app built with REGISTER_ORGANIZATION=off
    with pytest.raises(ConfigurationError, match="^register is not served when REGISTER_ORGANIZATION is 'off'"):
        await run_action(
            spec_for(Register), {**SIGN_UP, "organization_name": "Acme"}, actor=ANONYMOUS, organization_id=None, via="internal"
        )
    # and the user-only one runs, with organizations on
    answered = await run_action(spec_for(RegisterWithoutOrganizations), SIGN_UP, actor=ANONYMOUS, organization_id=None, via="internal")
    assert "access_token" in answered


async def test_the_app_decides_when_it_is_built_not_from_later_process_settings(
    settings: Settings, tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import settings as bast_settings

    user_only = _app(settings.model_copy(update={"register_organization": "off"}), tmp_path, features=ORGANIZATIONS)
    # the process settings change after the app is built (Bast.__init__ made them the app's)
    monkeypatch.setattr(bast_settings, "_settings", bast_settings.get_settings().model_copy(update={"register_organization": "required"}))
    async with _running(user_only) as client:
        answered = await client.rest.post("/api/auth/register", json=SIGN_UP)
        assert answered.status_code == 200, answered.text
        assert "organization_id" not in answered.json()


@pytest.mark.parametrize(
    ("register_organization", "builtin", "served"),
    [("off", Register, "RegisterWithoutOrganizations"), ("required", RegisterWithoutOrganizations, "Register")],
)
def test_an_override_of_the_register_the_setting_does_not_serve_is_refused(
    settings: Settings,
    tmp_path: Path,
    fresh_process: None,
    register_organization: str,
    builtin: type[Register] | type[RegisterWithoutOrganizations],
    served: str,
) -> None:
    class MismatchedRegister(builtin, override=True):  # type: ignore[valid-type,misc]
        """Sign up the app's way."""

    configured = settings.model_copy(update={"register_organization": register_organization})
    with pytest.raises(ConfigurationError) as raised:
        _app(configured, tmp_path, features=ORGANIZATIONS)
    message = str(raised.value)
    assert "MismatchedRegister" in message and f"REGISTER_ORGANIZATION is {register_organization!r}" in message
    assert f"override {served} instead" in message


def test_a_mismatched_override_is_not_refused_when_register_is_switched_off(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    class UnusedRegister(Register, override=True):  # pyright: ignore[reportUnusedClass]
        """Sign up the app's way."""

    configured = settings.model_copy(update={"register_organization": "off"})
    app = _app(configured, tmp_path, features=ORGANIZATIONS, auth_actions={"register": False})
    assert [spec for spec in app.specs if spec.switch == "register"] == []
