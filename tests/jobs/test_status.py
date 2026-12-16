"""`job_status`: a job's stored status over REST and GraphQL, to whoever may see it, and one
identical 404 for everyone else (a stranger learns nothing about which ids exist)."""

from dataclasses import dataclass, replace

import json

import httpx
import pytest

from bast._context import Actor, context
from bast.actions import registry
from bast.auth import User, hash_password, issue_access_token
from bast.errors import NotFound
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.runtime import runtime
from bast.organizations import Membership, Organization
from bast.pipeline import run_action
from tests.jobs.conftest import SYSTEM, Build, both_drivers, make_user, shop

ORGS = ("database", "auth", "organizations", "audit", "jobs")
NO_AUTH = ("database", "audit", "jobs")
FIELDS = {"id", "name", "state", "attempts", "done", "total", "note", "error", "created_at", "finished_at"}
# REST's keys, as aliases: the answer compares with the REST body as it is
GRAPHQL = "query ($id: String!) { jobStatus(jobId: $id) { id name state attempts done total note error created_at: createdAt finished_at: finishedAt } }"


@dataclass
class Tenants:
    org_a: int
    org_b: int
    owner_a: Actor
    editor_a: Actor
    owner_b: Actor


async def member(email: str, org: int, role: str) -> Actor:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password("correct horse"), name="Someone")
        await user.save()
        await Membership(user_id=user.id, organization_id=org, role=role).save()
    return Actor(type="user", id=str(user.id), roles=frozenset({role}))


async def tenants() -> Tenants:
    async with context(actor=SYSTEM, org=None):
        a, b = Organization(name="A", slug="a"), Organization(name="B", slug="b")
        await a.save()
        await b.save()
    return Tenants(
        a.id, b.id, await member("oa@x.io", a.id, "owner"), await member("ea@x.io", a.id, "editor"),
        await member("ob@x.io", b.id, "owner"),
    )  # fmt: skip


def headers(actor: Actor | None, org: int | None = None) -> dict[str, str]:
    result: dict[str, str] = {}
    if actor is not None:
        result["Authorization"] = f"Bearer {issue_access_token(int(actor.id or 0))}"
    if org is not None:
        result["X-Organization"] = str(org)
    return result


async def dispatch_as(actor: Actor, org: int | None) -> str:
    async with context(actor=actor, org=org):
        return await shop().ImportRows.dispatch()


async def get(app: object, job_id: str, who: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:  # pyright: ignore[reportArgumentType]
        return await client.post("/api/jobs/status", json={"job_id": job_id}, headers=who)


async def gql(app: object, job_id: str, who: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:  # pyright: ignore[reportArgumentType]
        return await client.post("/graphql", json={"query": GRAPHQL, "variables": {"id": job_id}}, headers=who)


async def show_progress(job_id: str) -> None:
    driver = runtime().driver
    status = await driver.get_status(job_id)
    assert status is not None
    await driver.set_status(replace(status, state="running", attempts=1, done=4000, total=20000, note="rows"))


def test_the_action_is_declared_as_specified() -> None:
    from bast.jobs.actions import JobStatusQuery  # noqa: F401

    spec = registry["job_status"]
    assert (spec.mutates, spec.requires, spec.policy, spec.internal) == (False, ("jobs",), "jobs.status", False)


@both_drivers
async def test_the_queuer_sees_progress_over_rest_and_graphql(build: Build) -> None:
    app = await build()
    ada = await make_user("ada@x.io")
    job_id = await dispatch_as(ada, None)
    await show_progress(job_id)

    response = await get(app, job_id, headers(ada))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == FIELDS  # never the inputs, the queue or who queued it
    assert (body["id"], body["name"], body["state"], body["attempts"]) == (job_id, "import_rows", "running", 1)
    assert (body["done"], body["total"], body["note"], body["error"], body["finished_at"]) == (
        4000, 20000, "rows", None, None,
    )  # fmt: skip
    assert body["created_at"]

    graphql = await gql(app, job_id, headers(ada))
    assert graphql.status_code == 200 and "errors" not in graphql.json()
    assert graphql.json()["data"]["jobStatus"] == body


@both_drivers
async def test_another_user_unknown_ids_and_unreadable_statuses_get_one_identical_404(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await build(ORGS)
    t = await tenants()
    job_id = await dispatch_as(t.owner_a, t.org_a)
    await show_progress(job_id)

    mine = await get(app, job_id, headers(t.owner_a, t.org_a))
    assert mine.status_code == 200

    refused = [
        (headers(t.editor_a, t.org_a), job_id),  # another user, same organization
        (headers(t.owner_b, t.org_b), job_id),  # another organization's owner
        (headers(None), job_id),  # nobody at all
        (headers(t.owner_a, t.org_a), "no-such-job"),  # an unknown id
    ]
    rest = [await get(app, jid, who) for who, jid in refused]
    assert {r.status_code for r in rest} == {404}
    assert len({r.content for r in rest}) == 1
    over_graphql = [await gql(app, jid, who) for who, jid in refused]
    assert {r.status_code for r in over_graphql} == {r.status_code for r in over_graphql[:1]}
    assert len({r.content for r in over_graphql}) == 1
    assert over_graphql[0].json()["data"] == {"jobStatus": None}

    async def unreadable(job_id: str) -> None:
        raise ValueError("not a job status")

    monkeypatch.setattr(runtime().driver, "get_status", unreadable)
    broken = await get(app, job_id, headers(t.owner_a, t.org_a))
    assert (broken.status_code, broken.content) == (404, rest[0].content)
    assert (await gql(app, job_id, headers(t.owner_a, t.org_a))).content == over_graphql[0].content


async def corrupt(job_id: str, **change: object) -> None:
    """Store a status of the wrong types, as an older version or a hand edit could leave."""
    queue = runtime().driver
    if isinstance(queue, MemoryDriver):
        status, expires = queue._statuses[job_id]  # pyright: ignore[reportPrivateUsage]
        queue._statuses[job_id] = (replace(status, **change), expires)  # pyright: ignore[reportPrivateUsage,reportArgumentType]
        return
    from bast.jobs.drivers.redis import RedisDriver

    assert isinstance(queue, RedisDriver)
    key = queue.job_key(job_id)
    text = await queue.redis.hget(key, "status")  # pyright: ignore[reportGeneralTypeIssues]
    await queue.redis.hset(key, "status", json.dumps({**json.loads(text), **change}))  # pyright: ignore[reportGeneralTypeIssues]


@both_drivers
async def test_a_stored_status_of_the_wrong_types_answers_the_same_404(build: Build) -> None:
    app = await build()
    ada = await make_user("ada@x.io")
    job_id = await dispatch_as(ada, None)
    unknown = await get(app, "no-such-job", headers(ada))
    unknown_graphql = await gql(app, "no-such-job", headers(ada))
    for change in ({"created_at": "yesterday"}, {"state": 7}, {"attempts": "many"}, {"finished_at": "never"}):
        await corrupt(job_id, **change)
        broken = await get(app, job_id, headers(ada))
        assert (broken.status_code, broken.content) == (404, unknown.content)
        assert (await gql(app, job_id, headers(ada))).content == unknown_graphql.content


async def test_an_overlong_id_is_not_found_without_a_lookup(build: Build) -> None:
    app = await build()
    ada = await make_user("ada@x.io")
    unknown = await get(app, "no-such-job", headers(ada))
    long = await get(app, "x" * 5000, headers(ada))
    assert (long.status_code, long.content) == (404, unknown.content)


async def test_a_queuer_without_an_id_matches_no_one(build: Build) -> None:
    await build()
    faceless = Actor(type="agent", id=None, roles=frozenset())
    job_id = await dispatch_as(faceless, None)
    with pytest.raises(NotFound):
        await run_action(registry["job_status"], {"job_id": job_id}, actor=faceless, organization_id=None, via="internal")


async def test_an_api_key_that_queued_a_job_reads_it_and_a_job_in_no_organization_stays_private(
    build: Build,
) -> None:
    from bast.auth import ApiKey, new_api_key

    app = await build(ORGS)
    t = await tenants()
    plain, prefix, secret_hash = new_api_key()
    async with context(actor=SYSTEM, org=None):
        key = ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=t.org_a)
        await key.save()
    robot = Actor(type="api_key", id=str(key.id), roles=frozenset({"agent"}))
    job_id = await dispatch_as(robot, t.org_a)
    who = {"X-API-Key": plain}
    assert (await get(app, job_id, who)).status_code == 200
    assert (await get(app, job_id, headers(t.owner_a, t.org_a))).status_code == 200  # an owner, via jobs.view
    assert (await get(app, job_id, headers(t.editor_a, t.org_a))).status_code == 404

    # A job in no organization: only its queuer (acting in none) reads it, not an owner of any.
    mine = await dispatch_as(t.owner_a, None)
    assert (await get(app, mine, headers(t.owner_a))).status_code == 200
    assert (await get(app, mine, headers(t.owner_a, t.org_a))).status_code == 404
    scheduled = await dispatch_as(SYSTEM, None)
    assert (await get(app, scheduled, headers(t.owner_a))).status_code == 404
    assert (await get(app, scheduled, headers(t.owner_a, t.org_a))).status_code == 404


async def test_an_owner_in_the_same_organization_sees_it_through_jobs_view(build: Build) -> None:
    app = await build(ORGS)
    t = await tenants()
    job_id = await dispatch_as(t.editor_a, t.org_a)  # queued by an editor

    seen = await get(app, job_id, headers(t.owner_a, t.org_a))
    assert seen.status_code == 200 and seen.json()["id"] == job_id
    assert (await gql(app, job_id, headers(t.owner_a, t.org_a))).json()["data"]["jobStatus"] == seen.json()
    other = await get(app, job_id, headers(t.owner_b, t.org_b))
    assert other.status_code == 404
    # The owner reading without naming the organization is not acting in the job's organization.
    assert (await get(app, job_id, headers(t.owner_a))).status_code == 404


async def test_a_scheduled_job_is_hidden_from_a_non_admin_member(build: Build) -> None:
    app = await build(ORGS)
    t = await tenants()
    job_id = await dispatch_as(SYSTEM, t.org_a)  # queued by the system, for organization A
    unknown = await get(app, "no-such-job", headers(t.editor_a, t.org_a))

    assert (await get(app, job_id, headers(t.owner_a, t.org_a))).status_code == 200
    hidden = await get(app, job_id, headers(t.editor_a, t.org_a))
    assert (hidden.status_code, hidden.content) == (404, unknown.content)
    assert (await get(app, job_id, headers(t.owner_b, t.org_b))).status_code == 404


async def test_a_system_caller_does_not_read_a_scheduled_job_by_matching_its_queuer(build: Build) -> None:
    await build()  # organizations off: jobs.view needs them, so only the queuer-match could allow it
    job_id = await dispatch_as(SYSTEM, None)
    with pytest.raises(NotFound):
        await run_action(registry["job_status"], {"job_id": job_id}, actor=SYSTEM, organization_id=None, via="internal")


async def test_an_anonymous_caller_does_not_match_an_anonymous_queuer_when_auth_is_on(build: Build) -> None:
    app = await build()
    job_id = await shop().ImportRows.dispatch()  # queued by the system outside any context
    assert (await get(app, job_id, {})).status_code == 404


async def test_with_organizations_off_only_the_queuer_reads_it(build: Build) -> None:
    app = await build()
    ada = await make_user("ada@x.io", roles=("owner",))
    bob = await make_user("bob@x.io", roles=("owner",))
    job_id = await dispatch_as(ada, None)
    assert (await get(app, job_id, headers(ada))).status_code == 200
    assert (await get(app, job_id, headers(bob))).status_code == 404  # an owner, but jobs.view needs organizations


async def test_without_auth_anyone_holding_the_id_can_read_it(build: Build) -> None:
    app = await build(NO_AUTH, app_key=None)
    job_id = await shop().ImportRows.dispatch()
    response = await get(app, job_id, {})
    assert response.status_code == 200 and response.json()["state"] == "queued"
    assert (await gql(app, job_id, {})).json()["data"]["jobStatus"] == response.json()
    assert (await get(app, "no-such-job", {})).status_code == 404


async def test_without_the_jobs_feature_the_action_is_not_served(build: Build) -> None:
    app = await build(["database", "auth", "audit"])
    assert "job_status" not in {spec.name for spec in app.specs}
    assert "jobStatus" not in app.graphql_schema.as_str()
