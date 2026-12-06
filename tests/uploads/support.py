"""Shared set-up for the upload pipeline and job tests: a local disk, an audit sink, references."""

import dataclasses
import time
from pathlib import Path

from pydantic import SecretStr

from bast import hooks
from bast.hooks import AuditRecord
from bast.settings import Settings, configure_settings
from bast.storage.disks import Disks, build_disks
from bast.storage.links import storage_key
from bast.uploads.references import UploadClaim, make_reference

APP_KEY = "a" * 32


class Sink:
    """An audit sink that keeps every entry."""

    def __init__(self) -> None:
        self.entries: list[AuditRecord] = []

    async def record(self, entry: AuditRecord) -> None:
        self.entries.append(entry)


def install(tmp_path: Path, *, features: frozenset[str] = frozenset({"organizations", "storage"})) -> tuple[Disks, Sink]:
    """Settings with an APP_KEY, a local disk under `tmp_path`, an audit sink, and `features`."""
    settings = Settings(storage_root=str(tmp_path / "store"), app_url="http://testserver", app_key=SecretStr(APP_KEY))
    configure_settings(settings)
    disks = build_disks(settings, None, key=storage_key())
    sink = Sink()
    hooks.install(dataclasses.replace(hooks.get_hooks(), features=features, storage=disks, audit=sink))
    return disks, sink


def reference(
    path: str = "org-1/uploads/a.csv",
    *,
    organization_id: int | None = 1,
    actor_type: str = "user",
    actor_id: str | None = "7",
    content_type: str = "text/csv",
    max_bytes: int = 1000,
    disk: str = "local",
) -> str:
    """A signed reference for the file at `path` (the full disk path) on `disk`."""
    return make_reference(
        UploadClaim(
            disk=disk,
            path=path,
            organization_id=organization_id,
            actor_type=actor_type,
            actor_id=actor_id,
            content_type=content_type,
            max_bytes=max_bytes,
            expires=int(time.time()) + 3600,
        )
    )
