"""The sign-in lockout (design 17tnw2buww3, 4.1): `LOGIN_LOCKOUT_ATTEMPTS` password checks per subject in
`LOGIN_LOCKOUT_WINDOW`, counted before the check and for unknown addresses too; past them the subject is refused
with `login_locked` (429, a `RateLimited`, `Retry-After`) for `LOGIN_LOCKOUT_DURATION`, before its password is
looked at. A success forgets the count once its action commits; `ResetPassword` lifts the lock. Every password
check counts against the same subject: `Login` on every door, the cookie sign-in, `AcceptInvitation`'s proof,
`ChangePassword`, `ChangeEmail` and `check_password`. `LOGIN_LOCKOUT_BY=email_and_address` (the default) counts per
email and address, with an email-only ceiling of four times the attempts; `email`, per email."""

import hashlib
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from bast import Bast
from bast._context import context, system
from bast.actions import _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth import User, check_password
from bast.auth.lockout import LoginLocked, charge, subject_locks
from bast.database import engine as bast_db
from bast.errors import ConfigurationError, RateLimitUnavailable
from bast.rate_limits.store import StoreUnavailable
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import Via
from tests.auth.test_auth_actions import outbox, token_in

FEATURES = ("database", "auth", "audit", "organizations", "mail", "mcp", "realtime", "rate_limits")
DOORS: tuple[Via, ...] = ("rest", "graphql", "websocket", "internal")  # login is no MCP tool
SYSTEM = system("test")
PASSWORD = "a-long-password-1"
WRONG = "not-the-password-1"
KEY = SecretStr("lockout-test-app-key-of-at-least-32-bytes")


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


@asynccontextmanager
async def _running(
    settings: Settings, tmp_path: Path, features: tuple[str, ...] = FEATURES, **updates: Any
) -> AsyncGenerator[TestClient]:
    configured = settings.model_copy(
        update={
            "database_url": test_database_url(tmp_path), "mail_mailer": "memory", "rate_limit_store": "memory",
            "realtime_broker": "memory", "app_key": KEY, "login_lockout_attempts": 3, **updates,
        }
    )  # fmt: skip
    app = Bast(modules=[], features=features, settings=configured)
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


async def _login(client: TestClient, email: str, password: str, via: Via = "rest") -> Any:
    return await client.anonymous().call("login", {"email": email, "password": password}, via=via)


async def _user(client: TestClient, email: str = "ada@example.test") -> User:
    return await client.users.create(email=email, password=PASSWORD)


# --- start-up -----------------------------------------------------------------------------------------------------


def test_the_lockout_needs_rate_limits(settings: Settings, tmp_path: Path) -> None:
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "login_lockout_attempts": 3}
    )
    with pytest.raises(ConfigurationError, match="LOGIN_LOCKOUT_ATTEMPTS needs the 'rate_limits' feature"):
        Bast(modules=[], features=("database", "auth"), settings=configured)


def test_the_defaults(settings: Settings) -> None:
    fresh = Settings()
    assert (fresh.login_lockout_attempts, fresh.login_lockout_window, fresh.login_lockout_duration) == (0, 900, 900)
    assert fresh.login_lockout_by == "email_and_address"
    del settings


# --- the subjects -------------------------------------------------------------------------------------------------


async def test_subjects_are_hmac_digests_and_never_hold_the_address(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path):
        locks = subject_locks("Ada@Example.test ", "198.51.100.7")
        assert [lock.attempts for lock in locks] == [3, 12]  # the pair, then the email-only ceiling
        assert all(lock.window == 900 and lock.duration == 900 for lock in locks)
        for lock in locks:
            assert "ada" not in lock.key.lower() and "198.51" not in lock.key
        # One subject however the email is spelled; an unkeyed digest of it is not the key.
        assert subject_locks("ada@example.test", "198.51.100.7") == locks
        plain = hashlib.sha256(b"ada@example.test").hexdigest()
        assert all(plain[:32] not in lock.key for lock in locks)
        assert subject_locks("ada@example.test", "198.51.100.8")[0] != locks[0]
        assert subject_locks("ada@example.test", "198.51.100.8")[1] == locks[1]


async def test_keyed_by_email_alone(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path, login_lockout_by="email"):
        locks = subject_locks("ada@example.test", "198.51.100.7")
        assert [lock.attempts for lock in locks] == [3]
        assert subject_locks("ada@example.test", "198.51.100.8") == locks


async def test_a_stranger_at_one_address_locks_only_that_address(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path):
        for _ in range(3):
            await charge("ada@example.test", "198.51.100.7")
        with pytest.raises(LoginLocked):
            await charge("ada@example.test", "198.51.100.7")
        await charge("ada@example.test", "203.0.113.1")  # the owner, elsewhere


async def test_the_email_ceiling_locks_every_address(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path, login_lockout_attempts=1):
        for index in range(4):  # one each from four addresses: the ceiling is 4
            await charge("ada@example.test", f"198.51.100.{index}")
        with pytest.raises(LoginLocked):
            await charge("ada@example.test", "203.0.113.1")


# --- Login on every door ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("via", DOORS)
async def test_past_the_attempts_login_is_locked_even_with_the_password(
    settings: Settings, tmp_path: Path, fresh_process: None, via: Via
) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        for _ in range(3):
            (await _login(client, user.email, WRONG, via)).assert_error("unauthenticated")
        locked = await _login(client, user.email, PASSWORD, via)
        locked.assert_error("login_locked")


async def test_the_locked_answer(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        for _ in range(3):
            await _login(client, user.email, WRONG)
        locked = await _login(client, user.email, WRONG)
        assert (locked.status, locked.error) == (429, "login_locked")
        assert locked.raw is not None
        assert 1 <= int(locked.raw.headers["retry-after"]) <= 900
        assert locked.details == {"retry_after": int(locked.raw.headers["retry-after"])}


async def test_an_unknown_address_is_counted_and_locked_alike(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        answers: list[tuple[int, str | None, str | None, Any]] = []
        for email in (user.email, "nobody@example.test"):
            for _ in range(3):
                await _login(client, email, WRONG)
            locked = await _login(client, email, WRONG)
            answers.append((locked.status, locked.error, locked.message, locked.details))
        assert answers[0] == answers[1]


async def test_a_success_forgets_the_count(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        for _ in range(2):
            await _login(client, user.email, WRONG)
        (await _login(client, user.email, PASSWORD)).ok()
        # Unforgotten, the count would be 3 and the next attempt would lock (the built-in email limit allows 5 calls).
        for _ in range(2):
            (await _login(client, user.email, WRONG)).assert_error("unauthenticated")


async def test_spellings_of_one_email_share_a_count(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        for email in ("ADA@example.test", " ada@Example.test", "ada@example.test "):
            await _login(client, email, WRONG)
        (await _login(client, user.email, PASSWORD)).assert_error("login_locked")


async def test_off_by_default(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path, login_lockout_attempts=0) as client:
        user = await _user(client)
        for _ in range(4):
            await _login(client, user.email, WRONG)
        (await _login(client, user.email, PASSWORD)).ok()


async def test_a_store_outage_fails_closed_whatever_rate_limit_fail_says(
    settings: Settings, tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running(settings, tmp_path, rate_limit_fail="open") as client:
        user = await _user(client)
        from bast.hooks import get_hooks

        limiter = get_hooks().rate_limiter
        assert limiter is not None

        async def down(*_: Any, **__: Any) -> float:
            raise StoreUnavailable("down")

        monkeypatch.setattr(limiter.store, "lock_attempt", down)
        (await _login(client, user.email, PASSWORD)).assert_error("busy")
        with pytest.raises(RateLimitUnavailable):
            await charge(user.email, None)


# --- every other password check -----------------------------------------------------------------------------------


async def test_change_password_counts_against_the_same_subject(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        me = client.as_user(user)
        for _ in range(3):
            changed = await me.call("change_password", {"current_password": WRONG, "new_password": "another-password-2"})
            changed.assert_error("validation_error")
        (await _login(client, user.email, PASSWORD)).assert_error("login_locked")
        refused = await me.call("change_password", {"current_password": PASSWORD, "new_password": "another-password-2"})
        refused.assert_error("login_locked")


async def test_change_email_counts_against_the_same_subject(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        me = client.as_user(user)
        for _ in range(3):
            changed = await me.call("change_email", {"password": WRONG, "new_email": "new@example.test"})
            changed.assert_error("validation_error")
        (await _login(client, user.email, PASSWORD)).assert_error("login_locked")


async def test_accepting_an_invitation_with_a_password_counts(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    async with _running(settings, tmp_path) as client:
        org = await client.orgs.create("Acme")
        owner = await client.users.create(email="owner@example.test", org=org, role="owner")
        user = await _user(client)
        (await client.as_user(owner, org).call("invite_member", {"email": user.email, "role": "member"})).ok()
        token = token_in(outbox()[-1].text or "")
        for _ in range(3):
            accepted = await client.anonymous().call("accept_invitation", {"token": token, "password": WRONG})
            accepted.assert_error("validation_error")
        accepted = await client.anonymous().call("accept_invitation", {"token": token, "password": PASSWORD})
        accepted.assert_error("login_locked")


async def test_accepting_an_invitation_forgets_the_count(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        org = await client.orgs.create("Acme")
        owner = await client.users.create(email="owner@example.test", org=org, role="owner")
        user = await _user(client)
        (await client.as_user(owner, org).call("invite_member", {"email": user.email, "role": "member"})).ok()
        token = token_in(outbox()[-1].text or "")
        for _ in range(2):
            wrong = await client.anonymous().call("accept_invitation", {"token": token, "password": WRONG})
            wrong.assert_error("validation_error")
        (await client.anonymous().call("accept_invitation", {"token": token, "password": PASSWORD})).ok()
        for _ in range(3):  # the count starts again
            (await _login(client, user.email, WRONG)).assert_error("unauthenticated")


async def test_check_password_counts_and_a_success_forgets(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    # By email alone: the context below has no client address, the logins have the test client's.
    async with _running(settings, tmp_path, login_lockout_by="email") as client:
        user = await _user(client)
        async with context(actor=SYSTEM, org=None) as ctx:
            assert not await check_password(ctx, user, WRONG)
            assert not await check_password(ctx, user, WRONG)
            assert await check_password(ctx, user, PASSWORD)
        for _ in range(3):  # the success committed, so the count starts again
            (await _login(client, user.email, WRONG)).assert_error("unauthenticated")
        (await _login(client, user.email, PASSWORD)).assert_error("login_locked")


async def test_a_password_reset_lifts_the_lock(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        for _ in range(4):
            await _login(client, user.email, WRONG)
        (await client.anonymous().call("request_password_reset", {"email": user.email})).ok()
        token = token_in(outbox()[-1].text or "")
        reset = await client.anonymous().call("reset_password", {"token": token, "password": "brand-new-password-3"})
        reset.ok()
        (await _login(client, user.email, "brand-new-password-3")).ok()


async def test_a_failed_reset_keeps_the_lock(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        user = await _user(client)
        for _ in range(4):
            await _login(client, user.email, WRONG)
        reset = await client.anonymous().call("reset_password", {"token": "x" * 43, "password": "brand-new-password-3"})
        reset.assert_error("validation_error")
        (await _login(client, user.email, PASSWORD)).assert_error("login_locked")

