"""Named disks: built at startup from the settings or `config/storage.py`, every problem a
ConfigurationError naming what to add, secrets never shown; and the `storage` feature that installs them."""

import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from bast import hooks
from bast.app import Bast
from bast.config import load_storage_config
from bast.errors import ConfigurationError
from bast.settings import Settings
from bast.storage import disk
from bast.storage.disks import Disks, DiskView, build_disks
from bast.storage.links import storage_key
from bast.storage.local import LocalDisk
from bast.storage.routes import PATH

KEY = b"k" * 32
SECRET = "very-secret-value-9f8e7d"
ACCESS_KEY = "AKIAEXAMPLEKEY123"
SPACES = {"spaces_key": ACCESS_KEY, "spaces_secret": SECRET, "spaces_region": "nyc3", "spaces_bucket": "assets"}


def build(config: dict[str, dict[str, Any]] | None = None, *, key: bytes | None = KEY, **settings: Any) -> Disks:
    return build_disks(Settings(**settings), config, key=key)


def inner(scoped: DiskView) -> Any:
    return scoped._disk  # pyright: ignore[reportPrivateUsage]


def needs_s3() -> None:
    pytest.importorskip("aiobotocore")


# --- the default disks, from the settings ----------------------------------------------------------


async def test_default_local_disk(tmp_path: Path) -> None:
    disks = build(storage_root=str(tmp_path / "store"))
    local = disks.get()
    assert local.name == "local" and local.organization_id is None
    assert isinstance(inner(local), LocalDisk)
    await local.put("a/b.txt", b"hi")
    assert (tmp_path / "store" / "files" / "a" / "b.txt").read_bytes() == b"hi"
    assert disks.default == "local"
    assert disks.names == ("local",)


async def test_default_local_disk_root_is_relative_to_the_working_directory_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    disks = build()
    monkeypatch.chdir(tmp_path.parent)
    await disks.get().put("x.txt", b"x")
    assert (tmp_path / "storage" / "files" / "x.txt").read_bytes() == b"x"


async def test_local_links_use_app_url(tmp_path: Path) -> None:
    disks = build(storage_root=str(tmp_path), app_url="https://shop.example.com/")
    link = await disks.get().download_link("a.txt")
    assert link.startswith("https://shop.example.com/storage/local/a.txt?")


def test_spaces_from_settings(tmp_path: Path) -> None:
    needs_s3()
    from bast.storage.s3 import S3Disk

    disks = build(storage_disk="spaces", storage_root=str(tmp_path), **SPACES)
    spaces = disks.get()
    assert spaces.name == "spaces" and disks.default == "spaces"
    assert isinstance(inner(spaces), S3Disk)
    settings = inner(spaces)._settings
    assert settings["endpoint"] == "https://nyc3.digitaloceanspaces.com"
    assert settings["region"] == "nyc3" and settings["key"] == ACCESS_KEY and settings["secret"] == SECRET
    assert inner(spaces)._bucket == "assets"
    assert set(disks.names) == {"local", "spaces"}  # local is still there for development files


def test_spaces_endpoint_setting_wins(tmp_path: Path) -> None:
    needs_s3()
    disks = build(storage_disk="spaces", storage_root=str(tmp_path), spaces_endpoint="https://ams3.digitaloceanspaces.com", **SPACES)
    assert inner(disks.get())._settings["endpoint"] == "https://ams3.digitaloceanspaces.com"


def test_the_spaces_disk_signs_a_private_acl(tmp_path: Path) -> None:
    needs_s3()
    disks = build(storage_disk="spaces", storage_root=str(tmp_path), **SPACES)
    assert inner(disks.get())._acl == "private"


def test_s3_disks_take_acl_and_presigned_post_options(tmp_path: Path) -> None:
    needs_s3()
    disks = build(
        {"media": {"driver": "s3", "bucket": "m", "acl": "private", "presigned_post": False}},
        storage_disk="media",
    )
    media = inner(disks.get())
    assert media._acl == "private" and media._presigned_post is False
    plain = inner(build({"m": {"driver": "s3", "bucket": "m"}}, storage_disk="m").get())
    assert plain._acl is None and plain._presigned_post is True
    with pytest.raises(ConfigurationError, match="presigned_post"):
        build({"m": {"driver": "s3", "bucket": "m", "presigned_post": "no"}}, storage_disk="m")


def test_no_spaces_disk_unless_storage_disk_is_spaces(tmp_path: Path) -> None:
    disks = build(storage_root=str(tmp_path), **SPACES)
    assert disks.names == ("local",)


@pytest.mark.parametrize(
    ("missing", "setting"),
    [("spaces_key", "SPACES_KEY"), ("spaces_secret", "SPACES_SECRET"), ("spaces_bucket", "SPACES_BUCKET"), ("spaces_region", "SPACES_REGION")],
)
def test_startup_names_missing_spaces_key(tmp_path: Path, missing: str, setting: str) -> None:
    given = {name: value for name, value in SPACES.items() if name != missing}
    with pytest.raises(ConfigurationError, match=setting):
        build(storage_disk="spaces", storage_root=str(tmp_path), **given)


@pytest.fixture
def no_aiobotocore(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("aiobotocore", "aiobotocore.session", "aiobotocore.config"):
        monkeypatch.setitem(sys.modules, name, None)


def test_startup_names_missing_extra(tmp_path: Path, no_aiobotocore: None) -> None:
    with pytest.raises(ConfigurationError) as info:
        build(storage_disk="spaces", storage_root=str(tmp_path), **SPACES)
    assert "pip install 'bast[s3]'" in str(info.value) and "'spaces'" in str(info.value)


def test_startup_names_missing_extra_for_a_config_disk(tmp_path: Path, no_aiobotocore: None) -> None:
    with pytest.raises(ConfigurationError) as info:
        build({"local": {"driver": "local", "root": str(tmp_path)}, "media": {"driver": "s3", "bucket": "b"}})
    assert "pip install 'bast[s3]'" in str(info.value) and "'media'" in str(info.value)


def test_local_disks_need_no_extra(tmp_path: Path, no_aiobotocore: None) -> None:
    assert build(storage_root=str(tmp_path)).names == ("local",)


def test_unknown_storage_disk_setting_named(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="STORAGE_DISK") as info:
        build(storage_disk="nas", storage_root=str(tmp_path))
    assert "local" in str(info.value) and "spaces" in str(info.value)


# --- disks from config/storage.py ------------------------------------------------------------------


async def test_config_disks(tmp_path: Path) -> None:
    needs_s3()
    from bast.storage.s3 import S3Disk

    config = {
        "uploads": {"driver": "local", "root": str(tmp_path / "uploads")},
        "exports": {"driver": "local", "root": str(tmp_path / "exports"), "url": "https://files.example.com"},
        "media": {
            "driver": "s3", "bucket": "media", "region": "auto", "key": ACCESS_KEY, "secret": SecretStr(SECRET),
            "endpoint": "http://127.0.0.1:9000", "path_style": True, "timeout": 5,
        },
    }
    disks = build(config, storage_disk="uploads")
    assert disks.default == "uploads" and disks.names == ("uploads", "exports", "media")
    await disks.get().put("a.txt", b"a")
    assert (tmp_path / "uploads" / "files" / "a.txt").read_bytes() == b"a"
    assert (await disks.get("exports").download_link("a.txt")).startswith("https://files.example.com/storage/exports/a.txt?")
    media = inner(disks.get("media"))
    assert isinstance(media, S3Disk)
    assert media._settings["secret"] == SECRET and media._settings["path_style"] is True and media._settings["timeout"] == 5


def test_config_replaces_the_settings_disks(tmp_path: Path) -> None:
    disks = build({"files": {"driver": "local", "root": str(tmp_path)}}, storage_disk="files", **SPACES)
    assert disks.names == ("files",)


def test_unknown_default_named(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="STORAGE_DISK=local") as info:
        build({"files": {"driver": "local", "root": str(tmp_path)}})
    assert "files" in str(info.value) and "config/storage.py" in str(info.value)


def test_unknown_driver_named(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError) as info:
        build({"local": {"driver": "ftp", "root": str(tmp_path)}})
    message = str(info.value)
    assert "'local'" in message and "'ftp'" in message and "local" in message and "s3" in message


@pytest.mark.parametrize("entry", [{}, {"driver": 3}, {"root": "x"}])
def test_missing_driver_named(entry: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError, match="'driver'"):
        build({"local": entry})


@pytest.mark.parametrize("root", ["", "   ", "\t\n"])
def test_empty_storage_root_named(root: str) -> None:
    with pytest.raises(ConfigurationError, match="STORAGE_ROOT"):
        build(storage_root=root)


@pytest.mark.parametrize("root", ["", "   ", "\t\n"])
def test_empty_disk_root_named(root: str) -> None:
    with pytest.raises(ConfigurationError, match="'root'") as info:
        build({"local": {"driver": "local", "root": root}})
    assert "'local'" in str(info.value)


class _EmptyPathLike:
    """A path-like that is not a `pathlib.Path`, naming no directory."""

    def __fspath__(self) -> str:
        return ""


class _BytesPathLike:
    def __fspath__(self) -> bytes:  # not a valid path-like for pathlib
        return b"storage"


def test_a_bytes_path_root_is_not_a_path() -> None:
    with pytest.raises(ConfigurationError, match="must be a path") as info:
        build({"local": {"driver": "local", "root": _BytesPathLike()}})
    assert "'local'" in str(info.value)


@pytest.mark.parametrize("root", [Path(""), Path("."), _EmptyPathLike()])
def test_empty_path_root_named(root: object) -> None:
    with pytest.raises(ConfigurationError, match="'root'") as info:
        build({"local": {"driver": "local", "root": root}})
    assert "'local'" in str(info.value)
    assert "working directory" in str(info.value)  # says how to mean it


def test_a_string_dot_root_is_an_explicit_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    disks = build({"local": {"driver": "local", "root": "."}})
    assert inner(disks.get("local"))._root == tmp_path.resolve()  # pyright: ignore[reportPrivateUsage]


def test_a_named_directory_root_is_accepted(tmp_path: Path) -> None:
    build({"local": {"driver": "local", "root": tmp_path}})


def test_empty_path_storage_root_is_refused_by_the_settings() -> None:
    # STORAGE_ROOT is a str setting: a Path (even Path("")) never reaches build_disks.
    with pytest.raises(ValidationError, match="storage_root"):
        build(storage_root=Path(""))


def test_local_disk_needs_a_root() -> None:
    with pytest.raises(ConfigurationError, match="'root'") as info:
        build({"local": {"driver": "local"}})
    assert "'local'" in str(info.value)


def test_s3_disk_needs_a_bucket(tmp_path: Path) -> None:
    needs_s3()
    with pytest.raises(ConfigurationError, match="'bucket'") as info:
        build({"local": {"driver": "local", "root": str(tmp_path)}, "media": {"driver": "s3", "key": ACCESS_KEY, "secret": SECRET}})
    assert "'media'" in str(info.value)


@pytest.mark.parametrize(
    ("driver", "options"),
    [("local", {"root": "x", "bukket": "b"}), ("s3", {"bucket": "b", "regoin": "x"})],
)
def test_unknown_option_named(driver: str, options: dict[str, Any]) -> None:
    if driver == "s3":
        needs_s3()
    with pytest.raises(ConfigurationError, match="unknown option") as info:
        build({"local": {"driver": driver, **options}})
    assert ("'bukket'" if driver == "local" else "'regoin'") in str(info.value)


@pytest.mark.parametrize(
    ("option", "value"),
    [("bucket", 3), ("region", 3), ("key", 3), ("path_style", "yes"), ("timeout", "30"), ("timeout", True)],
)
def test_badly_typed_s3_option_named(option: str, value: Any) -> None:
    needs_s3()
    options = {"bucket": "b", option: value}
    if option == "key":
        options["secret"] = SECRET
    with pytest.raises(ConfigurationError, match=f"'{option}'"):
        build({"local": {"driver": "s3", **options}})


@pytest.mark.parametrize("option", ["root", "url"])
def test_badly_typed_local_option_named(option: str) -> None:
    options: dict[str, Any] = {"root": "x", option: 3}
    with pytest.raises(ConfigurationError, match=f"'{option}'"):
        build({"local": {"driver": "local", **options}})


@pytest.mark.parametrize(
    "name",
    ["", "a/b", "/a", "a\\b", ".", "..", ".hidden", "a b", "a%2fb", "a?b", "a#b", "a:b", "ünï", "a\x00", "-a", "x" * 65],
)
def test_disk_names_are_url_safe_tokens(tmp_path: Path, name: str) -> None:
    with pytest.raises(ConfigurationError, match="disk name"):
        build({name: {"driver": "local", "root": str(tmp_path)}}, storage_disk=name)


@pytest.mark.parametrize("name", ["local", "uploads_2", "Media-EU", "a", "x" * 64])
def test_good_disk_names(tmp_path: Path, name: str) -> None:
    assert build({name: {"driver": "local", "root": str(tmp_path)}}, storage_disk=name).default == name


def test_a_non_string_disk_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="disk name"):
        build({1: {"driver": "local", "root": str(tmp_path)}})  # type: ignore[dict-item]


def test_local_disks_need_app_key(tmp_path: Path) -> None:
    """`key` is None for a missing APP_KEY and for one under 32 bytes (`derived_key`)."""
    with pytest.raises(ConfigurationError) as info:
        build(storage_root=str(tmp_path), key=None)
    assert "APP_KEY" in str(info.value) and "32 bytes" in str(info.value)


def test_spaces_without_app_key_says_the_local_disk_is_built_too(tmp_path: Path) -> None:
    needs_s3()
    with pytest.raises(ConfigurationError) as info:
        build(storage_disk="spaces", storage_root=str(tmp_path), key=None, **SPACES)
    message = str(info.value)
    assert "APP_KEY" in message and "32 bytes" in message
    assert "STORAGE_DISK=spaces" in message and "local disk is built as well" in message


def test_s3_only_disks_need_no_app_key() -> None:
    needs_s3()
    disks = build({"media": {"driver": "s3", "bucket": "b"}}, storage_disk="media", key=None)
    assert disks.names == ("media",)


def test_unknown_disk_requested_by_name(tmp_path: Path) -> None:
    disks = build(storage_root=str(tmp_path))
    with pytest.raises(ConfigurationError, match="'nope'") as info:
        disks.get("nope")
    assert "local" in str(info.value)


async def test_close_closes_every_disk_and_survives_a_failure(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    disks = build({"a": {"driver": "local", "root": str(tmp_path / "a")}, "b": {"driver": "local", "root": str(tmp_path / "b")}}, storage_disk="a")
    closed: list[str] = []

    async def fail() -> None:
        closed.append("a")
        raise RuntimeError("boom")

    async def ok() -> None:
        closed.append("b")

    inner(disks.get("a")).close = fail
    inner(disks.get("b")).close = ok
    with caplog.at_level(logging.ERROR, logger="bast.storage"):
        await disks.close()
    assert closed == ["a", "b"]
    assert "'a'" in caplog.text


# --- secrets ---------------------------------------------------------------------------------------


def _errors(tmp_path: Path) -> Iterator[str]:
    """The message of every startup error that has a secret in reach."""
    broken: list[tuple[dict[str, dict[str, Any]] | None, dict[str, Any]]] = [
        ({"local": {"driver": "s3", "key": ACCESS_KEY, "secret": SECRET}}, {}),  # missing bucket
        ({"local": {"driver": "s3", "bucket": "b", "secret": SECRET}}, {}),  # secret without key
        ({"local": {"driver": "s3", "bucket": "b", "key": ACCESS_KEY, "secret": SECRET, "endpoint": "http://evil.example.com"}}, {}),
        ({"local": {"driver": "s3", "bucket": "b", "key": ACCESS_KEY, "secret": SECRET, "timeout": -1}}, {}),
        ({"local": {"driver": "s3", "bucket": "b", "kee": SECRET}}, {}),  # unknown option holding a secret
        ({"local": {"driver": "s3", "bucket": SECRET.encode()}}, {}),  # badly typed option holding a secret
        ({SECRET + "/x": {"driver": "local", "root": str(tmp_path)}}, {}),  # ... or as a disk name
        (None, {"storage_disk": "spaces", "spaces_secret": SECRET, "spaces_region": "nyc3", "spaces_bucket": "b"}),
        (None, {"storage_disk": "spaces", "spaces_key": ACCESS_KEY, "spaces_secret": SECRET, "spaces_bucket": "b"}),
        (None, {"storage_disk": "spaces", "spaces_endpoint": "http://evil.example.com", **SPACES}),
    ]
    for config, settings in broken:
        with pytest.raises(ConfigurationError) as info:
            build(config, storage_root=str(tmp_path), **settings)
        yield str(info.value)


def test_secrets_never_leak(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    needs_s3()
    with caplog.at_level(logging.DEBUG):
        messages = list(_errors(tmp_path))
        disks = build(
            {"local": {"driver": "local", "root": str(tmp_path)}, "media": {"driver": "s3", "bucket": "b", "key": ACCESS_KEY, "secret": SECRET}},
        )
        shown = [repr(disks), str(disks), repr(disks.get("media")), repr(disks.get("media").for_organization(3)), repr(disks.get())]
        settings = Settings(storage_disk="spaces", **SPACES)
        shown += [repr(settings), str(settings), repr(build(storage_disk="spaces", storage_root=str(tmp_path), **SPACES))]
    assert len(messages) == 10
    for text in [*messages, *shown[:5], shown[-1], caplog.text]:  # SPACES_KEY itself is a plain setting
        assert ACCESS_KEY not in text
    for text in [*messages, *shown, caplog.text]:
        assert SECRET not in text
        assert repr(SECRET.encode()) not in text
        assert KEY.decode() not in text


# --- load_storage_config ---------------------------------------------------------------------------


def _write_storage_config(root: Path, source: str, package: str = "config") -> None:
    (root / package).mkdir(exist_ok=True)
    (root / package / "__init__.py").write_text("")
    (root / package / "storage.py").write_text(source)


def _modules(package: str) -> dict[str, Any]:
    return {n: m for n, m in sys.modules.items() if n == package or n.startswith(f"{package}.")}


@pytest.fixture
def fresh_config_modules() -> Iterator[None]:
    """No `config` or `storeconf` package imported before the test, and none left behind by it."""
    saved = {**_modules("config"), **_modules("storeconf")}
    for name in saved:
        del sys.modules[name]
    try:
        yield
    finally:
        for name in [*_modules("config"), *_modules("storeconf")]:
            del sys.modules[name]
        sys.modules.update(saved)


def test_load_storage_config_none_without_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_storage_config() is None
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    assert load_storage_config() is None


def test_load_storage_config_reads_disks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    _write_storage_config(tmp_path, 'disks = {"files": {"driver": "local", "root": "files"}}\n')
    monkeypatch.chdir(tmp_path)
    assert load_storage_config() == {"files": {"driver": "local", "root": "files"}}
    assert str(tmp_path) not in sys.path


def test_load_storage_config_reads_another_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None) -> None:
    _write_storage_config(tmp_path, 'disks = {"other": {"driver": "local", "root": "o"}}\n', package="storeconf")
    monkeypatch.chdir(tmp_path)
    assert load_storage_config("storeconf") == {"other": {"driver": "local", "root": "o"}}


@pytest.mark.parametrize("source", ["x = 1\n", "disks = ['a']\n", "disks = {'a': 1}\n"])
def test_load_storage_config_rejects_bad_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_config_modules: None, source: str
) -> None:
    _write_storage_config(tmp_path, source)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError, match=r"config/storage\.py"):
        load_storage_config()


# --- the storage feature ---------------------------------------------------------------------------


@pytest.fixture
def store_settings(settings: Settings, tmp_path: Path) -> Settings:
    return settings.model_copy(update={"storage_root": str(tmp_path / "store"), "app_url": "http://testserver"})


async def test_storage_feature_installs_disks_routes_and_shutdown(store_settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["storage"], settings=store_settings)
    disks = hooks.get_hooks().storage
    assert disks is not None and disks.default == "local"
    assert disks.close in hooks.get_hooks().shutdown
    assert any(getattr(route, "path", None) == PATH for route in app.routes)

    await disk().put("reports/q1.csv", b"a,b\n", content_type="text/csv")
    link = await disk().download_link("reports/q1.csv")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(link)
    assert response.status_code == 200 and response.content == b"a,b\n"


async def test_storage_feature_signs_local_links_with_the_storage_key(store_settings: Settings, fresh_process: None) -> None:
    Bast(features=["storage"], settings=store_settings)
    local = inner(disk())
    assert isinstance(local, LocalDisk)
    assert local._key == storage_key() and local._key is not None


@pytest.mark.parametrize("app_key", [None, "too-short-for-a-key"])
def test_storage_feature_refuses_a_missing_or_short_app_key(store_settings: Settings, fresh_process: None, app_key: str | None) -> None:
    broken = store_settings.model_copy(update={"app_key": None if app_key is None else SecretStr(app_key)})
    with pytest.raises(ConfigurationError) as info:
        Bast(features=["storage"], settings=broken)
    assert "APP_KEY" in str(info.value) and "32 bytes" in str(info.value)


def test_storage_feature_raises_the_startup_error(store_settings: Settings, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="STORAGE_DISK"):
        Bast(features=["storage"], settings=store_settings.model_copy(update={"storage_disk": "nas"}))


def test_no_storage_feature_no_disks(settings: Settings, fresh_process: None) -> None:
    Bast(features=[], settings=settings)
    assert hooks.get_hooks().storage is None
    with pytest.raises(ConfigurationError, match="'storage'"):
        disk()


def test_bast_reads_config_storage_py_from_the_config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store_settings: Settings, fresh_config_modules: None, fresh_process: None
) -> None:
    _write_storage_config(tmp_path, f'disks = {{"files": {{"driver": "local", "root": {str(tmp_path / "f")!r}}}}}\n')
    monkeypatch.chdir(tmp_path)
    Bast(features=["storage"], config_package="config", settings=store_settings.model_copy(update={"storage_disk": "files"}))
    assert disk().name == "files"


def test_bast_reads_config_storage_py_from_another_config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store_settings: Settings, fresh_config_modules: None, fresh_process: None
) -> None:
    _write_storage_config(tmp_path, f'disks = {{"other": {{"driver": "local", "root": {str(tmp_path / "o")!r}}}}}\n', package="storeconf")
    monkeypatch.syspath_prepend(str(tmp_path))
    Bast(features=["storage"], config_package="storeconf", settings=store_settings.model_copy(update={"storage_disk": "other"}))
    assert disk().name == "other"


def test_features_given_in_code_without_a_config_package_read_no_storage_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store_settings: Settings, fresh_config_modules: None, fresh_process: None
) -> None:
    _write_storage_config(tmp_path, 'raise RuntimeError("planted config/storage.py was imported")\n')
    monkeypatch.chdir(tmp_path)
    Bast(features=["storage"], settings=store_settings)
    assert disk().name == "local"
    assert "config.storage" not in sys.modules


@pytest.mark.parametrize("ceiling", [0, -1])
def test_upload_max_bytes_must_be_positive_at_startup(tmp_path: Path, ceiling: int) -> None:
    with pytest.raises(ConfigurationError, match="UPLOAD_MAX_BYTES"):
        build(storage_root=str(tmp_path), upload_max_bytes=ceiling)


def test_the_documented_config_reads_the_apps_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store_settings: Settings, fresh_config_modules: None, fresh_process: None
) -> None:
    """config/storage.py sees the settings the app was built with (.env included) via get_settings()."""
    needs_s3()
    source = (
        "from bast.settings import get_settings\n\n"
        "settings = get_settings()\n\n"
        "disks = {\n"
        '    "media": {"driver": "s3", "bucket": "my-app-media", "region": "nyc3",\n'
        '              "endpoint": "https://nyc3.digitaloceanspaces.com", "acl": "private",\n'
        '              "key": settings.spaces_key, "secret": settings.spaces_secret},\n'
        "}\n"
    )
    _write_storage_config(tmp_path, source)
    monkeypatch.chdir(tmp_path)
    given = store_settings.model_copy(update={"storage_disk": "media", "spaces_key": ACCESS_KEY, "spaces_secret": SecretStr(SECRET)})
    Bast(features=["storage"], config_package="config", settings=given)
    media = inner(disk())
    assert media._settings["key"] == ACCESS_KEY and media._settings["secret"] == SECRET


# --- APP_URL, SPACES_PATH_STYLE, unknown names ------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["127.0.0.1:8000", "ftp://example.com", "https://", "http:///path", "https://example.com/?a=1",
     "https://example.com/#top", "example.com", "", "javascript:alert(1)", "https://user:pw@example.com",
     "https://user@example.com", "http://:pw@example.com"],
)  # fmt: skip
def test_app_url_must_be_an_absolute_http_url(tmp_path: Path, url: str) -> None:
    with pytest.raises(ConfigurationError, match="APP_URL"):
        build(storage_root=str(tmp_path), app_url=url)


@pytest.mark.parametrize("url", ["http://localhost:8000", "https://shop.example.com", "https://example.com/app/"])
def test_good_app_urls_are_accepted(tmp_path: Path, url: str) -> None:
    build(storage_root=str(tmp_path), app_url=url)


def test_a_local_disks_url_option_is_validated_too(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="'url' of disk 'files'"):
        build({"files": {"driver": "local", "root": str(tmp_path), "url": "https://x.example.com/?q"}}, storage_disk="files")


def test_startup_warns_when_local_links_use_the_default_app_url(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.storage"):
        build(storage_root=str(tmp_path))
    assert "APP_URL" in caplog.text and "disk 'local'" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bast.storage"):
        build(storage_root=str(tmp_path), app_url="https://shop.example.com")
        build({"files": {"driver": "local", "root": str(tmp_path), "url": "https://cdn.example.com"}}, storage_disk="files")
    assert caplog.text == ""


def test_spaces_path_style_setting(tmp_path: Path) -> None:
    needs_s3()
    plain = build(storage_disk="spaces", storage_root=str(tmp_path), **SPACES)
    assert inner(plain.get())._settings["path_style"] is False
    path_style = build(
        storage_disk="spaces", storage_root=str(tmp_path), spaces_endpoint="http://localhost:9000",
        spaces_path_style=True, **SPACES,
    )
    assert inner(path_style.get())._settings["path_style"] is True


@pytest.mark.parametrize("name", ["nope", "bad name!", "../etc", "<script>", "x" * 80])
def test_an_unknown_disk_name_is_echoed_only_when_name_shaped(tmp_path: Path, name: str) -> None:
    disks = build(storage_root=str(tmp_path))
    with pytest.raises(ConfigurationError) as info:
        disks.get(name)
    shown = name in str(info.value)
    assert shown == (name == "nope")
    assert "local" in str(info.value)


def test_s3_credentials_may_be_a_secretstr_or_none(tmp_path: Path) -> None:
    """What the documented config passes: the settings' SecretStr itself, or None when unset."""
    needs_s3()
    built = build({"m": {"driver": "s3", "bucket": "b", "key": ACCESS_KEY, "secret": SecretStr(SECRET)}}, storage_disk="m")
    assert inner(built.get())._settings["secret"] == SECRET
    with pytest.raises(ConfigurationError) as info:
        build({"m": {"driver": "s3", "bucket": "b", "key": ACCESS_KEY, "secret": None}}, storage_disk="m")
    assert "disk 'm'" in str(info.value) and "secret" in str(info.value) and SECRET not in str(info.value)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("request_upload_max_bytes", 0),
        ("request_upload_max_bytes", -1),
        ("upload_reference_lifetime", 59),
        ("upload_reference_lifetime", 604801),
    ],
)
def test_startup_refuses_bad_upload_settings(tmp_path: Path, setting: str, value: int) -> None:
    with pytest.raises(ConfigurationError, match=setting.upper()):
        build(storage_root=str(tmp_path), **{setting: value})


def test_upload_setting_defaults() -> None:
    # The ticket: multipart requests capped at 10 MB by default; references last 24 hours.
    settings = Settings()
    assert settings.request_upload_max_bytes == 10 * 1024 * 1024
    assert settings.upload_reference_lifetime == 24 * 60 * 60


def test_startup_accepts_upload_setting_bounds(tmp_path: Path) -> None:
    build(storage_root=str(tmp_path), upload_reference_lifetime=60)
    build(storage_root=str(tmp_path), upload_reference_lifetime=604800, request_upload_max_bytes=1)


# --- plain-http endpoints in debug, and the link endpoint ---------------------------------------------


S3_HTTP = {"s3": {"driver": "s3", "bucket": "assets", "endpoint": "http://s3:8333", "key": ACCESS_KEY, "secret": SECRET}}


def test_http_endpoint_to_another_host_is_refused_by_default(tmp_path: Path) -> None:
    needs_s3()
    with pytest.raises(ConfigurationError, match="'endpoint' of s3 disk .* must be an https URL"):
        build(S3_HTTP, storage_disk="s3", storage_root=str(tmp_path))
    with pytest.raises(ConfigurationError, match="SPACES_ENDPOINT"):
        build(storage_disk="spaces", storage_root=str(tmp_path), spaces_endpoint="http://s3:8333", debug=True, **SPACES)


def test_http_endpoint_allowed_in_debug_with_the_setting(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, settings: Settings
) -> None:
    needs_s3()
    settings.debug = True  # the process runs in debug too, as an app built with these settings does
    from bast.storage.s3 import S3Disk

    with caplog.at_level(logging.WARNING, logger="bast.storage"):
        disks = build(S3_HTTP, storage_disk="s3", storage_root=str(tmp_path), debug=True, storage_allow_http_endpoint=True)
    assert isinstance(inner(disks.get()), S3Disk)
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "'s3'" in warnings[0].getMessage() and "s3:8333" not in warnings[0].getMessage()
    assert SECRET not in caplog.text and ACCESS_KEY not in caplog.text


def test_spaces_http_endpoint_allowed_in_debug(tmp_path: Path, settings: Settings) -> None:
    needs_s3()
    settings.debug = True
    disks = build(
        storage_disk="spaces", storage_root=str(tmp_path), spaces_endpoint="http://s3:8333",
        spaces_public_endpoint="http://localhost:8333", spaces_path_style=True,
        debug=True, storage_allow_http_endpoint=True, **SPACES,
    )
    assert inner(disks.get())._settings["endpoint"] == "http://s3:8333"  # pyright: ignore[reportPrivateUsage]
    assert inner(disks.get())._public_endpoint == "http://localhost:8333"  # pyright: ignore[reportPrivateUsage]


def test_public_endpoint_obeys_the_same_rule(tmp_path: Path, settings: Settings) -> None:
    needs_s3()
    settings.debug = True
    config = {"s3": {**S3_HTTP["s3"], "endpoint": "https://s3.example", "public_endpoint": "http://cdn.example"}}
    with pytest.raises(ConfigurationError, match="public_endpoint"):
        build(config, storage_disk="s3", storage_root=str(tmp_path))
    built = build(config, storage_disk="s3", storage_root=str(tmp_path), debug=True, storage_allow_http_endpoint=True)
    assert inner(built.get())._public_endpoint == "http://cdn.example"  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ConfigurationError, match="SPACES_PUBLIC_ENDPOINT"):
        build(storage_disk="spaces", storage_root=str(tmp_path), spaces_public_endpoint="http://cdn.example", **SPACES)


def test_a_debug_setting_removed_after_validation_still_refuses(tmp_path: Path) -> None:
    needs_s3()
    unvalidated = Settings(debug=True, storage_allow_http_endpoint=True, storage_disk="s3", storage_root=str(tmp_path)).model_copy(
        update={"debug": False}
    )
    with pytest.raises(ConfigurationError, match="https URL"):
        build_disks(unvalidated, S3_HTTP, key=KEY)
