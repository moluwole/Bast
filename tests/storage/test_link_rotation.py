"""Local storage links under APP_KEY rotation: signed with the current key, verified against staged and previous too."""

from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from pydantic import SecretStr

from bast.settings import Settings, configure_settings
from bast.storage.disks import build_disks
from bast.storage.links import storage_key, storage_keys
from bast.storage.local import LocalDisk

KEY_A = b"a" * 32
KEY_B = b"b" * 32
BASE = "http://testserver"
NOW = 1_800_000_000.0


def disk(tmp_path: Path, signing: bytes | None, verify: tuple[bytes, ...] = ()) -> LocalDisk:
    return LocalDisk("local", tmp_path, url=BASE, signing_key=signing, verify_keys=verify, clock=lambda: NOW)


def link_parts(url: str) -> tuple[str, int, str]:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    return parts.path.removeprefix("/storage/local/"), int(query["expires"]), query["signature"]


def check(target: LocalDisk, url: str, extra: dict[str, str] | None = None) -> str | None:
    path, expires, signature = link_parts(url)
    return target.link_is_valid("GET", path, expires=expires, signature=signature, extra=extra or {})


async def test_link_valid_with_previous_key_as_verify_key(tmp_path: Path) -> None:
    url = await disk(tmp_path, KEY_A).download_link("a.txt", expires_in=timedelta(minutes=5))
    assert check(disk(tmp_path, KEY_B, (KEY_A,)), url) == "a.txt"


async def test_link_refused_after_key_dropped(tmp_path: Path) -> None:
    url = await disk(tmp_path, KEY_A).download_link("a.txt", expires_in=timedelta(minutes=5))
    assert check(disk(tmp_path, KEY_B), url) is None


async def test_new_links_sign_with_current_key_only(tmp_path: Path) -> None:
    url = await disk(tmp_path, KEY_B, (KEY_A,)).download_link("a.txt", expires_in=timedelta(minutes=5))
    assert check(disk(tmp_path, KEY_B), url) == "a.txt"
    assert check(disk(tmp_path, KEY_A), url) is None


async def test_disk_without_signing_key_refuses_even_with_verify_keys(tmp_path: Path) -> None:
    url = await disk(tmp_path, KEY_A).download_link("a.txt", expires_in=timedelta(minutes=5))
    assert check(disk(tmp_path, None, (KEY_A,)), url) is None


def test_repr_shows_no_key(tmp_path: Path) -> None:
    text = repr(disk(tmp_path, KEY_B, (KEY_A,)))
    assert "aaaa" not in text
    assert "bbbb" not in text


def test_short_verify_key_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least"):
        disk(tmp_path, KEY_B, (b"short",))


def test_storage_keys_lists_current_next_previous(tmp_path: Path) -> None:
    configure_settings(
        Settings(
            app_key=SecretStr("c" * 32),
            app_key_next=SecretStr("n" * 32),
            app_key_previous=SecretStr("p" * 32),
            storage_root=str(tmp_path),
        )
    )
    keys = storage_keys()
    assert len(keys) == 3
    assert keys[0] == storage_key()
    assert len(set(keys)) == 3


async def test_build_disks_passes_verify_keys_to_every_local_disk(tmp_path: Path) -> None:
    settings = Settings(storage_root=str(tmp_path / "default"), app_url=BASE)
    config = {
        "local": {"driver": "local", "root": str(tmp_path / "one"), "url": BASE},
        "extra": {"driver": "local", "root": str(tmp_path / "two"), "url": BASE},
    }
    built = build_disks(settings, config, key=KEY_B, verify_keys=(KEY_A,))
    locals_ = built.local_disks()
    assert set(locals_) == {"local", "extra"}
    for name, local in locals_.items():
        old = LocalDisk(name, tmp_path / name, url=BASE, signing_key=KEY_A, clock=local._clock)  # pyright: ignore[reportPrivateUsage]
        url = await old.download_link("a.txt", expires_in=timedelta(minutes=5))
        path, expires, signature = link_parts(url.replace(f"/storage/{name}/", "/storage/local/"))
        assert local.link_is_valid("GET", path, expires=expires, signature=signature, extra={}) == "a.txt"


async def test_build_disks_default_local_disk_verifies_previous(tmp_path: Path) -> None:
    built = build_disks(Settings(storage_root=str(tmp_path), app_url=BASE), None, key=KEY_B, verify_keys=(KEY_A,))
    local = built.local_disks()["local"]
    old = LocalDisk("local", tmp_path, url=BASE, signing_key=KEY_A)
    url = await old.download_link("a.txt", expires_in=timedelta(minutes=5))
    path, expires, signature = link_parts(url)
    assert local.link_is_valid("GET", path, expires=expires, signature=signature, extra={}) == "a.txt"
