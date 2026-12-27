"""The `policies/team.py` of docs/policies.md ("Replacing Bast's own policies") registers and answers as the page says."""

import re
from pathlib import Path

import bast.auth  # noqa: F401  # registers the defaults the example replaces
from bast import Actor
from bast.errors import PolicyDenied
from bast.organizations import Membership
from bast.policies import check

PAGE = Path(__file__).resolve().parents[2] / "docs" / "policies.md"

OWNER, ADMIN, LEAD, MEMBER = (
    Actor("user", str(n), frozenset({role})) for n, role in enumerate(("owner", "admin", "team_lead", "member"), start=1)
)


async def _allowed(name: str, actor: Actor, record: object | None = None) -> bool:
    try:
        await check(name, actor, record)
    except PolicyDenied:
        return False
    return True


async def test_the_team_lead_example_does_what_the_page_says() -> None:
    assert not await _allowed("members.invite", LEAD)  # Bast's own rule, until the example replaces it
    found = re.search(r'```python title="policies/team.py"\n(.*?)```', PAGE.read_text(encoding="utf-8"), re.DOTALL)
    assert found is not None
    exec(compile(found.group(1), "policies/team.py", "exec"), {"__name__": "policies.team"})

    for name in ("members.invite", "members.manage"):
        assert [await _allowed(name, actor) for actor in (OWNER, ADMIN, LEAD, MEMBER)] == [True, True, True, False]
    people = {role: Membership(user_id=9, organization_id=1, role=role) for role in ("member", "team_lead", "admin")}
    for role, person in people.items():
        for actor, expected in ((OWNER, True), (ADMIN, True), (LEAD, role == "member"), (MEMBER, False)):
            assert await _allowed("roles.grant", actor, role) is expected
            assert await _allowed("members.act_on", actor, person) is expected
