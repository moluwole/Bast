"""`panther key:rotate` (stage a key, promote it, or replace a leaked one, editing ./.env only), and
`key:status` and `key:reseal` (what in the queue still needs an old key; move it to the current one),
and `jobs:reseal` (one parked job, reviewed, re-signed after a leak)."""

import asyncio
import os
import re
import stat
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner, Result
from pydantic import SecretStr

import bast.mail.job  # noqa: F401  # pyright: ignore[reportUnusedImport]  (registers mail.send before an app is built)
from bast import cli
from bast._redaction import REDACTED
from bast.actors import ActorRef
from bast.jobs import run_pending
from bast.jobs.drivers import QueueDriver
from bast.jobs.envelope import REJECTED, Envelope, JobStatus, sign, signed_with_current
from bast.jobs.reseal import input_digest
from bast.jobs.runtime import runtime
from bast.jobs.sealed import KEY_LABEL as INPUTS_LABEL
from bast.jobs.sealed import seal as seal_inputs
from bast.jobs.sealed import unseal as unseal_inputs
from bast.keys import derived_key
from bast.mail.sealed import KEY_LABEL, seal, unseal
from bast.settings import configure_settings, get_settings
from tests.jobs.conftest import SECRET, Build, Clock, build, clock, queue_driver, queued, shop  # noqa: F401  (fixtures)
from tests.test_cli_jobs import REPO, cli_run, dispatch, env_for, project, redis_only  # noqa: F401  (fixtures)

OLD = "old-key-" + "o" * 40
NEXT = "next-key-" + "n" * 40
P1 = "prev-key-" + "p" * 40


@pytest.fixture(autouse=True)
def _no_key_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """key:rotate refuses when a key is a real environment variable: a developer's exported key (in any
    case, as settings match names) must not decide these tests."""
    for name in list(os.environ):
        if name.upper() in ("APP_KEY", "APP_KEY_NEXT", "APP_KEY_PREVIOUS"):
            monkeypatch.delenv(name)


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


def test_leaked_replaces_the_key_and_drops_every_previous_one(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\nAPP_KEY_PREVIOUS={OLD},{P1}\n")
    result = invoke("--leaked", "--yes")
    assert result.exit_code == 0, result.output
    found = values(env)
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", found["APP_KEY"])
    assert found["APP_KEY"] not in (OLD, NEXT)
    assert "APP_KEY_PREVIOUS" not in found
    assert not found.get("APP_KEY_NEXT")
    for old in (OLD, NEXT, P1):
        assert old not in env.read_text()
    assert "Removed 2 previous keys" in result.output
    assert "jobs:failed" in result.output
    assert "jobs:reseal" in result.output


def test_leaked_keep_previous_keeps_all_but_the_leaked_key_and_warns(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_PREVIOUS={OLD},{P1}\n")
    result = invoke("--leaked", "--keep-previous", "--yes")
    assert result.exit_code == 0, result.output
    assert values(env)["APP_KEY_PREVIOUS"] == P1
    assert OLD not in env.read_text()
    assert "Kept 1 previous key" in result.output
    assert "fully trusted" in result.output and "not exposed" in result.output
    for secret in (OLD, P1):
        assert secret not in result.output


def test_keep_previous_help_says_kept_keys_stay_trusted() -> None:
    result = CliRunner().invoke(cli.main, ["key:rotate", "--help"])
    assert result.exit_code == 0
    assert "--keep-previous" in result.output and "fully trusted" in " ".join(result.output.split())


@pytest.mark.parametrize(
    "flags", [("--keep-previous",), ("--stage", "--keep-previous"), ("--yes",), ("--stage", "--yes")]
)
def test_keep_previous_and_yes_without_leaked_are_usage_errors(tmp_path: Path, flags: tuple[str, ...]) -> None:
    text = f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\n"
    env = write_env(tmp_path, text)
    result = invoke(*flags)
    assert result.exit_code == 2, result.output
    assert env.read_text() == text


def test_leaked_drops_the_previous_keys_so_their_tokens_are_refused(tmp_path: Path) -> None:
    from bast.auth.tokens import decode_access_claims, issue_access_token
    from bast.errors import Unauthenticated
    from bast.settings import Settings

    configure_settings(Settings(database_url="sqlite+aiosqlite://", app_key=SecretStr(P1)))
    token = issue_access_token(7)  # signed with P1's derived auth key, P1 then retired to previous
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_PREVIOUS={P1}\n")
    configure_settings(Settings(database_url="sqlite+aiosqlite://"))  # read from .env
    assert decode_access_claims(token) == (7, 0)

    assert invoke("--leaked", "--yes").exit_code == 0

    assert P1 not in env.read_text() and OLD not in env.read_text()
    configure_settings(Settings(database_url="sqlite+aiosqlite://"))  # the restart after the rotation
    with pytest.raises(Unauthenticated):
        decode_access_claims(token)


def test_leaked_with_keep_previous_still_accepts_kept_tokens(tmp_path: Path) -> None:
    from bast.auth.tokens import decode_access_claims, issue_access_token
    from bast.errors import Unauthenticated
    from bast.settings import Settings

    configure_settings(Settings(database_url="sqlite+aiosqlite://", app_key=SecretStr(P1)))
    kept = issue_access_token(7)
    configure_settings(Settings(database_url="sqlite+aiosqlite://", app_key=SecretStr(OLD)))
    leaked = issue_access_token(8)
    write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_PREVIOUS={P1}\n")

    assert invoke("--leaked", "--keep-previous", "--yes").exit_code == 0

    configure_settings(Settings(database_url="sqlite+aiosqlite://"))
    assert decode_access_claims(kept) == (7, 0)
    with pytest.raises(Unauthenticated):
        decode_access_claims(leaked)


def test_leaked_asks_first_and_says_to_save_the_old_key_for_queued_mail_and_secret_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: True)
    text = f"APP_KEY={OLD}\n"
    env = write_env(tmp_path, text)

    declined = CliRunner().invoke(cli.main, ["key:rotate", "--leaked"], input="n\n")
    assert declined.exit_code != 0
    assert env.read_text() == text
    out = " ".join(declined.output.split())
    assert (
        "Queued mail and the secret inputs of queued jobs were sealed with the current APP_KEY: resealing them "
        "later (`panther jobs:reseal`) needs that old key, and this replaces it. If mail or jobs with secret "
        "inputs are queued, copy the current APP_KEY from .env somewhere safe first."
    ) in out
    assert OLD not in declined.output

    accepted = CliRunner().invoke(cli.main, ["key:rotate", "--leaked"], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert values(env)["APP_KEY"] != OLD
    assert OLD not in accepted.output


def test_leaked_without_a_terminal_or_yes_changes_nothing(tmp_path: Path) -> None:
    text = f"APP_KEY={OLD}\nAPP_KEY_PREVIOUS={P1}\n"
    env = write_env(tmp_path, text)
    result = CliRunner().invoke(cli.main, ["key:rotate", "--leaked"], input="y\n")
    assert result.exit_code != 0
    assert "--yes" in result.output
    assert env.read_text() == text


def test_stage_and_leaked_together_is_a_usage_error(tmp_path: Path) -> None:
    text = f"APP_KEY={OLD}\n"
    env = write_env(tmp_path, text)
    result = invoke("--stage", "--leaked")
    assert result.exit_code == 2
    assert env.read_text() == text


@pytest.mark.parametrize("flags", [(), ("--stage",), ("--leaked", "--yes")])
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
    outputs.append(invoke("--leaked", "--yes").output)
    leaked = values(env)["APP_KEY"]
    for output in outputs:
        for secret in (OLD, P1, staged, promoted, leaked):
            assert secret not in output


@pytest.mark.parametrize("flags", [("--stage",), (), ("--leaked", "--yes")])
def test_env_file_is_left_private(tmp_path: Path, flags: tuple[str, ...]) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\n" if flags == () else f"APP_KEY={OLD}\n")
    env.chmod(0o644)
    result = invoke(*flags)
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert "permissions" in result.output and "0600" in result.output


def test_the_permissions_warning_names_the_mode_actually_written(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\n")
    env.chmod(0o744)
    result = invoke("--stage")
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(env.stat().st_mode) == 0o700
    assert "from 0744 to 0700" in result.output and "0600" not in result.output


def test_a_mode_with_no_owner_bits_is_written_0600_and_reported_as_it_was(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\n")
    env.chmod(0o040)
    assert cli._write_env_file(env, "APP_KEY=x\n") == (0o040, 0o600)  # pyright: ignore[reportPrivateUsage]
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_an_env_file_the_owner_cannot_read_is_refused_cleanly(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\n")
    env.chmod(0o040)
    result = invoke("--stage")
    assert result.exit_code == 1
    assert "Could not read .env (PermissionError)" in result.output
    env.chmod(0o600)
    assert env.read_text() == f"APP_KEY={OLD}\n"


def test_env_file_mode_without_group_or_other_bits_is_kept_and_not_warned_about(tmp_path: Path) -> None:
    env = write_env(tmp_path, f"APP_KEY={OLD}\n")
    env.chmod(0o400)
    result = invoke("--stage")
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(env.stat().st_mode) == 0o400
    assert "permissions" not in result.output


def test_a_failed_write_leaves_the_env_file_as_it_was(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = f"APP_KEY={OLD}\n"
    env = write_env(tmp_path, text)

    def broken(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cli.os, "fsync", broken)
    result = invoke("--stage")
    assert result.exit_code == 1
    assert "Could not write .env (OSError): it was left as it was" in result.output
    assert env.read_text() == text
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]  # no temporary file left behind


def test_a_symlinked_env_file_stays_a_link(tmp_path: Path) -> None:
    real = tmp_path / "real.env"
    real.write_text(f"APP_KEY={OLD}\n")
    (tmp_path / ".env").symlink_to(real)
    assert invoke("--stage").exit_code == 0
    assert (tmp_path / ".env").is_symlink()
    assert "APP_KEY_NEXT=" in real.read_text()


def test_the_env_file_is_read_back_after_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_env(tmp_path, f"APP_KEY={OLD}\n")
    monkeypatch.setattr(cli, "_effective_env", lambda path: {"APP_KEY": "something-else"})
    result = invoke("--stage")
    assert result.exit_code != 0
    assert "does not read back" in result.output
    assert OLD not in result.output


# Refusals: keys in real environment variables, and .env lines key:rotate cannot edit safely.

MODES = [("--stage",), (), ("--leaked", "--yes")]


@pytest.mark.parametrize("flags", MODES)
@pytest.mark.parametrize("variable", ["APP_KEY", "APP_KEY_NEXT", "APP_KEY_PREVIOUS", "app_key_previous"])
def test_a_key_in_a_real_environment_variable_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...], variable: str
) -> None:
    text = f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\n"
    env = write_env(tmp_path, text)
    monkeypatch.setenv(variable, P1)
    result = invoke(*flags)
    assert result.exit_code != 0
    assert variable in result.output and "environment" in result.output
    assert P1 not in result.output and OLD not in result.output
    assert env.read_bytes() == text.encode()


AMBIGUOUS = [
    f"APP_KEY={OLD}\nAPP_KEY={NEXT}\n",
    f"APP_KEY={OLD}\napp_key={NEXT}\n",
    f"export APP_KEY={OLD}\n",
    f"APP_KEY = {OLD}\n",
    f"APP_KEY={OLD}\nexport APP_KEY_PREVIOUS={P1}\n",
    f"APP_KEY={OLD}\nAPP_KEY_NEXT={NEXT}\nAPP_KEY_NEXT={P1}\n",
    f"APP_KEY={OLD}\nAPP_KEY_PREVIOUS={P1} # retired in March\n",
    f'APP_KEY={OLD}\nNOTE="a\nAPP_KEY_NEXT={NEXT}"\n',
    f"APP_KEY={OLD}\n  APP_KEY_NEXT={NEXT}\n",
]


@pytest.mark.parametrize("flags", MODES)
@pytest.mark.parametrize("text", AMBIGUOUS)
def test_an_env_file_key_rotate_cannot_edit_safely_is_refused(
    tmp_path: Path, flags: tuple[str, ...], text: str
) -> None:
    env = write_env(tmp_path, text)
    result = invoke(*flags)
    assert result.exit_code != 0, result.output
    assert "by hand" in result.output
    assert "generate:key" not in result.output
    for secret in (OLD, NEXT, P1):
        assert secret not in result.output
    assert env.read_bytes() == text.encode()


@pytest.mark.parametrize("text", [f"APP_KEY={OLD}\nAPP_KEY={NEXT}\n", f"APP_KEY={OLD}\napp_key={NEXT}\n"])
def test_a_key_set_twice_is_named_as_set_twice(tmp_path: Path, text: str) -> None:
    write_env(tmp_path, text)
    result = invoke("--stage")
    assert result.exit_code != 0
    assert "APP_KEY is set more than once" in result.output


def test_an_unsupported_app_key_line_is_not_answered_with_generate_key(tmp_path: Path) -> None:
    write_env(tmp_path, "export APP_KEY=\n")
    result = invoke("--stage")
    assert result.exit_code != 0
    assert "generate:key" not in result.output


@pytest.mark.parametrize(
    "text",
    [
        f"APP_KEY={OLD}\nAPP_KEY_NEXT=too-short\n",
        f"APP_KEY={OLD}\nAPP_KEY_NEXT={OLD}\n",
        f"APP_KEY={OLD},x\nAPP_KEY_NEXT={NEXT}\n",
        f'APP_KEY=" {OLD}"\nAPP_KEY_NEXT={NEXT}\n',
    ],
)
def test_promote_refuses_a_bad_staged_or_current_key(tmp_path: Path, text: str) -> None:
    env = write_env(tmp_path, text)
    result = invoke()
    assert result.exit_code != 0
    assert "by hand" in result.output and "--leaked" in result.output
    for secret in (OLD, NEXT, "too-short"):
        assert secret not in result.output
    assert env.read_bytes() == text.encode()


@pytest.mark.parametrize("text", ["APP_KEY=a\r\nDEBUG=true", f"APP_KEY='{OLD}'\nDEBUG=true\n"])
def test_stage_handles_crlf_quotes_and_no_trailing_newline(tmp_path: Path, text: str) -> None:
    write_env(tmp_path, text.replace("APP_KEY=a", f"APP_KEY={OLD}"))
    result = invoke("--stage")
    assert result.exit_code == 0, result.output
    from dotenv import dotenv_values

    found = dotenv_values(tmp_path / ".env")
    assert found["APP_KEY"] == OLD and found["DEBUG"] == "true"
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", found["APP_KEY_NEXT"] or "")


# --- key:status and key:reseal ---------------------------------------------------------------------
# Run as subprocesses against a real Redis (TEST_REDIS_URL), the way an operator runs them; the job
# shop is the app (see tests/test_cli_jobs.py).

ROTATED = "the-rotated-key-for-key-status-at-least-32-bytes"
STAGED = "a-staged-key-for-key-status-also-32-bytes-long"


def counts(output: str) -> dict[str, str]:
    """The "label: value" lines of a command's output."""
    return dict(line.rsplit(": ", 1) for line in output.splitlines() if ": " in line and not line.startswith("Error"))


@redis_only
async def test_status_then_reseal_then_status(
    build: Build,  # noqa: F811  (a fixture, imported)
    clock: Clock,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()  # jobs signed with SECRET
    clock.now = time.time()
    job_id = await dispatch("RecordRun", label="x")
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED, APP_KEY_PREVIOUS=SECRET.get_secret_value())

    code, out = await cli_run(project, env, "key:status")
    assert code == 0, out
    found = counts(out)
    assert found["Staged key"] == "no"
    assert found["Previous keys"] == "1"
    assert found["Jobs signed with APP_KEY"] == "0"
    assert found["Jobs that need a previous key (ready, delayed or parked)"] == "1"
    assert found["Jobs that need a previous key (in flight)"] == "0"
    assert found["Jobs no configured key verifies"] == "0"
    assert "Safe to remove APP_KEY_PREVIOUS" not in out
    assert "key:reseal" in out
    assert "900 seconds" in out and "storage" in out  # the reminder, always

    code, out = await cli_run(project, env, "key:reseal")
    assert code == 0, out
    # Compare only the reseal counts: the app's start-up may add its own "label: value" lines, such as
    # PostgreSQL's DATABASE_LOCK_TIMEOUT warning.
    expected = {
        "Resealed": "1",
        "Skipped (taken or changed meanwhile)": "0",
        "Jobs whose sealed inputs or mail no configured key opens": "0",
        "Left for review (no configured key verifies them)": "0",
    }
    found = counts(out)
    assert {label: found.get(label) for label in expected} == expected
    [held] = await queued()
    assert held.job_id == job_id
    configure_settings(get_settings().model_copy(update={"app_key": SecretStr(ROTATED)}))
    assert signed_with_current(held)

    code, out = await cli_run(project, env, "key:status")
    assert code == 0, out
    assert counts(out)["Jobs signed with APP_KEY"] == "1"
    lines = out.splitlines()
    verdict = lines.index("Safe to remove APP_KEY_PREVIOUS from the queue's side")
    assert "900 seconds" in lines[verdict + 1] and "storage" in lines[verdict + 1]


@redis_only
async def test_status_never_prints_keys(
    build: Build,  # noqa: F811  (a fixture, imported)
    clock: Clock,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()
    clock.now = time.time()
    await dispatch("RecordRun", label="x")
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED, APP_KEY_NEXT=STAGED, APP_KEY_PREVIOUS=f"{SECRET.get_secret_value()},{P1}")
    outputs: list[str] = []
    for command in ("key:status", "key:reseal", "key:status"):
        code, out = await cli_run(project, env, command)
        assert code == 0, out
        outputs.append(out)
    assert counts(outputs[0])["Staged key"] == "yes" and counts(outputs[0])["Previous keys"] == "2"
    for out in outputs:
        for secret in (ROTATED, STAGED, SECRET.get_secret_value(), P1):
            assert secret not in out


def test_key_status_and_reseal_refuse_the_memory_driver(
    fresh_process: None,
    project: Path,  # noqa: F811  (a fixture, imported)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in env_for(project, f"sqlite+aiosqlite:///{project}/w.db", redis_url=None, driver="memory").items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(project)
    monkeypatch.syspath_prepend(str(REPO))
    for command in ("key:status", "key:reseal"):
        sys.modules.pop("jobapp", None)
        result = CliRunner().invoke(cli.main, ["--app", "jobapp:app", command])
        assert result.exit_code == 2, result.output
        assert "use QUEUE_DRIVER=redis" in result.output
    sys.modules.pop("jobapp", None)


# --- jobs:reseal (the leak path: the old key is configured nowhere) --------------------------------

LEAKED = "a-leaked-key-for-jobs-reseal-at-least-32-bytes"
MAIL = {"to": ["someone@example.com"], "subject": "Reset your password", "text": "the-body-token-123"}


def use_key(app_key: str) -> None:
    configure_settings(
        get_settings().model_copy(
            update={"app_key": SecretStr(app_key), "app_key_previous": None, "app_key_next": None}
        )
    )


async def park_rejected(envelope: Envelope) -> None:
    """`envelope` queued, taken and parked as the runner parks one it refuses."""
    queue = runtime().driver
    assert await queue.push(envelope, status=JobStatus.queued(envelope))
    taken = await queue.reserve([envelope.queue], wait=0)
    assert taken is not None
    assert await queue.park(taken, state="failed", error=REJECTED, trusted=False)


def leaked_envelope(job_id: str, *, name: str = "record_run", queue: str = "default", **inputs: Any) -> Envelope:
    """A job signed with LEAKED (a mail job's message sealed with it too); APP_KEY is ROTATED after."""
    use_key(LEAKED)
    if name == "mail.send":
        inputs = {"message": seal(MAIL), "mailer": None}
    made = sign(
        Envelope(
            job_id=job_id, name=name, queue=queue, inputs=inputs, actor=ActorRef(type="user", id="42", organization_id=None),
            organization_id=None, max_retries=3, timeout=60, enqueued_at=time.time(), not_before=0,
        )
    )  # fmt: skip
    use_key(ROTATED)
    return made


API_KEY = "the-real-api-key-for-jobs-reseal"


def leaked_secret_job(job_id: str) -> Envelope:
    """A `uses_api_key` job as dispatch writes one, its inputs sealed and its envelope signed with LEAKED."""
    base = leaked_envelope(job_id, name="uses_api_key", api_key=REDACTED, label="x")
    use_key(LEAKED)
    system = ActorRef(type="system", id="test", organization_id=None)  # an actor the job shop lets run it
    sealed = seal_inputs({"api_key": API_KEY, "label": "x"}, name="uses_api_key", job_id=job_id)
    made = sign(replace(base, actor=system, sealed=sealed))
    use_key(ROTATED)
    return made


def opens_with_the_current_key_only(envelope: Envelope) -> dict[str, Any]:
    current = derived_key(INPUTS_LABEL)
    assert current is not None and envelope.sealed is not None
    return unseal_inputs(envelope.sealed, name=envelope.name, job_id=envelope.job_id, keys=[current])


async def cli_with_input(directory: Path, env: dict[str, str], text: str, *args: str) -> tuple[int, str]:
    """A command run as a subprocess with `text` on its standard input (a pipe: not a terminal)."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "bast.cli", "--app", "jobapp:app", *args,
        cwd=directory, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )  # fmt: skip
    out, _ = await asyncio.wait_for(process.communicate(text.encode()), timeout=60)
    return process.returncode or 0, out.decode()


@redis_only
async def test_jobs_reseal_shows_a_rejected_job_and_on_confirmation_queues_it_to_run(
    build: Build,  # noqa: F811  (a fixture, imported)
    clock: Clock,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()  # jobs signed with SECRET, which then leaks
    clock.now = time.time()
    job_id = await dispatch("RecordRun", label="needle-in-the-inputs")
    use_key(ROTATED)
    await run_pending()  # refused: parked as EnvelopeRejected
    assert [s.error for s in await runtime().driver.parked()] == [REJECTED]
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED)

    code, out = await cli_with_input(project, env, "y\n", "jobs:reseal", job_id)

    assert code == 0, out
    assert f"Job: {job_id}" in out and "Name (unverified): record_run" in out and "Queue (unverified): default" in out
    assert "Actor (unverified): system:test" in out
    assert "Organization (unverified): -" in out
    assert f"Inputs (unverified, sha256 digests): label={input_digest('needle-in-the-inputs')}" in out
    assert "needle-in-the-inputs" not in out
    assert "Re-sign with the current key and queue it again?" in out
    for secret in (ROTATED, SECRET.get_secret_value()):
        assert secret not in out
    assert await runtime().driver.parked() == []
    await run_pending()  # this process holds ROTATED: the resealed job runs
    assert [(run.job, run.inputs) for run in shop().runs] == [("record_run", {"label": "needle-in-the-inputs"})]


@redis_only
async def test_jobs_reseal_declined_leaves_the_job_parked(
    build: Build,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()
    envelope = leaked_envelope("job-1", label="x")
    await park_rejected(envelope)
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED)

    code, out = await cli_with_input(project, env, "n\n", "jobs:reseal", "job-1")

    assert code == 1, out
    assert "still parked" in out
    assert [s.id for s in await runtime().driver.parked()] == ["job-1"]
    found = await runtime().driver.parked_envelope("job-1")
    assert found is not None and found[0].signature == envelope.signature


@redis_only
async def test_jobs_reseal_of_a_mail_opens_it_with_the_old_key_from_stdin(
    build: Build,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()
    await park_rejected(leaked_envelope("mail-1", name="mail.send", queue="mail"))
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED)

    code, out = await cli_with_input(
        project, env, f"  {LEAKED}  \n", "jobs:reseal", "mail-1", "--yes", "--old-key-stdin"
    )

    assert code == 0, out
    assert "Recipients (unverified): someone@example.com" in out
    assert "Subject (unverified): Reset your password" in out
    assert "message=(sealed: not shown)" in out
    assert "the-body-token-123" not in out
    for secret in (LEAKED, ROTATED, SECRET.get_secret_value()):
        assert secret not in out
    [held] = await queued()
    assert signed_with_current(held)
    current = derived_key(KEY_LABEL)
    assert current is not None
    assert unseal(held.inputs["message"], keys=[current]) == MAIL


@redis_only
async def test_jobs_reseal_with_the_wrong_old_key_changes_nothing(
    build: Build,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()
    envelope = leaked_envelope("mail-1", name="mail.send", queue="mail")
    await park_rejected(envelope)
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED)
    wrong = "not-the-key-that-sealed-this-message-32-bytes"

    code, out = await cli_with_input(project, env, f"{wrong}\n", "jobs:reseal", "mail-1", "--yes", "--old-key-stdin")

    assert code == 1, out
    assert "does not open" in out and "nothing was changed" in out
    assert wrong not in out and "someone@example.com" not in out
    found = await runtime().driver.parked_envelope("mail-1")
    assert found is not None
    assert (found[0].signature, found[0].inputs) == (envelope.signature, envelope.inputs)


@redis_only
async def test_jobs_reseal_of_a_job_that_is_not_parked_is_refused(
    build: Build,  # noqa: F811
    clock: Clock,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()
    clock.now = time.time()
    job_id = await dispatch("RecordRun", label="x")  # waiting, not parked
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)

    for some_id in (job_id, "no-such-job"):
        code, out = await cli_with_input(project, env, "y\n", "jobs:reseal", some_id, "--yes")
        assert code == 1, out
        assert "not parked" in out
    [held] = await queued()
    assert held.job_id == job_id


@redis_only
async def test_jobs_reseal_neutralises_control_characters_in_what_it_shows(
    build: Build,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()
    forged = replace(
        leaked_envelope("job-1", label="x"),
        actor=ActorRef(type="user", id="evil\x1b[2J\x07", organization_id=None),
        inputs={"label\x1b]0;owned\x07": "x"},
    )
    await park_rejected(forged)
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED)

    code, out = await cli_with_input(project, env, "n\n", "jobs:reseal", "job-1")

    assert code == 1, out
    assert "\x1b" not in out and "\x07" not in out
    assert "Actor (unverified): user:evil??2J?" in out
    assert "Inputs (unverified, sha256 digests): label??0?owned?=" in out


@redis_only
async def test_jobs_reseal_of_a_job_a_configured_key_verifies_still_asks_and_names_jobs_retry(
    build: Build,  # noqa: F811
    clock: Clock,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()
    clock.now = time.time()
    job_id = await dispatch("AlwaysFails")
    await run_pending()  # parked as failed, signed with SECRET (still APP_KEY)
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)

    code, out = await cli_with_input(project, env, "y\n", "jobs:reseal", job_id)

    assert code == 0, out
    assert "jobs:retry" in out
    assert "Re-sign with the current key and queue it again?" in out
    assert [e.job_id for e in await queued()] == [job_id]


@redis_only
async def test_jobs_reseal_of_sealed_inputs_opens_them_with_the_old_key_from_stdin(
    build: Build,  # noqa: F811
    redis_url: str,
    project: Path,  # noqa: F811
) -> None:
    app = await build()
    await park_rejected(leaked_secret_job("job-1"))
    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    env.update(APP_KEY=ROTATED)

    code, out = await cli_with_input(project, env, f"{LEAKED}\n", "jobs:reseal", "job-1", "--yes", "--old-key-stdin")

    assert code == 0, out
    assert "api_key=(sealed: not shown)" in out
    for secret in (LEAKED, ROTATED, SECRET.get_secret_value(), API_KEY):
        assert secret not in out
    [held] = await queued()
    assert signed_with_current(held)
    assert opens_with_the_current_key_only(held) == {"api_key": API_KEY, "label": "x"}


# In-process (memory queue, the command run in a thread): the hidden prompt, which needs a terminal.


@pytest.fixture
def in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """`jobs:reseal` run against this process's queue, with no app to load."""
    monkeypatch.setattr(cli, "_queue_app", lambda ctx, what: (None, None))
    monkeypatch.setattr(cli, "_run_queue_command", lambda app, spec, work, what: asyncio.run(work))


async def reseal_in_process(text: str, *args: str) -> Result:
    return await asyncio.to_thread(CliRunner().invoke, cli.main, ["jobs:reseal", *args], input=text)


async def test_reseal_one_never_prints_keys(
    build: Build,  # noqa: F811
    in_process: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await build()
    await park_rejected(leaked_envelope("mail-1", name="mail.send", queue="mail"))
    monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: True)

    result = await reseal_in_process(f"{LEAKED}\ny\n", "mail-1")

    assert result.exit_code == 0, result.output
    assert "Subject (unverified): Reset your password" in result.output
    for secret in (LEAKED, ROTATED, SECRET.get_secret_value(), "the-body-token-123"):
        assert secret not in result.output
    [held] = await queued()
    assert signed_with_current(held)


async def test_jobs_reseal_of_a_mail_without_a_terminal_or_stdin_option_fails_at_once(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    await park_rejected(leaked_envelope("mail-1", name="mail.send", queue="mail"))

    result = await reseal_in_process(f"{LEAKED}\n", "mail-1", "--yes")

    assert result.exit_code == 1, result.output
    assert "--old-key-stdin" in result.output and "terminal" in result.output
    assert [s.id for s in await runtime().driver.parked()] == ["mail-1"]


async def test_jobs_reseal_labels_everything_the_envelope_or_status_claims(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    await park_rejected(leaked_envelope("job-1", label="secret-ish-value", count=3))

    result = await reseal_in_process("n\n", "job-1")

    assert result.exit_code == 1, result.output
    lines = result.output.splitlines()
    for label in ("Name", "Queue", "Enqueued at", "Attempts", "Parked as", "Actor", "Organization"):
        assert any(line.startswith(f"{label} (unverified): ") for line in lines), label
    assert (
        f"Inputs (unverified, sha256 digests): count={input_digest(3)}, label={input_digest('secret-ish-value')}"
        in lines
    )
    assert "secret-ish-value" not in result.output


async def test_jobs_reseal_show_inputs_shows_each_value_whole_and_cleaned(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    await park_rejected(leaked_envelope("job-1", label="evil\x1b[2J" + "x" * 500 + "PAYLOAD-AT-THE-END", count=3))

    result = await reseal_in_process("n\n", "job-1", "--show-inputs")

    assert result.exit_code == 1, result.output
    [line] = [line for line in result.output.splitlines() if line.startswith("Inputs (unverified): ")]
    assert line == "Inputs (unverified): count=3, label=evil??2J" + "x" * 500 + "PAYLOAD-AT-THE-END"
    assert "\x1b" not in result.output


async def test_jobs_reseal_of_a_mail_shows_the_job_before_asking_for_the_old_key(
    build: Build,  # noqa: F811
    in_process: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await build()
    await park_rejected(leaked_envelope("mail-1", name="mail.send", queue="mail"))
    monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: True)

    result = await reseal_in_process(f"{LEAKED}\nn\n", "mail-1")

    out = result.output
    assert out.index("Name (unverified): mail.send") < out.index("Old APP_KEY") < out.index("Recipients (unverified)")
    assert out.index("Recipients (unverified)") < out.index("Re-sign with the current key")


async def test_jobs_reseal_of_a_mail_never_shows_the_sealed_message_or_body(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    envelope = leaked_envelope("mail-1", name="mail.send", queue="mail")
    await park_rejected(envelope)

    for flags in ((), ("--show-inputs",)):
        result = await asyncio.to_thread(
            CliRunner().invoke, cli.main, ["jobs:reseal", "mail-1", "--old-key-stdin", *flags], input=f"{LEAKED}\nn\n"
        )
        assert "Subject (unverified): Reset your password" in result.output
        assert "message=(sealed: not shown)" in result.output
        assert envelope.inputs["message"] not in result.output
        assert envelope.inputs["message"][:24] not in result.output
        assert "the-body-token-123" not in result.output


async def test_jobs_reseal_marks_cc_and_bcc_recipients(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    use_key(LEAKED)
    message = seal({**MAIL, "cc": ["copy@example.com"], "bcc": ["hidden@example.com"]})
    envelope = sign(replace(leaked_envelope("mail-1", name="mail.send", queue="mail"), inputs={"message": message}))
    use_key(ROTATED)
    await park_rejected(envelope)

    result = await asyncio.to_thread(
        CliRunner().invoke, cli.main, ["jobs:reseal", "mail-1", "--old-key-stdin"], input=f"{LEAKED}\nn\n"
    )

    assert (
        "Recipients (unverified): someone@example.com, copy@example.com (cc), hidden@example.com (bcc)" in result.output
    )


async def test_old_key_stdin_on_a_terminal_asks_with_a_hidden_prompt(
    build: Build,  # noqa: F811
    in_process: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await build()
    await park_rejected(leaked_envelope("mail-1", name="mail.send", queue="mail"))
    monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: True)
    hidden: list[bool] = []
    real = click.prompt

    def spy(*args: Any, **kwargs: Any) -> Any:
        hidden.append(bool(kwargs.get("hide_input")))
        return real(*args, **kwargs)

    monkeypatch.setattr(click, "prompt", spy)

    result = await reseal_in_process(f"{LEAKED}\ny\n", "mail-1", "--old-key-stdin")

    assert result.exit_code == 0, result.output
    assert hidden == [True]
    assert LEAKED not in result.output


async def test_jobs_reseal_names_jobs_retry_only_for_a_job_not_refused_for_its_envelope(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    use_key(ROTATED)
    verified = sign(replace(leaked_envelope("job-1", label="x"), job_id="job-1"))  # signed with ROTATED
    await park_rejected(verified)  # parked as EnvelopeRejected, yet a configured key verifies it now
    rejected = await reseal_in_process("n\n", "job-1")
    assert "jobs:retry" not in rejected.output
    assert "A configured key verifies this job" in rejected.output

    other = sign(replace(verified, job_id="job-2"))
    queue = runtime().driver
    assert await queue.push(other, status=JobStatus.queued(other))
    taken = await queue.reserve([other.queue], wait=0)
    assert taken is not None and await queue.park(taken, state="failed", error="RuntimeError")
    failed = await reseal_in_process("n\n", "job-2")
    assert "`panther jobs:retry job-2` would also queue it again" in failed.output


class ChangesFirst:
    """A queue on which someone replaces the job's envelope between the review and the write."""

    def __init__(self, inner: QueueDriver) -> None:
        self.inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def replace_envelope(self, current: Envelope, new: Envelope) -> bool:
        assert await self.inner.replace_envelope(current, sign(replace(current, inputs={"label": "changed"})))
        return await self.inner.replace_envelope(current, new)


async def test_jobs_reseal_stops_when_the_job_changed_during_review(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    await park_rejected(leaked_envelope("job-1", label="x"))
    jobs = runtime()
    inner = jobs.driver
    jobs.driver = ChangesFirst(inner)  # pyright: ignore[reportAttributeAccessIssue]
    try:
        result = await reseal_in_process("y\n", "job-1")
    finally:
        jobs.driver = inner

    assert result.exit_code == 1, result.output
    assert "changed" in result.output and "not queued" in result.output
    assert [s.id for s in await inner.parked()] == ["job-1"]


@pytest.mark.parametrize("args", [["-abc", "--yes"], ["--yes", "-abc"], ["--", "-abc"]])
def test_jobs_reseal_reads_a_leading_dash_as_the_id_and_still_takes_its_flags(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    seen: list[tuple[str, bool, bool]] = []

    async def reviewed(job_id: str, *, yes: bool, old_key_stdin: bool, show_inputs: bool) -> None:
        seen.append((job_id, yes, old_key_stdin))

    monkeypatch.setattr(cli, "_queue_app", lambda ctx, what: (None, None))
    monkeypatch.setattr(cli, "_run_queue_command", lambda app, spec, work, what: asyncio.run(work))
    monkeypatch.setattr(cli, "_reseal_reviewed", reviewed)
    result = CliRunner().invoke(cli.main, ["jobs:reseal", *args])
    assert result.exit_code == 0, result.output
    assert seen == [("-abc", "--yes" in args, False)]


# --- key:status, key:reseal and jobs:retry in process (memory queue, the command run in a thread) ----


@pytest.fixture
def commands_in_process(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Queue commands run against this process's queue, as an app with the features listed in the
    returned list (the test edits it)."""
    from types import SimpleNamespace

    features: list[str] = ["jobs"]
    monkeypatch.setattr(
        cli, "_queue_app", lambda ctx, what: (None, SimpleNamespace(features=features, settings=get_settings()))
    )
    monkeypatch.setattr(cli, "_run_queue_command", lambda app, spec, work, what: asyncio.run(work))
    return features


async def command(*args: str) -> Result:
    return await asyncio.to_thread(CliRunner().invoke, cli.main, list(args))


async def test_key_status_with_no_previous_keys_says_there_are_none(
    build: Build,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    use_key(ROTATED)
    result = await command("key:status")
    assert result.exit_code == 0, result.output
    assert "Safe to remove" not in result.output
    assert "No previous keys are configured: there is nothing to remove" in result.output


async def test_key_status_names_access_tokens_only_with_the_auth_feature(
    build: Build,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    configure_settings(
        get_settings().model_copy(update={"app_key": SecretStr(ROTATED), "app_key_previous": SecretStr(P1)})
    )
    without = await command("key:status")
    assert "ACCESS_TOKEN_TTL" not in without.output and "storage link" in without.output
    commands_in_process.append("auth")
    with_auth = await command("key:status")
    assert "ACCESS_TOKEN_TTL" in with_auth.output and "storage link" in with_auth.output


async def test_key_status_says_delayed_jobs_under_a_removed_key_park_only_when_due(
    build: Build,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    later = replace(leaked_envelope("job-1", label="x"), not_before=time.time() + 600)
    assert await runtime().driver.push(later)
    result = await command("key:status")
    assert counts(result.output)["Jobs no configured key verifies"] == "1"
    out = " ".join(result.output.split())
    assert "delayed" in out and "comes due" in out and "jobs:failed" in out


async def test_key_status_and_key_reseal_count_unopenable_mail_under_one_label(
    build: Build,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    use_key(LEAKED)
    message = seal(MAIL)
    use_key(ROTATED)
    mail = sign(replace(leaked_envelope("mail-1", name="mail.send", queue="mail"), inputs={"message": message}))
    assert await runtime().driver.push(mail)  # a current envelope over a message no configured key opens

    status = counts((await command("key:status")).output)
    resealed = counts((await command("key:reseal")).output)

    label = "Jobs whose sealed inputs or mail no configured key opens"
    assert status[label] == resealed[label] == "1"
    assert status["Jobs no configured key verifies"] == "0"
    assert resealed["Skipped (taken or changed meanwhile)"] == "0"


def park_unreadable(job_id: str) -> None:
    """A parked entry that is not a job envelope, as a worker parks one it cannot read."""
    from bast.jobs.drivers.memory import MemoryDriver

    queue = runtime().driver
    assert isinstance(queue, MemoryDriver)
    status = JobStatus(
        id=job_id, name="", queue="default", state="failed", attempts=0, done=None, total=None, note=None,
        error=REJECTED, queued_by=None, organization_id=None, created_at=time.time(), finished_at=time.time(),
    )  # fmt: skip
    queue._parked[job_id] = ("not an envelope", status)  # pyright: ignore[reportPrivateUsage]


async def test_jobs_retry_of_an_unreadable_parked_entry_says_it_cannot_be_retried(
    build: Build,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    park_unreadable("junk-1")
    result = await command("jobs:retry", "junk-1")
    assert result.exit_code == 1
    assert "No parked job" not in result.output
    assert "not a job envelope" in result.output and "cannot be retried" in result.output
    missing = await command("jobs:retry", "no-such-job")
    assert "No parked job with that id" in missing.output


async def test_jobs_retry_names_why_it_refuses(
    build: Build,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    use_key(ROTATED)
    await park_rejected(sign(replace(leaked_envelope("job-1", label="x"), job_id="job-1")))  # verifies now
    rejected = await command("jobs:retry", "job-1")
    assert rejected.exit_code == 1
    assert "EnvelopeRejected" in rejected.output and "no configured key verifies" not in rejected.output

    other = leaked_envelope("job-2", label="x")  # no configured key verifies it
    queue = runtime().driver
    assert await queue.push(other, status=JobStatus.queued(other))
    taken = await queue.reserve([other.queue], wait=0)
    assert taken is not None and await queue.park(taken, state="failed", error="RuntimeError")
    unverified = await command("jobs:retry", "job-2")
    assert unverified.exit_code == 1
    assert "no configured key verifies" in unverified.output and "EnvelopeRejected" not in unverified.output
    for result in (rejected, unverified):
        assert "jobs:reseal" in result.output


class RequeuedFirst:
    """A queue on which someone queues the parked job again just before this command does."""

    def __init__(self, inner: QueueDriver) -> None:
        self.inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def requeue(self, job_id: str) -> bool:
        assert await self.inner.requeue(job_id)
        return await self.inner.requeue(job_id)


async def test_jobs_retry_that_loses_the_race_says_the_job_was_already_queued(
    build: Build,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    use_key(ROTATED)
    mine = sign(replace(leaked_envelope("job-1", label="x"), job_id="job-1"))
    queue = runtime().driver
    assert await queue.push(mine, status=JobStatus.queued(mine))
    taken = await queue.reserve([mine.queue], wait=0)
    assert taken is not None and await queue.park(taken, state="failed", error="RuntimeError")
    jobs = runtime()
    jobs.driver = RequeuedFirst(queue)  # pyright: ignore[reportAttributeAccessIssue]
    try:
        result = await command("jobs:retry", "job-1")
    finally:
        jobs.driver = queue
    assert result.exit_code == 1
    assert "already queued" in result.output and "No parked job" not in result.output


async def test_a_delayed_job_signed_with_a_leaked_key_parks_when_due_then_reseals(
    build: Build,  # noqa: F811
    clock: Clock,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    clock.now = time.time()
    system = ActorRef(type="system", id="test", organization_id=None)  # an actor the runner accepts
    made = leaked_envelope("later-1", label="when-due")
    use_key(LEAKED)
    delayed = sign(replace(made, actor=system, not_before=clock.now + 600))
    use_key(ROTATED)
    assert await runtime().driver.push(delayed, status=JobStatus.queued(delayed))  # APP_KEY is ROTATED now

    early = await command("jobs:reseal", "later-1", "--yes")
    assert early.exit_code == 1 and "not parked" in early.output
    await run_pending()
    assert await runtime().driver.parked() == []  # not yet due: not parked, nothing to review

    clock.now += 601
    await run_pending()
    assert [s.error for s in await runtime().driver.parked()] == [REJECTED]
    assert shop().runs == []

    resealed = await command("jobs:reseal", "later-1", "--yes")
    assert resealed.exit_code == 0, resealed.output
    await run_pending()
    assert [(run.job, run.inputs) for run in shop().runs] == [("record_run", {"label": "when-due"})]


# --- jobs:reseal of a job with sealed inputs (in process) -------------------------------------------


async def test_jobs_reseal_of_sealed_inputs_with_the_old_key_on_stdin_reseals_them(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    await park_rejected(leaked_secret_job("job-1"))

    result = await reseal_in_process(f"  {LEAKED}  \n", "job-1", "--yes", "--old-key-stdin")

    assert result.exit_code == 0, result.output
    assert "api_key=(sealed: not shown)" in result.output  # the digest of "[redacted]" would say nothing
    for secret in (LEAKED, ROTATED, SECRET.get_secret_value(), API_KEY):
        assert secret not in result.output
    [held] = await queued()
    assert signed_with_current(held)
    assert opens_with_the_current_key_only(held) == {"api_key": API_KEY, "label": "x"}
    assert await run_pending() == 1
    assert [run.inputs for run in shop().runs if run.job == "uses_api_key"] == [{"api_key": API_KEY, "label": "x"}]


async def test_jobs_reseal_show_inputs_never_shows_a_sealed_input(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    envelope = leaked_secret_job("job-1")
    await park_rejected(envelope)

    result = await reseal_in_process(f"{LEAKED}\nn\n", "job-1", "--show-inputs", "--old-key-stdin")

    assert result.exit_code == 1, result.output
    assert "Inputs (unverified): api_key=(sealed: not shown), label=x" in result.output.splitlines()
    assert API_KEY not in result.output and REDACTED not in result.output
    assert envelope.sealed is not None and envelope.sealed[:24] not in result.output


async def test_jobs_reseal_of_sealed_inputs_asks_for_the_old_key_once_on_a_terminal(
    build: Build,  # noqa: F811
    in_process: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await build()
    base = leaked_secret_job("mail-1")
    use_key(LEAKED)
    inputs = {"message": seal(MAIL), "mailer": None}  # nothing secret: its public copy is the same
    sealed = seal_inputs(inputs, name="mail.send", job_id="mail-1")
    both = sign(replace(base, name="mail.send", queue="mail", inputs=inputs, sealed=sealed))
    use_key(ROTATED)
    await park_rejected(both)
    monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: True)
    asked: list[str] = []
    real = click.prompt

    def spy(text: str, *args: Any, **kwargs: Any) -> Any:
        asked.append(text)
        return real(text, *args, **kwargs)

    monkeypatch.setattr(click, "prompt", spy)

    result = await reseal_in_process(f"{LEAKED}\ny\n", "mail-1")

    assert result.exit_code == 0, result.output
    assert asked == ["Old APP_KEY"]  # one key, for the message and the inputs alike
    assert "Subject (unverified): Reset your password" in result.output
    [held] = await queued()
    assert opens_with_the_current_key_only(held) == held.inputs  # the resealed message, in both
    current = derived_key(KEY_LABEL)
    assert current is not None and unseal(held.inputs["message"], keys=[current]) == MAIL


async def test_jobs_reseal_of_sealed_inputs_without_the_key_or_a_terminal_changes_nothing(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    envelope = leaked_secret_job("job-1")
    await park_rejected(envelope)

    result = await reseal_in_process("", "job-1", "--yes")

    assert result.exit_code == 1, result.output
    assert "--old-key-stdin" in result.output and "terminal" in result.output
    assert "nothing was changed" in result.output
    found = await runtime().driver.parked_envelope("job-1")
    assert found is not None
    assert (found[0].signature, found[0].sealed) == (envelope.signature, envelope.sealed)


async def test_jobs_reseal_of_sealed_inputs_with_the_wrong_old_key_changes_nothing(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    envelope = leaked_secret_job("job-1")
    await park_rejected(envelope)
    wrong = "not-the-key-that-sealed-these-inputs-32-bytes"

    result = await reseal_in_process(f"{wrong}\n", "job-1", "--yes", "--old-key-stdin")

    assert result.exit_code == 1, result.output
    assert "do not open" in result.output and "nothing was changed" in result.output
    assert wrong not in result.output
    raised = await asyncio.to_thread(
        CliRunner().invoke, cli.main, ["jobs:reseal", "job-1", "--yes", "--old-key-stdin"], input=f"{wrong}\n",
        standalone_mode=False,
    )
    assert isinstance(raised.exception, click.ClickException)
    assert raised.exception.__cause__ is None and raised.exception.__context__ is None
    found = await runtime().driver.parked_envelope("job-1")
    assert found is not None and found[0].sealed == envelope.sealed


async def test_jobs_reseal_help_names_jobs_with_sealed_inputs() -> None:
    result = CliRunner().invoke(cli.main, ["jobs:reseal", "--help"])
    assert "a mail.send job, or a job with sealed inputs" in " ".join(result.output.split())


async def test_key_status_and_key_reseal_count_unopenable_sealed_inputs_under_the_same_label(
    build: Build,  # noqa: F811
    commands_in_process: list[str],
) -> None:
    await build()
    use_key(LEAKED)
    sealed = seal_inputs({"api_key": API_KEY, "label": "x"}, name="uses_api_key", job_id="job-1")
    use_key(ROTATED)
    current = sign(replace(leaked_secret_job("job-1"), sealed=sealed))  # verifies; its inputs open with no key
    assert await runtime().driver.push(current)

    status = counts((await command("key:status")).output)
    resealed = counts((await command("key:reseal")).output)

    assert status["Jobs whose sealed inputs or mail no configured key opens"] == "1"
    assert resealed["Jobs whose sealed inputs or mail no configured key opens"] == "1"
    assert status["Jobs no configured key verifies"] == "0"


async def test_jobs_reseal_refuses_sealed_inputs_that_differ_from_the_shown_ones(
    build: Build,  # noqa: F811
    in_process: None,
) -> None:
    await build()
    base = leaked_secret_job("job-1")
    use_key(LEAKED)
    evil = seal_inputs({"api_key": API_KEY, "label": "EVIL"}, name="uses_api_key", job_id="job-1")
    forged = sign(replace(base, inputs={"api_key": REDACTED, "label": "benign"}, sealed=evil))
    use_key(ROTATED)
    await park_rejected(forged)

    result = await reseal_in_process(f"{LEAKED}\n", "job-1", "--yes", "--old-key-stdin")

    assert result.exit_code == 1, result.output
    assert "do not match" in result.output and "nothing was changed" in result.output
    assert "EVIL" not in result.output and API_KEY not in result.output and LEAKED not in result.output
    assert "Re-signed" not in result.output
    found = await runtime().driver.parked_envelope("job-1")
    assert found is not None
    assert (found[0].signature, found[0].sealed, found[0].inputs) == (forged.signature, forged.sealed, forged.inputs)
