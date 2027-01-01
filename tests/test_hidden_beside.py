"""A result is written by its declared type only when every part of it is known to be safe. Beside anything else, a hidden
key is left as it always was: writing the whole by its type would send what the value's own class hides or masks.

The app is tests/apps/hidden_beside.py: every value there that must not be sent is `LEAK`. The answers are what Bast gave
before 17tnw2bwghf."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any, Final

import pytest
from pydantic import PlainSerializer

from bast import Settings
from bast.errors import ConfigurationError
from bast.serialization import renderer_for
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

ERROR: Final = object()
SEEN: Final = {"label": "a", "token": "k"}
ANSWERS: dict[str, Any] = {
    "generic_model": {"v": 1},
    "generic_model_pair": [{"v": 1}],
    "narrow_model": {"i": {}},
    "narrow_data": {"i": {}},
    "narrow_dict": {"i": {"label": "a"}},
    "narrow_any": {"i": {"label": "a"}},
    "secret_child": {"token": "**********"},
    "masked_child": {"token": "***"},
    "alias_masked_child": {"token": "***"},
    "maybe_masked_child": {"token": "***"},
    "masked_list_child": {"t": ["***"]},
    "root_child": "***",
    "root_model_child": {},
    "late_child": {},
    "late_data_child": {},
    "encoder_child": {"token": "***"},
    "computed_child": {"a": 1, "c": {"label": "a"}},
    "schema_child": "***",
    "record_alias": {"v": 1},
    "record_new_type": {"v": 1},
    "record_annotated": {"v": 1},
    "record_lists": [{"v": 1}],
    "record_tuples": [{"v": 1}],
    "record_dicts": {"a": {"v": 1}},
    "secret": {"v": 1},
    "untyped_tuple": [{"label": "a"}],
    "partly_typed_tuple": [1, {"label": "a"}],
    "untyped_tuple_list": [[{"label": "a"}]],
    "open_row": {"o": {"v": {"label": "a"}}, "v": 1},
    "open_row_alias": {"v": {"label": "a"}},
    "extra_row": {"v": 1, "x": {"label": "a"}},
    "bare_json": {"label": "a"},
    "hashable": {"label": "a"},
    "enum": ERROR,
    "custom_schema": {"label": "a"},
    "field_child": {"v": 1, "owner": {"address": {}}, "key": "k"},
    "field_masked_child": {"p": {"token": "***"}, "v": 1, "key": "k"},
    "field_late_child": {"p": {}, "v": 1, "key": "k"},
    "field_open_row": {"o": {"v": {"label": "a"}}, "v": 1, "key": "k"},
    "pair_child": [SEEN, {"address": {}}],
    "pair_untyped_tuple": [SEEN, [{"label": "a"}]],
}


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app("tests.apps.hidden_beside", ("database", "mcp"), tmp_path, settings) as built:
        async with TestClient(built) as c:
            yield c


def test_every_form_is_tested(fresh_process: None) -> None:
    from tests.apps import hidden_beside

    assert tuple(hidden_beside.FORMS) == tuple(ANSWERS)


@pytest.mark.parametrize("write", [str, lambda value: value])
def test_a_serializer_on_a_member_beside_such_a_class_is_refused_at_start(write: Any, fresh_process: None) -> None:
    """A masked value could be sent by another member (17tnw2bwghq)."""
    from tests.apps.hidden_beside import BesideData, BesideRow

    with pytest.raises(ConfigurationError, match="a serializer on one member of a union"):
        renderer_for(Annotated[int, PlainSerializer(write)] | BesideData[int] | BesideRow[int])


@pytest.mark.parametrize("via", ["rest", "graphql", "tool"])
@pytest.mark.parametrize("form", ANSWERS)
async def test_what_a_class_hides_itself_stays_hidden(client: TestClient, form: str, via: Via) -> None:
    result = await client.call(f"beside_{form}", {}, via=via)
    assert "LEAK" not in repr(result)
    if ANSWERS[form] is ERROR and via != "graphql":
        assert result.error == "internal_error"
    elif ANSWERS[form] is ERROR:  # GraphQL writes an enum's value
        assert result.ok() == {"label": "a"}
    else:
        assert result.ok() == ANSWERS[form]
