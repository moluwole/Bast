"""App-chosen error codes: `CredentialExpired`, `organization_not_found`, `BAST_ERROR_CODES`, `public_code` and the
`ERROR_CODES` setting."""

import pytest
from pydantic import SecretStr, ValidationError

from bast.errors import BAST_ERROR_CODES, CredentialExpired, Unauthenticated, public_code
from bast.hooks import OrganizationNotFound
from bast.settings import Settings, configure_settings


def _settings(**values: object) -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        app_key=SecretStr("test-secret-key-at-least-32-bytes-long"),
        **values,  # pyright: ignore[reportArgumentType]
    )


def test_credential_expired_is_an_unauthenticated_with_its_own_code() -> None:
    assert issubclass(CredentialExpired, Unauthenticated)
    assert CredentialExpired.code == "session_expired"
    assert CredentialExpired.status == 401
    assert CredentialExpired(credential="laptop").credential == "laptop"
    assert CredentialExpired().credential is None


def test_organization_not_found_has_its_own_code() -> None:
    assert OrganizationNotFound.code == "organization_not_found"
    assert OrganizationNotFound.status == 404


def test_bast_error_codes_lists_every_code() -> None:
    assert BAST_ERROR_CODES >= {
        "unauthenticated",
        "session_expired",
        "forbidden",
        "not_found",
        "organization_not_found",
        "validation_error",
        "too_large",
        "unsupported_media_type",
        "busy",
        "rate_limited",
        "ai_limit_reached",
        "ai_unavailable",
        "ai_refused",
        "ai_invalid_answer",
        "internal_error",
        "bad_request",
        "method_not_allowed",
        "unavailable",
        "too_many_connections",
    }


@pytest.mark.usefixtures("settings")
def test_public_code_is_the_code_itself_without_a_mapping() -> None:
    assert public_code("forbidden") == "forbidden"


def test_public_code_maps_a_bast_code(settings: Settings) -> None:
    configure_settings(settings.model_copy(update={"error_codes": {"forbidden": "FORBIDDEN"}}))
    assert public_code("forbidden") == "FORBIDDEN"
    assert public_code("not_found") == "not_found"
    assert public_code("EMAIL_NOT_VERIFIED") == "EMAIL_NOT_VERIFIED"


def test_an_unknown_key_is_refused() -> None:
    with pytest.raises(ValidationError) as caught:
        _settings(error_codes={"forbiden": "X"})
    assert "forbiden" in str(caught.value)
    assert "forbidden" in str(caught.value)


@pytest.mark.parametrize("value", ["", "1ABC", "has space", "x" * 65, "a\nb"])
def test_a_bad_value_is_refused(value: str) -> None:
    with pytest.raises(ValidationError):
        _settings(error_codes={"forbidden": value})


def test_error_codes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERROR_CODES", '{"forbidden":"FORBIDDEN"}')
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("APP_KEY", "test-secret-key-at-least-32-bytes-long")
    assert Settings().error_codes == {"forbidden": "FORBIDDEN"}
