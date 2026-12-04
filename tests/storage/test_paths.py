import pytest

from bast.storage.paths import MAX_PATH_BYTES, clean_path


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("a.txt", "a.txt"),
        ("reports/2026/q1.csv", "reports/2026/q1.csv"),
        ("café/日本語.txt", "café/日本語.txt"),
        ("name with spaces.txt", "name with spaces.txt"),
        ("50% off.txt", "50% off.txt"),
        (".hidden", ".hidden"),
        ("a..b/c...d", "a..b/c...d"),
    ],
)
def test_clean_path_accepts_ordinary_relative_paths(given: str, expected: str) -> None:
    assert clean_path(given) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "..",
        "../x",
        "a/../b",
        "a/..",
        "/etc/passwd",
        "/",
        "a\\b",
        "..\\x",
        "a\x00b",
        "a\nb",
        "a\tb",
        "a\x7fb",
        "a\x85b",
        "a//b",
        "a/",
        "./a",
        "a/./b",
        ".",
        "%2e%2e/x",
        "%2E%2E/x",
        "a%2fb",
        "a%2Fb",
        "a%5cb",
        "%252e%252e/x",
        "a%00b",
        "\ud800.txt",
    ],
)
def test_clean_path_refuses_unsafe_paths(bad: str) -> None:
    with pytest.raises(ValueError):
        clean_path(bad)


def test_clean_path_error_names_the_reason() -> None:
    with pytest.raises(ValueError, match="'\\.\\.'"):
        clean_path("a/../b")


def test_clean_path_limit_is_1024_bytes_of_utf8() -> None:
    assert MAX_PATH_BYTES == 1024
    assert clean_path("a" * 1024) == "a" * 1024
    with pytest.raises(ValueError):
        clean_path("a" * 1025)
    # 512 two-byte characters fit exactly; one more does not
    assert clean_path("é" * 512) == "é" * 512
    with pytest.raises(ValueError):
        clean_path("é" * 513)


def test_clean_path_requires_a_string() -> None:
    with pytest.raises(TypeError):
        clean_path(b"a.txt")  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("path", ["a.bast-tmp", "x/y/.abc.bast-tmp"])
def test_the_temp_suffix_is_reserved(path: str) -> None:
    with pytest.raises(ValueError, match="bast-tmp"):
        clean_path(path)


@pytest.mark.parametrize("path", ["${filename}", "a/${filename}", "a$b", "a{b", "a}b"])
def test_dollar_and_braces_are_refused(path: str) -> None:
    with pytest.raises(ValueError, match=r"\$"):
        clean_path(path)
