"""What an action may declare about the cache, checked when the class is declared."""

import pytest

from bast import Action, Context
from bast.actions import spec_for
from bast.errors import ConfigurationError


def test_invalidates_takes_tag_names():
    class Touch(Action):
        """Touch."""

        policy = "public"
        invalidates = ("reports", "totals")

        async def handle(self, ctx: Context) -> None: ...

    assert spec_for(Touch).invalidates == ("reports", "totals")


@pytest.mark.parametrize("bad", ["reports", ("",), (1,), ["reports"]])
def test_bad_invalidates_is_refused(bad: object):
    with pytest.raises(ConfigurationError, match="invalidates"):

        class Touch(Action):
            """Touch."""

            policy = "public"
            invalidates = bad  # type: ignore[assignment]  # pyright: ignore[reportAssignmentType]

            async def handle(self, ctx: Context) -> None: ...


# --- Cached --------------------------------------------------------------------------------------------


def test_cached_on_a_read_action():
    from bast.cache import Cached

    class Stats(Action):
        """Stats."""

        policy = "public"
        mutates = False
        cached = Cached(ttl=30, tags=("reports",), http_max_age=5)

        async def handle(self, ctx: Context) -> dict[str, int]:
            return {}

    spec = spec_for(Stats)
    assert spec.cached is not None
    assert (spec.cached.ttl, spec.cached.tags, spec.cached.http_max_age) == (30, ("reports",), 5)


def test_cached_tags_default_to_the_actions_models():
    from bast.cache import Cached
    from tests.support.shop_models import Order

    class Peek(Action):
        """Peek at an order."""

        policy = "orders.get"
        mutates = False
        cached = Cached(ttl=30)

        async def handle(self, ctx: Context, order: Order) -> str:
            return "x"

    spec = spec_for(Peek)
    assert spec.cached is not None and spec.cached.tags == ("orders",)


@pytest.mark.parametrize(
    ("options", "message"),
    [({"ttl": 0}, "ttl"), ({"ttl": float("inf")}, "ttl"), ({"ttl": 1, "http_max_age": -1}, "http_max_age"),
     ({"ttl": 1, "tags": "orders"}, "tags"), ({"ttl": 1, "store": ""}, "store")],
)
def test_bad_cached_options_are_refused(options: dict[str, object], message: str):
    from bast.cache import Cached

    with pytest.raises(ConfigurationError, match=message):
        Cached(**options)  # pyright: ignore[reportArgumentType]


def test_a_mutating_action_cannot_be_cached():
    from bast.cache import Cached

    with pytest.raises(ConfigurationError, match="mutates"):

        class Write(Action):
            """Write."""

            policy = "public"
            cached = Cached(ttl=30)

            async def handle(self, ctx: Context) -> None: ...


def test_an_action_taking_an_upload_cannot_be_cached():
    from bast import Upload
    from bast.cache import Cached

    with pytest.raises(ConfigurationError, match="Upload"):

        class Read(Action):
            """Read a file."""

            policy = "public"
            mutates = False
            cached = Cached(ttl=30)

            async def handle(self, ctx: Context, file: Upload) -> None: ...


def test_public_http_caching_needs_the_public_policy():
    from bast.cache import Cached

    with pytest.raises(ConfigurationError, match="public"):

        class Mine(Action):
            """Mine."""

            policy = "authenticated"
            mutates = False
            cached = Cached(ttl=30, public=True)

            async def handle(self, ctx: Context) -> None: ...


def test_cached_must_be_a_cached():
    with pytest.raises(ConfigurationError, match="cached"):

        class Odd(Action):
            """Odd."""

            policy = "public"
            mutates = False
            cached = 30  # type: ignore[assignment]  # pyright: ignore[reportAssignmentType]

            async def handle(self, ctx: Context) -> None: ...


def test_meta_cached_applies_to_list_and_get():
    from bast import Model
    from bast.actions import registry
    from bast.cache import Cached
    from bast.crud import generate_crud
    from bast.models import registry as models

    with models._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Gizmo(Model):
            name: str

            class Meta:
                expose = ["list", "get", "create"]
                cached = Cached(ttl=20)

        generate_crud(Gizmo)
        list_spec, get_spec, create_spec = registry["list_gizmos"], registry["get_gizmo"], registry["create_gizmo"]
    assert list_spec.cached is not None and list_spec.cached.ttl == 20 and list_spec.cached.tags == ("gizmos",)
    assert get_spec.cached is not None
    assert create_spec.cached is None


def test_meta_cached_per_operation():
    from bast import Model
    from bast.actions import registry
    from bast.cache import Cached
    from bast.crud import generate_crud
    from bast.models import registry as models

    with models._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Gadget(Model):
            name: str

            class Meta:
                expose = ["list", "get"]
                cached = {"list": Cached(ttl=5)}

        generate_crud(Gadget)
        assert registry["list_gadgets"].cached is not None
        assert registry["get_gadget"].cached is None


@pytest.mark.parametrize(
    "cached",
    ["{'create': Cached(ttl=5)}", "{'get': Cached(ttl=5)}", "{'list': 5}", "5"],
    ids=["a-write", "not-exposed", "not-a-cached", "not-a-dict"],
)
def test_bad_meta_cached_is_refused(cached: str):
    from bast.cache import Cached
    from bast.models import registry as models

    namespace: dict[str, object] = {"Cached": Cached}
    with models._registry_snapshot(), pytest.raises(ConfigurationError, match="Meta.cached"):  # pyright: ignore[reportPrivateUsage]
        exec(  # noqa: S102  (a model declared with each bad option)
            "from bast import Model\n"
            "class Widgetty(Model):\n"
            "    name: str\n"
            "    class Meta:\n"
            "        expose = ['list', 'create']\n"
            f"        cached = {cached}\n",
            namespace,
        )
