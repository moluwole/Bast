"""Every built-in action that sets a password checks the installed policy (`check_new_password`) before it writes or
spends anything: Register, ResetPassword, ChangePassword and AcceptInvitation's new account."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from bast.actions import Action, spec_for
from bast.audit import AuditEntry
from bast.auth import (
    ChangePassword,
    CommonPassword,
    MaximumLength,
    MinimumLength,
    NumericPassword,
    PasswordReset,
    Register,
    RequestPasswordReset,
    ResetPassword,
    User,
    UserAttributeSimilarity,
    decode_access_token,
    hash_token,
    verify_password,
)
from bast._context import ANONYMOUS, Actor, context, system
from bast.database import Database
from bast.errors import InvalidInput
from bast.hooks import get_hooks
from bast.mcp.tools import ToolJsonSchema
from bast.organizations import AcceptInvitation, InviteMember
from bast.pipeline import run_action
from tests.auth.test_auth_actions import outbox, token_in

SYSTEM = system("test")
PASSWORD = "correct horse battery staple"
POLICY = "The password does not meet the password policy"


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(*rules: object) -> None:
        monkeypatch.setattr(get_hooks(), "password_policy", tuple(rules))

    return install


async def run(action: type[Action], payload: dict[str, Any], *, actor: Actor = ANONYMOUS, org: int | None = None) -> Any:
    return await run_action(spec_for(action), payload, actor=actor, organization_id=org, via="internal")


def owner(user_id: int) -> Actor:
    return Actor(type="user", id=str(user_id), roles=frozenset({"owner"}))


async def register(email: str = "owner@example.com", password: str = PASSWORD, name: str = "Owner") -> dict[str, Any]:
    return await run(Register, {"email": email, "password": password, "name": name, "organization_name": "Acme"})


async def users() -> list[str]:
    async with context(actor=SYSTEM, org=None):
        return [user.email for user in await User.with_deleted().get()]


async def password_hash(email: str) -> str:
    async with context(actor=SYSTEM, org=None):
        return (await User.where(email=email).first_or_fail()).password_hash


async def test_register_refuses_a_short_password_under_the_default_and_writes_nothing(database: Database) -> None:
    with pytest.raises(InvalidInput) as refused:
        await register(password="x" * 11)
    assert (refused.value.message, refused.value.details) == (POLICY, {"password": [{"code": "password_too_short", "message": "Must be at least 12 characters"}]})
    assert await users() == []
    await register(password="x" * 12)


async def test_register_applies_the_apps_rules(database: Database, policy: Any) -> None:
    policy(NumericPassword(), MinimumLength(8))
    with pytest.raises(InvalidInput) as refused:
        await register(password="1234")
    assert refused.value.details == {"password": [{"code": "password_entirely_numeric", "message": "Must not be entirely numeric"}, {"code": "password_too_short", "message": "Must be at least 8 characters"}]}
    await register(password="abcd1234")


async def test_register_refuses_a_common_or_too_long_password_under_the_apps_rules(database: Database, policy: Any) -> None:
    policy(CommonPassword(), MaximumLength(10))
    with pytest.raises(InvalidInput) as refused:
        await register(password="password123")
    assert refused.value.details == {"password": [{"code": "password_too_common", "message": "Too common"}, {"code": "password_too_long", "message": "Must be at most 10 characters"}]}
    assert await users() == []


async def test_register_checks_similarity_against_the_inputs(database: Database, policy: Any) -> None:
    policy(UserAttributeSimilarity())
    with pytest.raises(InvalidInput) as refused:
        await register(email="ada.lovelace@example.com", password="lovelace1234", name="Ada")
    assert refused.value.details == {"password": [{"code": "password_too_similar", "message": "Too similar to the email"}]}


async def test_the_policy_runs_before_the_taken_address_check(database: Database) -> None:
    await register()
    with pytest.raises(InvalidInput) as refused:
        await register(password="short")
    assert refused.value.details == {"password": [{"code": "password_too_short", "message": "Must be at least 12 characters"}]}


async def _reset_token() -> str:
    await register()
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    return token_in(outbox()[-1].text or "")


async def test_reset_refuses_a_weak_password_and_leaves_the_token_unspent(database: Database, policy: Any) -> None:
    token = await _reset_token()
    policy(UserAttributeSimilarity(), MinimumLength(12))
    with pytest.raises(InvalidInput) as refused:
        await run(ResetPassword, {"token": token, "password": "owner"})
    assert refused.value.details == {"password": [{"code": "password_too_similar", "message": "Too similar to the email"}, {"code": "password_too_short", "message": "Must be at least 12 characters"}]}
    async with context(actor=SYSTEM, org=None):
        assert (await PasswordReset.where(token_hash=hash_token(token)).first_or_fail()).used_at is None
    assert await run(ResetPassword, {"token": token, "password": "an entirely new passphrase"}) == {"ok": True}


async def test_reset_with_a_bad_token_answers_the_token_first(database: Database) -> None:
    with pytest.raises(InvalidInput) as refused:
        await run(ResetPassword, {"token": "bogus", "password": "short"})
    assert refused.value.details == {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]}


async def test_change_password_checks_the_policy_before_the_current_password(database: Database) -> None:
    user_id = decode_access_token((await register())["access_token"])
    before = await password_hash("owner@example.com")
    with pytest.raises(InvalidInput) as refused:
        await run(ChangePassword, {"current_password": "wrong password", "new_password": "short"}, actor=owner(user_id))
    assert refused.value.details == {"new_password": [{"code": "password_too_short", "message": "Must be at least 12 characters"}]}
    assert await password_hash("owner@example.com") == before


async def test_change_password_checks_similarity_against_the_account(database: Database, policy: Any) -> None:
    user_id = decode_access_token((await register(name="Grace Hopper"))["access_token"])
    policy(UserAttributeSimilarity())
    with pytest.raises(InvalidInput) as refused:
        await run(ChangePassword, {"current_password": PASSWORD, "new_password": "grace hopper"}, actor=owner(user_id))
    assert refused.value.details == {"new_password": [{"code": "password_too_similar", "message": "Too similar to the name"}]}
    assert verify_password(PASSWORD, await password_hash("owner@example.com"))


async def test_accepting_an_invitation_checks_the_new_accounts_password(database: Database, policy: Any) -> None:
    result = await register()
    owner_id, org_id = decode_access_token(result["access_token"]), result["organization_id"]
    await run(InviteMember, {"email": "new@example.com", "role": "member"}, actor=owner(owner_id), org=org_id)
    token = token_in(outbox()[-1].text or "")
    policy(NumericPassword(), UserAttributeSimilarity())
    with pytest.raises(InvalidInput) as refused:
        await run(AcceptInvitation, {"token": token, "password": "123456789012", "name": "New"})
    assert refused.value.details == {"password": [{"code": "password_entirely_numeric", "message": "Must not be entirely numeric"}]}
    with pytest.raises(InvalidInput) as similar:
        await run(AcceptInvitation, {"token": token, "password": "new example", "name": "Someone"})
    assert similar.value.details == {"password": [{"code": "password_too_similar", "message": "Too similar to the email"}]}
    assert await users() == ["owner@example.com"]
    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})


@pytest.mark.parametrize(
    ("action", "field"),
    [(Register, "password"), (ResetPassword, "password"), (ChangePassword, "new_password")],
)
def test_the_input_schemas_no_longer_carry_the_minimum(action: type[Action], field: str) -> None:
    schema = spec_for(action).input_model.model_json_schema()
    assert schema["properties"][field] == {"maxLength": 1024, "minLength": 1, "title": schema["properties"][field]["title"], "type": "string"}


@pytest.mark.parametrize("action", [Register, ResetPassword, ChangePassword, AcceptInvitation])
def test_the_mcp_tool_schemas_no_longer_carry_the_minimum(action: type[Action]) -> None:
    schema = spec_for(action).input_model.model_json_schema(schema_generator=ToolJsonSchema)
    text = json.dumps(schema)
    assert '"minLength": 12' not in text and '"maxLength": 1024' in text


async def test_reset_with_a_used_or_expired_token_answers_the_token_first(database: Database) -> None:
    token = await _reset_token()
    async with context(actor=SYSTEM, org=None):
        reset = await PasswordReset.where(token_hash=hash_token(token)).first_or_fail()
        reset.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await reset.save()
    with pytest.raises(InvalidInput) as expired:
        await run(ResetPassword, {"token": token, "password": "short"})
    assert expired.value.details == {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]}


async def test_a_refused_password_is_not_in_the_audit_log(database: Database) -> None:
    secret = "tiny-secret"
    with pytest.raises(InvalidInput):
        await register(password=secret)
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where().get()
    refused = [entry for entry in entries if entry.action == "register" and entry.outcome == "failed"]
    assert refused and all(secret not in repr((entry.inputs, entry.error)) for entry in entries)
