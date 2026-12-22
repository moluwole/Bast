"""The built-in password validators (`bast.auth.password_policy`): Django's four rules and a maximum length, each a
callable `(password, user) -> FieldError | None` (Bast's code and a message)."""

import base64
import gzip
import hashlib
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bast.auth.password_policy import (
    COMMON_PASSWORDS_PATH,
    CommonPassword,
    MaximumLength,
    MinimumLength,
    NumericPassword,
    UserAttributeSimilarity,
)
from bast.errors import FieldError

def _e(code: str, message: str) -> FieldError:
    return {"code": code, "message": message}


ADA = SimpleNamespace(email="ada.lovelace@example.com", name="Ada Lovelace")


def test_minimum_length_refuses_shorter_and_accepts_the_minimum() -> None:
    rule = MinimumLength(12)
    assert rule("x" * 11, None) == _e("password_too_short", "Must be at least 12 characters")
    assert rule("x" * 12, None) is None


def test_minimum_length_defaults_to_twelve_and_says_character_for_one() -> None:
    assert MinimumLength()("x" * 11, None) == _e("password_too_short", "Must be at least 12 characters")
    assert MinimumLength(1)("", None) == _e("password_too_short", "Must be at least 1 character")


def test_maximum_length_refuses_longer_and_accepts_the_maximum() -> None:
    rule = MaximumLength(128)
    assert rule("x" * 129, None) == _e("password_too_long", "Must be at most 128 characters")
    assert rule("x" * 128, None) is None


@pytest.mark.parametrize("build", [lambda: MinimumLength(0), lambda: MaximumLength(0), lambda: MaximumLength(1025)])
def test_length_bounds_out_of_range_raise(build: object) -> None:
    with pytest.raises(ValueError):
        build()  # type: ignore[operator]


def test_similarity_refuses_a_password_close_to_a_part_of_the_email() -> None:
    assert UserAttributeSimilarity()("lovelace1", ADA) == _e("password_too_similar", "Too similar to the email")


def test_similarity_refuses_a_password_close_to_the_name() -> None:
    assert UserAttributeSimilarity()("ada lovelace", SimpleNamespace(email="z@example.com", name="Ada Lovelace")) == (
        _e("password_too_similar", "Too similar to the name")
    )


def test_similarity_accepts_an_unrelated_password() -> None:
    assert UserAttributeSimilarity()("correct horse battery staple", ADA) is None


def test_similarity_skips_without_a_user_or_attribute() -> None:
    rule = UserAttributeSimilarity(("email", "nickname"))
    assert rule("lovelace1", None) is None
    assert rule("lovelace1", SimpleNamespace(email=None, nickname=42)) is None


def test_similarity_threshold_is_configurable_and_bounded() -> None:
    assert UserAttributeSimilarity(max_similarity=1.0)("lovelace1", ADA) is None
    with pytest.raises(ValueError):
        UserAttributeSimilarity(max_similarity=0.09)


def test_similarity_skips_the_matcher_for_a_long_password() -> None:
    long = "q" * 1024
    started = time.perf_counter()
    assert UserAttributeSimilarity()(long, ADA) is None
    assert time.perf_counter() - started < 0.05


def test_common_password_refuses_listed_after_lowering_and_stripping() -> None:
    rule = CommonPassword()
    assert rule(" QWERTY ", None) == _e("password_too_common", "Too common")
    assert rule("correct horse battery staple", None) is None


def test_common_password_reads_a_plain_or_gzipped_file(tmp_path: Path) -> None:
    plain = tmp_path / "list.txt"
    plain.write_text("hunter2\nletmein\n", encoding="utf-8")
    zipped = tmp_path / "list.txt.gz"
    with gzip.open(zipped, "wt", encoding="utf-8") as handle:
        handle.write("swordfish\n")
    assert CommonPassword(plain)("LetMeIn", None) == _e("password_too_common", "Too common")
    assert CommonPassword(plain)("qwerty", None) is None
    assert CommonPassword(zipped)("swordfish", None) == _e("password_too_common", "Too common")


def test_numeric_password_refuses_all_digits_only() -> None:
    assert NumericPassword()("123456789012", None) == _e("password_entirely_numeric", "Must not be entirely numeric")
    assert NumericPassword()("12345678901a", None) is None


def test_the_vendored_list_is_djangos_with_its_licence() -> None:
    data = COMMON_PASSWORDS_PATH.read_bytes()
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    assert digest == "PBuu1iWW3jaGCCTrP0NtWTLTfKiwblnfePWkTsF1r-Q"
    assert len(gzip.decompress(data).decode("utf-8").splitlines()) == 19640
    notice = (COMMON_PASSWORDS_PATH.parent / "COMMON-PASSWORDS-LICENSE").read_text(encoding="utf-8")
    assert "Django Software Foundation" in notice and "Royce Williams" in notice
