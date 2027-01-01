"""The `notifications` feature: what it needs, what it refuses at startup, and that off it costs nothing."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.modules import FEATURES, resolve
from bast.notifications import InAppContent, MailContent, Notification

REPO = Path(__file__).resolve().parent.parent.parent
PAIRS = ("database", "auth")


def test_notifications_follows_storage_in_the_feature_order() -> None:
    assert FEATURES.index("notifications") == FEATURES.index("storage") + 1


def test_notifications_needs_database(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="'notifications' needs 'database'"):
        resolve(["notifications"], settings)


def test_notifications_needs_auth(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="'notifications' needs 'auth'"):
        resolve(["database", "notifications"], settings)


def test_notifications_resolves_with_database_and_auth(settings: Settings) -> None:
    assert "notifications" in resolve([*PAIRS, "notifications"], settings)


MESSAGE = "InvoicePaid sends mail but the 'mail' feature is off: add 'mail' to features in config/app.py"


def test_a_mail_notification_in_an_app_module_with_mail_off_stops_startup(settings: Settings, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=MESSAGE):
        Bast(modules=["tests.apps.notifmail"], features=[*PAIRS, "notifications"], settings=settings)


def test_a_mail_notification_in_a_submodule_of_an_app_module_stops_startup(settings: Settings, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=MESSAGE):
        Bast(modules=["tests.apps.notifpkg"], features=[*PAIRS, "notifications"], settings=settings)


def test_a_mail_notification_with_mail_on_starts(settings: Settings, fresh_process: None) -> None:
    app = Bast(modules=["tests.apps.notifmail"], features=[*PAIRS, "mail", "notifications"], settings=settings)
    assert "notifications" in app.features


def test_a_mail_notification_outside_the_apps_modules_is_not_the_apps_concern(
    settings: Settings, fresh_process: None
) -> None:
    class Elsewhere(Notification):
        channels = ("mail",)

        def to_mail(self, user: object) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject="s", text="t")

    app = Bast(features=[*PAIRS, "notifications"], settings=settings)
    assert "notifications" in app.features
    other = Bast(modules=["tests.apps.pricing"], features=[*PAIRS, "notifications"], settings=settings)
    assert "notifications" in other.features
    assert Elsewhere.channels == ("mail",)


def test_an_in_app_only_notification_needs_no_mail(settings: Settings, fresh_process: None) -> None:
    class Welcome(Notification):
        def to_in_app(self, user: object) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="t")

    app = Bast(features=[*PAIRS, "notifications"], settings=settings)
    assert "notifications" in app.features
    del Welcome


def test_the_table_exists_only_with_the_feature(settings: Settings, fresh_process: None) -> None:
    import bast.notifications  # noqa: F401  # pyright: ignore[reportUnusedImport]
    from bast.models import registry

    with_feature = Bast(features=[*PAIRS, "notifications"], settings=settings)
    assert "in_app_notifications" in registry.metadata.tables
    assert "notifications" in with_feature.features
    Bast(features=list(PAIRS), settings=settings)
    assert "in_app_notifications" not in registry.metadata.tables


def test_the_model_lives_in_its_own_global_table(settings: Settings, fresh_process: None) -> None:
    from bast.models import registry
    from bast.notifications.models import InAppNotification

    Bast(features=[*PAIRS, "organizations", "notifications"], settings=settings)
    info = InAppNotification.__bast__
    assert info.table_name == "in_app_notifications"
    assert not info.tenant
    columns = registry.metadata.tables["in_app_notifications"].columns
    assert {"user_id", "organization_id", "kind", "title", "body", "data", "read_at", "created_at"} <= set(columns.keys())
    assert columns["user_id"].index
    assert columns["organization_id"].nullable and columns["read_at"].nullable and columns["body"].nullable


def test_the_model_works_without_organizations(settings: Settings, fresh_process: None) -> None:
    from bast.models import registry

    Bast(features=[*PAIRS, "notifications"], settings=settings)
    columns = registry.metadata.tables["in_app_notifications"].columns
    assert columns["organization_id"].nullable
    assert not columns["organization_id"].foreign_keys


def test_off_costs_nothing(tmp_path: Path) -> None:
    script = """
import json, sys
from bast import Bast, Settings
from pydantic import SecretStr
app = Bast(features=["database", "auth"], settings=Settings(
    database_url="sqlite+aiosqlite://", app_key=SecretStr("test-secret-key-at-least-32-bytes-long")))
print(json.dumps({"loaded": [m for m in sys.modules if m == "bast.notifications" or m.startswith("bast.notifications.")]}))
"""
    out = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        env={"PYTHONPATH": str(REPO / "src") + ":" + str(REPO), "PATH": "/usr/bin:/bin", "APP_ENV": "test"},
    )
    assert json.loads(out.stdout)["loaded"] == []


def test_the_content_and_notification_names_are_exported_from_bast() -> None:
    import bast

    assert bast.Notification is Notification
    assert bast.MailContent is MailContent and bast.InAppContent is InAppContent
