"""Model factories: build and create records with sequences, sub-factories and callable defaults."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

import bast
from bast import Model
from bast.auth.models import User
from bast.database.engine import Database
from bast.models import registry
from bast.organizations.models import Invitation, Organization
from bast.testing.factories import Factory, Sequence, SubFactory, reset_all_sequences
from tests.conftest import ALL_FEATURES
from tests.support.shop_models import Country, Customer, Order


class CustomerFactory(Factory[Customer]):
    name = Sequence(lambda n: f"Customer {n}")
    email = lambda f: f"{f['name'].lower().replace(' ', '.')}@example.test"  # noqa: E731
    nickname = None


class OrderFactory(Factory[Order]):
    customer = SubFactory(CustomerFactory)
    total = Decimal("10.00")


class CountryFactory(Factory[Country]):
    name = Sequence(lambda n: f"Country {n}")
    code = Sequence(lambda n: f"C{n}")


@pytest.fixture(autouse=True)
def fresh_sequences() -> None:
    reset_all_sequences()


async def make_org(name: str = "acme") -> int:
    async with bast.context(actor=bast.system("test"), org=None):
        org = Organization(name=name, slug=name)
        await org.save()
        return org.id


def test_build_is_unsaved_with_defaults() -> None:
    customer = CustomerFactory.build()
    assert isinstance(customer, Customer)
    assert customer.id is None
    assert customer.name == "Customer 1"
    assert customer.email == "customer.1@example.test"
    assert CustomerFactory.build(name="Ada").name == "Ada"


def test_sequence_increments_and_resets() -> None:
    assert [CustomerFactory.build().name for _ in range(3)] == ["Customer 1", "Customer 2", "Customer 3"]
    CustomerFactory.reset_sequences()
    assert CustomerFactory.build().name == "Customer 1"
    CustomerFactory.build()
    reset_all_sequences()
    assert CustomerFactory.build().name == "Customer 1"
    assert CountryFactory.build().name == "Country 1"  # counts per factory class


async def test_create_saves_in_org(database: Database) -> None:
    org = await make_org()
    customer = await CustomerFactory.create(org=org, nickname="ace")
    assert customer.id is not None
    assert customer.organization_id == org  # type: ignore[attr-defined]
    async with bast.context(actor=bast.system("test"), org=org):
        found = await Customer.find_or_fail(customer.id)
    assert (found.name, found.nickname) == ("Customer 1", "ace")


async def test_create_accepts_an_organization_instance(database: Database) -> None:
    async with bast.context(actor=bast.system("test"), org=None):
        organization = Organization(name="Inst", slug="inst")
        await organization.save()
    customer = await CustomerFactory.create(org=organization)
    assert customer.organization_id == organization.id  # type: ignore[attr-defined]


async def test_global_model_needs_no_org(database: Database) -> None:
    country = await CountryFactory.create()
    assert country.id is not None


async def test_subfactory_creates_parent_and_sets_id(database: Database) -> None:
    org = await make_org()
    order = await OrderFactory.create(org=org)
    assert order.customer_id is not None
    async with bast.context(actor=bast.system("test"), org=org):
        parent = await Customer.find_or_fail(order.customer_id)
    assert parent.name == "Customer 1"

    other = await CustomerFactory.create(org=org)
    again = await OrderFactory.create(org=org, customer_id=other.id)
    assert again.customer_id == other.id
    assert CustomerFactory.build().name == "Customer 3"  # the override created no parent

    overridden = await OrderFactory.create(org=org, customer=other)
    assert overridden.customer_id == other.id


def test_subfactory_build_sets_the_relation_unsaved() -> None:
    order = OrderFactory.build()
    assert order.id is None
    assert order.customer.id is None
    assert order.customer.name == "Customer 1"
    custom = OrderFactory.build(customer=CustomerFactory.build(name="Zed"))
    assert custom.customer.name == "Zed"


def test_subfactory_overrides_reach_the_parent() -> None:
    class VipOrderFactory(Factory[Order]):
        customer = SubFactory(CustomerFactory, name="Vip")
        total = Decimal("1")

    assert VipOrderFactory.build().customer.name == "Vip"


def test_callable_default_sees_earlier_fields() -> None:
    seen: list[dict[str, object]] = []

    class SpyFactory(Factory[Customer]):
        name = "Grace"
        email = lambda f: f"{f['name']}@x.test"  # noqa: E731
        nickname = lambda f: seen.append(dict(f)) or f["email"]  # noqa: E731

    customer = SpyFactory.build()
    assert customer.email == "Grace@x.test"
    assert customer.nickname == "Grace@x.test"
    assert seen == [{"name": "Grace", "email": "Grace@x.test"}]
    assert SpyFactory.build(name="Lin").email == "Lin@x.test"  # an override feeds later callables

    class Probe(Factory[Customer]):
        name = lambda f: type(f).__name__  # noqa: E731
        email = "e"

    assert Probe.build().name == "mappingproxy"  # read-only


def test_unknown_attribute_fails_at_class_definition() -> None:
    """Customer is no model an app can extend, so its factory's defaults are all checked where it is declared."""
    with pytest.raises(TypeError, match=r"BadFactory\.colour: Customer has no field or relation 'colour'"):

        class BadFactory(Factory[Customer]):
            colour = "red"

    with pytest.raises(TypeError, match="colour"):
        CustomerFactory.build(colour="red")

    with pytest.raises(TypeError, match="not a relation"):

        class NotRelation(Factory[Customer]):
            name = SubFactory(CustomerFactory)


def test_unknown_attribute_of_an_extendable_model_fails_at_first_use() -> None:
    """A User, Organization or Membership default the model does not declare may be an app's extension field,
    which exists only once the app configures the registry: it is checked at the factory's first use."""

    class TypoUserFactory(Factory[User]):
        email = "a@example.test"
        is_tset = True

    with pytest.raises(TypeError, match=r"TypoUserFactory\.is_tset: User has no field or relation 'is_tset'"):
        TypoUserFactory.build()
    with pytest.raises(TypeError, match=r"TypoUserFactory\.is_tset: User has no field or relation 'is_tset'"):
        TypoUserFactory.build(name="Ada")  # every use refuses it, not only the first


async def test_unknown_attribute_of_an_extendable_model_fails_at_first_create(database: Database) -> None:
    class TypoOrgFactory(Factory[Organization]):
        name = "Acme"
        is_tset = True

    with pytest.raises(TypeError, match=r"TypoOrgFactory\.is_tset: Organization has no field or relation 'is_tset'"):
        await TypoOrgFactory.create()


def test_helper_methods_are_not_defaults() -> None:
    class HelperFactory(Factory[Customer]):
        name = "Grace"
        email = lambda f: f"{f['name']}@x.test"  # noqa: E731  # a lambda is still a computed default

        def shout(self) -> str:
            return "hi"

        @classmethod
        def vip(cls) -> Customer:
            return cls.build(nickname="vip")

        @staticmethod
        def domain() -> str:
            return "x.test"

        @property
        def label(self) -> str:
            return "label"

    customer = HelperFactory.vip()
    assert (customer.name, customer.email, customer.nickname) == ("Grace", "Grace@x.test", "vip")
    assert HelperFactory.domain() == "x.test"


def test_a_function_defined_elsewhere_is_a_computed_default() -> None:
    def make_email(f: object) -> str:
        return "made@x.test"

    class ElsewhereFactory(Factory[Customer]):
        name = "Grace"
        email = make_email

    assert ElsewhereFactory.build().email == "made@x.test"


def test_overrides_are_limited_to_fields_belongs_to_relations_and_base_columns() -> None:
    with pytest.raises(TypeError, match="items"):  # a has-many relation
        OrderFactory.build(items=[])
    assert OrderFactory.build(customer_id=7).customer_id == 7
    parent = CustomerFactory.build()
    assert OrderFactory.build(customer=parent).customer is parent


def test_base_columns_can_be_overridden() -> None:
    assert CustomerFactory.build(id=42).id == 42
    stamp = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)
    customer = CustomerFactory.build(created_at=stamp, updated_at=stamp)
    assert (customer.created_at, customer.updated_at) == (stamp, stamp)


async def test_create_keeps_a_created_at_override(database: Database) -> None:
    org = await make_org()
    stamp = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)
    customer = await CustomerFactory.create(org=org, created_at=stamp)
    assert customer.created_at == stamp
    async with bast.context(actor=bast.system("test"), org=org):
        found = await Customer.find_or_fail(customer.id)
    assert found.created_at == stamp


def test_a_method_named_like_a_field_is_refused() -> None:
    with pytest.raises(TypeError, match="use a lambda or a function defined outside the class"):

        class MethodFactory(Factory[Customer]):
            name = "Grace"

            def email(self) -> str:
                return "x@x.test"

    with pytest.raises(TypeError, match="nickname"):

        class ClassMethodFactory(Factory[Customer]):
            @classmethod
            def nickname(cls) -> str:
                return "n"


async def test_org_scoped_model_without_org_raises(database: Database) -> None:
    with pytest.raises(ValueError, match=r"Customer belongs to an organization: pass org="):
        await CustomerFactory.create()


async def test_create_batch(database: Database) -> None:
    org = await make_org()
    customers = await CustomerFactory.create_batch(3, org=org, nickname="b")
    assert [c.name for c in customers] == ["Customer 1", "Customer 2", "Customer 3"]
    assert len({c.id for c in customers}) == 3
    assert all(c.nickname == "b" for c in customers)


def test_names_are_exported_lazily() -> None:
    import bast.testing

    assert bast.testing.Factory is Factory
    assert bast.testing.Sequence is Sequence
    assert bast.testing.SubFactory is SubFactory
    assert bast.testing.reset_all_sequences is reset_all_sequences


class FactoryAccountFields(Model, abstract=True):
    is_test: bool = False


class EarlyUserFactory(Factory[User]):
    """Declared at import, before any app configures the registry with its extensions, as an app's test
    factories are."""

    email = Sequence(lambda n: f"early{n}@example.test")
    password_hash = "x"
    name = "Ada"
    is_test = True


class FactoryInviteFields(Model, abstract=True):
    all_locations: bool = True


class EarlyInvitationFactory(Factory[Invitation]):
    """An Invitation factory naming an extension field (17tnw2bux86), declared before configure."""

    email = "invited@example.test"
    role = "member"
    token_hash = Sequence(lambda n: f"{n:064d}")
    expires_at = datetime(2030, 1, 1, tzinfo=UTC)
    all_locations = False


def test_an_invitation_factory_declared_before_configure_takes_an_extension_field() -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={Invitation: (FactoryInviteFields,)})

    assert getattr(EarlyInvitationFactory.build(), "all_locations") is False


def test_an_invitation_factory_refuses_an_unknown_override() -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={Invitation: (FactoryInviteFields,)})

    with pytest.raises(TypeError, match=r"Invitation has no field or belongs-to relation all_locatons"):
        EarlyInvitationFactory.build(all_locatons=True)


def test_a_factory_declared_before_configure_takes_an_extension_field() -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={User: (FactoryAccountFields,)})

    assert getattr(EarlyUserFactory.build(), "is_test") is True
    assert getattr(EarlyUserFactory.build(is_test=False), "is_test") is False


async def test_a_factory_declared_before_configure_creates_with_an_extension_default(database: Database) -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={User: (FactoryAccountFields,)})
    async with database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.drop_all)
        await conn.run_sync(registry.metadata.create_all)

    user = await EarlyUserFactory.create()
    async with bast.context(actor=bast.system("test"), org=None):
        found = await User.query().where(is_test=True).get()
    assert [record.id for record in found] == [user.id]


def test_an_extension_default_is_refused_without_the_extension() -> None:
    with pytest.raises(TypeError, match=r"EarlyUserFactory\.is_test: User has no field or relation 'is_test'"):
        EarlyUserFactory.build()


def _user_factory() -> type[Factory[User]]:
    """A User factory naming an extension field: declared once the extension is configured, as an app's
    factories are once its app is built."""

    class ExtendedUserFactory(Factory[User]):
        email = Sequence(lambda n: f"user{n}@example.test")
        password_hash = "x"
        name = "Ada"
        is_test = True

    return ExtendedUserFactory


def test_a_factory_takes_an_extension_field() -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={User: (FactoryAccountFields,)})
    factory = _user_factory()

    assert getattr(factory.build(), "is_test") is True
    assert getattr(factory.build(is_test=False), "is_test") is False


async def test_a_factory_creates_a_record_with_an_extension_field(database: Database) -> None:
    registry.configure(features=frozenset(ALL_FEATURES), extensions={User: (FactoryAccountFields,)})
    async with database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.drop_all)
        await conn.run_sync(registry.metadata.create_all)
    factory = _user_factory()

    user = await factory.create(is_test=False)
    async with bast.context(actor=bast.system("test"), org=None):
        found = await User.query().where(is_test=False).get()
    assert [record.id for record in found] == [user.id]


def test_factories_import_no_builtin_model() -> None:
    """Defining a factory imports neither `bast.auth.models` nor `bast.organizations.models`: an app with auth
    off may declare its own `User`, and a factory for it is checked at class definition like any other."""
    import subprocess
    import sys
    from pathlib import Path

    code = (
        "import sys\n"
        "from bast import Model, field\n"
        "from bast.testing.factories import Factory\n"
        "class Plain(Model):\n"
        "    name: str = field(max_length=40)\n"
        "    class Meta:\n"
        "        global_model = True\n"
        "class PlainFactory(Factory[Plain]):\n"
        "    name = 'x'\n"
        "loaded = [m for m in ('bast.auth.models', 'bast.organizations.models') if m in sys.modules]\n"
        "assert not loaded, loaded\n"
        "class User(Model):\n"
        "    handle: str = field(max_length=40)\n"
        "    class Meta:\n"
        "        global_model = True\n"
        "class UserFactory(Factory[User]):\n"
        "    handle = 'x'\n"
        "try:\n"
        "    class TypoFactory(Factory[User]):\n"
        "        handel = 'x'\n"
        "except TypeError as exc:\n"
        "    assert 'has no field or relation' in str(exc), exc\n"
        "else:\n"
        "    raise AssertionError('an app User is not extendable: its typo is refused at class definition')\n"
        "assert 'bast.auth.models' not in sys.modules\n"
    )
    repo = Path(__file__).resolve().parents[2]
    done = subprocess.run([sys.executable, "-c", code], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
