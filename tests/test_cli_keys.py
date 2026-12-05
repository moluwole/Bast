"""`panther key:rotate`: stage a key, promote it, or replace a leaked one, editing ./.env only."""

import re
import stat
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from bast import cli

OLD = "old-key-" + "o" * 40
NEXT = "next-key-" + "n" * 40
P1 = "prev-key-" + "p" * 40


def invoke(*args: str) -> Result:
    return CliRunner().invoke(cli.main, ["key:rotate", *args])


def write_env(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(text)
    return path


def values(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in path.read_text().splitlines():
        name, _, value = line.partition("=")
        found[name] = value
    return found


def test_stage_writes_next_and_keeps_the_key(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"DEBUG=true\nAPP_KEY={OLD}\n")
    result = invoke("--stage")
    assert result.exit_code == 0, result.output
    found = values(env)
    assert found["APP_KEY"] == OLD
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", found["APP_KEY_NEXT"])
    assert found["DEBUG"] == "true"
    assert "restart" in result.output
    assert "key:rotate" in result.output


def test_stage_refuses_when_a_key_is_already_staged(tmp_path: Path) -> None:
    text = f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\n"
    env = write_env(tmp_path, text)
    result = invoke("--stage")
    assert result.exit_code != 0
    assert "staged" in result.output
    assert env.read_text() == text


def test_promote_moves_next_to_key_and_old_to_previous(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\nDEBUG=true\n")
    result = invoke()
    assert result.exit_code == 0, result.output
    found = values(env)
    assert found["APP_KEY"] == NEXT
    assert found["APP_KEY_PREVIOUS"] == OLD
    assert not found.get("APP_KEY_NEXT")
    assert found["DEBUG"] == "true"
    assert "key:reseal" in result.output
    assert "key:status" in result.output


def test_promote_puts_the_old_key_in_front_of_the_previous_ones(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\nAPP_KEY_PREVIOUS= {P1} ,,\n")
    assert invoke().exit_code == 0
    assert values(env)["APP_KEY_PREVIOUS"] == f"{OLD},{P1}"


def test_promote_with_nothing_staged_names_stage(tmp_path: Path) -> None:
    text = f"APP_KEY={OLD}\nAPP_KEY_NEXT=\n"
    env = write_env(tmp_path, text)
    result = invoke()
    assert result.exit_code != 0
    assert "--stage" in result.output
    assert env.read_text() == text


def test_leaked_replaces_the_key_and_forgets_the_old_one(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\nAPP_KEY_PREVIOUS={OLD},{P1}\n")
    result = invoke("--leaked")
    assert result.exit_code == 0, result.output
    found = values(env)
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", found["APP_KEY"])
    assert found["APP_KEY"] not in (OLD, NEXT)
    assert found["APP_KEY_PREVIOUS"] == P1
    assert not found.get("APP_KEY_NEXT")
    assert OLD not in env.read_text()
    assert "jobs:failed" in result.output
    assert "jobs:reseal" in result.output


def test_leaked_with_only_the_old_key_previous_leaves_none(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_PREVIOUS={OLD}\n")
    assert invoke("--leaked").exit_code == 0
    assert not values(env).get("APP_KEY_PREVIOUS")


def test_stage_and_leaked_together_is_a_usage_error(tmp_path: Path) -> None:
    text = f"APP_KEY={OLD}\n"
    env = write_env(tmp_path, text)
    result = invoke("--stage", "--leaked")
    assert result.exit_code == 2
    assert env.read_text() == text


@pytest.mark.parametrize("flags", [(), ("--stage",), ("--leaked",)])
def test_no_env_file_is_refused_and_nothing_is_created(tmp_path: Path, flags: tuple[str, ...]) -> None:
    result = invoke(*flags)
    assert result.exit_code != 0
    assert not (tmp_path / ".env").exists()


def test_keys_in_the_environment_are_reported_not_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_KEY", OLD)
    result = invoke("--stage")
    assert result.exit_code != 0
    assert "environment" in result.output
    assert not (tmp_path / ".env").exists()
    text = "DEBUG=true\n"
    env = write_env(tmp_path, text)
    result = invoke("--stage")
    assert result.exit_code != 0
    assert "environment" in result.output
    assert env.read_text() == text
    assert OLD not in result.output


def test_rotate_never_prints_keys(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_PREVIOUS={P1}\n")
    outputs = [invoke("--stage").output]
    staged = values(env)["APP_KEY_NEXT"]
    outputs.append(invoke().output)
    promoted = values(env)["APP_KEY"]
    outputs.append(invoke("--leaked").output)
    leaked = values(env)["APP_KEY"]
    for output in outputs:
        for secret in (OLD, P1, staged, promoted, leaked):
            assert secret not in output


def test_file_mode_is_preserved(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\n")
    env.chmod(0o640)
    assert invoke("--stage").exit_code == 0
    assert invoke().exit_code == 0
    assert invoke("--leaked").exit_code == 0
    assert stat.S_IMODE(env.stat().st_mode) == 0o640
