"""The docs reminder maps changed feature code to the page that documents it."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("docs_reminder", ROOT / "scripts" / "docs_reminder.py")
assert _spec is not None and _spec.loader is not None
reminder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reminder)


def _run(text: str) -> tuple[int, str]:
    out = io.StringIO()
    code = reminder.main(io.StringIO(text), out)
    return code, out.getvalue()


def test_code_change_without_page_asks_for_page() -> None:
    assert reminder.pages_to_check(["src/bast/jobs/worker.py"]) == ["docs/features/jobs.md"]


def test_page_changed_too_means_no_reminder() -> None:
    assert reminder.pages_to_check(["src/bast/jobs/worker.py", "docs/features/jobs.md"]) == []


def test_database_prefixes() -> None:
    for path in ("src/bast/models/query.py", "src/bast/migrations/x.py", "src/bast/modules/database.py"):
        assert reminder.pages_to_check([path]) == ["docs/features/database.md"]


def test_file_prefix() -> None:
    assert reminder.pages_to_check(["src/bast/audit.py"]) == ["docs/features/audit.md"]


def test_unmapped_paths_are_ignored() -> None:
    changed = ["src/bast/rest.py", "tests/jobs/test_worker.py", "README.md", "docs/index.md"]
    assert reminder.pages_to_check(changed) == []


def test_sorted_and_deduplicated() -> None:
    changed = ["src/bast/mail/x.py", "src/bast/jobs/a.py", "src/bast/jobs/b.py"]
    assert reminder.pages_to_check(changed) == ["docs/features/jobs.md", "docs/features/mail.md"]


def test_longest_prefix_wins() -> None:
    assert reminder.pages_to_check(["src/bast/jobs/scheduler.py"]) == ["docs/features/scheduling.md"]
    assert reminder.pages_to_check(["src/bast/mcp/tokens.py"]) == ["docs/features/mcp-tokens.md"]
    assert reminder.pages_to_check(["src/bast/uploads/upload.py"]) == ["docs/features/storage.md"]
    assert reminder.pages_to_check(["src/bast/observability/http.py"]) == ["docs/deployment/observability.md"]


def test_file_prefix_does_not_match_longer_name() -> None:
    assert reminder.pages_to_check(["src/bast/audit_extra.py"]) == []


def test_blank_lines_and_whitespace_ignored() -> None:
    code, out = _run("\n  src/bast/auth/x.py  \n\n")
    assert code == 0
    assert out.count("::warning") == 1
    assert "docs/features/auth.md" in out


def test_every_mapped_page_exists() -> None:
    for page in reminder.FEATURE_PAGES.values():
        assert (ROOT / page).is_file(), page


def test_every_mapped_code_path_exists() -> None:
    for prefix in reminder.FEATURE_PAGES:
        path = ROOT / prefix
        if prefix.endswith("/"):
            assert path.is_dir(), prefix
        else:
            assert path.is_file(), prefix


def test_main_output_is_exact() -> None:
    code, out = _run("src/bast/jobs/worker.py\n")
    assert code == 0
    assert out == (
        "::warning title=Docs::docs/features/jobs.md was not changed, but its feature's code was. "
        "Update it if behaviour a user can see changed.\n"
    )


def test_main_empty_input() -> None:
    assert _run("") == (0, "")


def test_main_never_echoes_input() -> None:
    assert _run("::error::x\n%0A\n") == (0, "")
