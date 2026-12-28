"""Path safety for storage: one function every disk runs a caller-supplied path through.

A storage path is a relative POSIX path of at most 1024 bytes of UTF-8. `clean_path` refuses, with
`ValueError`, anything that could leave a disk's root or an organization's prefix, or be read two
ways by two layers:

- empty paths and empty segments (`a//b`, a trailing `/`), and `.` / `..` segments (so a leading
  `./` is refused too);
- absolute paths (a leading `/`) and backslashes;
- NUL and every other control character (Unicode category Cc: C0, DEL and C1);
- percent-escapes (`%` followed by two hex digits), which covers `%2e%2e`, `%2f`, `%5c` and
  double-encoding such as `%252e`. Decision: refuse rather than decode-then-check, so the stored
  path is exactly the path the caller gave, never one a later layer might decode again. A lone `%`
  (`50% off.txt`) is allowed;
- text that is not valid UTF-8 (lone surrogates);
- `$`, `{` and `}`: S3's presigned POST reads `${filename}` in a key as "any key starting with
  what comes before it", which would let one upload link write to other paths under its prefix;
- a path ending in `.bast-tmp` (`RESERVED_SUFFIX`), the suffix the local disk gives its in-flight
  writes; every disk refuses it, so a path that works on one disk works on all.

Accepted paths are returned unchanged: after those refusals they are already normalised.
"""

import re
import unicodedata

MAX_PATH_BYTES = 1024
RESERVED_SUFFIX = ".bast-tmp"

_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def clean_path(path: str) -> str:
    """The normalised relative POSIX path for `path`, or `ValueError` naming why it is refused."""
    if not isinstance(path, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("a storage path must be a str")
    if not path:
        raise ValueError("a storage path cannot be empty")
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("a storage path must be valid UTF-8") from None
    if len(encoded) > MAX_PATH_BYTES:
        raise ValueError(f"a storage path is at most {MAX_PATH_BYTES} bytes of UTF-8")
    if "\\" in path:
        raise ValueError("a storage path cannot contain a backslash")
    if any(unicodedata.category(char) == "Cc" for char in path):
        raise ValueError("a storage path cannot contain control characters")
    if _PERCENT_ESCAPE.search(path):
        raise ValueError("a storage path cannot contain percent-encoded characters")
    if any(char in "${}" for char in path):
        raise ValueError("a storage path cannot contain '$', '{' or '}'")
    if path.startswith("/"):
        raise ValueError("a storage path must be relative, not start with '/'")
    for segment in path.split("/"):
        if not segment:
            raise ValueError("a storage path cannot contain an empty segment ('//' or a trailing '/')")
        if segment == "..":
            raise ValueError("a storage path cannot contain a '..' segment")
        if segment == ".":
            raise ValueError("a storage path cannot contain a '.' segment")
    if path.endswith(RESERVED_SUFFIX):
        raise ValueError(f"a storage path cannot end with {RESERVED_SUFFIX!r} (reserved for writes in progress)")
    return path


def clean_copy(source: str, target: str) -> tuple[str, str]:
    """Both paths of a copy, each through `clean_path`; `ValueError` when they are the same path."""
    cleaned = clean_path(source), clean_path(target)
    if cleaned[0] == cleaned[1]:
        raise ValueError("a file cannot be copied onto itself: source and target are the same path")
    return cleaned
