"""`Bast(audit_redaction=...)` and the `AUDIT_*` settings (17tnw2bvnj4): checked when the app is built, installed on
the hooks."""

import pytest
from pydantic import SecretStr

import bast
from bast import Bast
from bast._redaction import DEFAULT_AUDIT_REDACTION, AuditPrivacy
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.settings import Settings

FEATURES = ("database", "audit")

# Each test builds an app: without a fresh registry it would see the actions other test modules registered.
pytestmark = pytest.mark.usefixtures("fresh_process")


def test_the_defaults_are_the_safer_ones(settings: Settings) -> None:
    app = Bast(features=FEATURES, settings=settings)
    assert app.audit_privacy == AuditPrivacy(keys=DEFAULT_AUDIT_REDACTION, client_address="truncate", user_agent="keep")
    assert settings.audit_retention_days == 365
    assert settings.change_log_retention_days == 365
    assert bast.DEFAULT_AUDIT_REDACTION is DEFAULT_AUDIT_REDACTION


def test_the_app_mapping_replaces_the_default(settings: Settings) -> None:
    app = Bast(features=FEATURES, settings=settings, audit_redaction={"phone": "mask"})
    assert dict(app.audit_privacy.keys) == {"phone": "mask"}


def test_an_empty_mapping_redacts_no_personal_key(settings: Settings) -> None:
    assert dict(Bast(features=FEATURES, settings=settings, audit_redaction={}).audit_privacy.keys) == {}


def test_extending_the_default(settings: Settings) -> None:
    app = Bast(features=FEATURES, settings=settings, audit_redaction={**bast.DEFAULT_AUDIT_REDACTION, "phone": "hash"})
    assert dict(app.audit_privacy.keys) == {"email": "mask", "new_email": "mask", "phone": "hash"}


def test_it_needs_the_audit_feature(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="audit_redaction needs the 'audit' feature"):
        Bast(features=("database",), settings=settings, audit_redaction={"phone": "mask"})


def test_a_bad_mode_is_refused(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match=r"audit_redaction\['phone'\]: the mode must be remove, mask or hash"):
        Bast(features=FEATURES, settings=settings, audit_redaction={"phone": "blur"})  # type: ignore[dict-item]


def test_a_blank_key_is_refused(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="non-empty name"):
        Bast(features=FEATURES, settings=settings, audit_redaction={"": "mask"})


def test_hash_needs_an_app_key(settings: Settings) -> None:
    keyless = settings.model_copy(update={"app_key": None})
    with pytest.raises(ConfigurationError, match="needs APP_KEY"):
        Bast(features=FEATURES, settings=keyless, audit_redaction={"phone": "hash"})


def test_hash_derives_its_key_from_the_app_key(settings: Settings) -> None:
    app = Bast(features=FEATURES, settings=settings, audit_redaction={"phone": "hash"})
    assert app.audit_privacy.hash_key is not None
    assert settings.app_key is not None
    assert app.audit_privacy.hash_key != settings.app_key.get_secret_value().encode()
    other = settings.model_copy(update={"app_key": SecretStr("another-secret-key-at-least-32-bytes")})
    assert Bast(features=FEATURES, settings=other, audit_redaction={"phone": "hash"}).audit_privacy.hash_key != app.audit_privacy.hash_key


def test_no_hash_no_key_is_derived(settings: Settings) -> None:
    assert Bast(features=FEATURES, settings=settings).audit_privacy.hash_key is None


def test_the_policy_and_the_settings_are_installed_on_the_hooks(settings: Settings) -> None:
    tuned = settings.model_copy(update={"audit_client_address": "drop", "audit_user_agent": "drop"})
    app = Bast(features=FEATURES, settings=tuned, audit_redaction={"name": "remove"})
    installed = get_hooks().audit_privacy
    assert installed is app.audit_privacy
    assert (dict(installed.keys), installed.client_address, installed.user_agent) == ({"name": "remove"}, "drop", "drop")


def test_the_settings_are_checked() -> None:
    with pytest.raises(ConfigurationError, match="AUDIT_RETENTION_DAYS"):
        Settings(audit_retention_days=-1)
    with pytest.raises(ConfigurationError, match="CHANGE_LOG_RETENTION_DAYS"):
        Settings(change_log_retention_days=-1)
    with pytest.raises(ConfigurationError, match="AUDIT_CLIENT_ADDRESS"):
        Settings(audit_client_address="blur")  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="AUDIT_USER_AGENT"):
        Settings(audit_user_agent="truncate")  # type: ignore[arg-type]
    assert Settings(audit_retention_days=0, audit_client_address="keep").audit_retention_days == 0
