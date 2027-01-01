"""`Upload` parameters on the ActionSpec: what `_build_spec` records, refuses, and validates."""

import dataclasses
from collections.abc import Iterator
from tempfile import SpooledTemporaryFile
from typing import Annotated, Any

import pytest
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, PlainValidator, ValidationError, WrapValidator

from bast import Action, Context
from bast.actions import spec_for
from bast.errors import ConfigurationError
from bast.uploads import Accept, Upload
from bast.uploads.upload import DEFAULT_MAX_FILES, SpooledPart, UploadParam


class ImportCsv(Action):
    """Import a CSV file."""

    policy = "public"

    async def handle(self, ctx: Context, file: Annotated[Upload, Accept("text/csv", max_bytes=100)]) -> None:
        return None


_spools: list[SpooledTemporaryFile[bytes]] = []


@pytest.fixture(autouse=True)
def close_spools() -> Iterator[None]:
    yield
    while _spools:
        _spools.pop().close()


def part(data: bytes = b"a,b\n") -> SpooledPart:
    spool: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=1024)
    spool.write(data)
    spool.seek(0)
    _spools.append(spool)
    return SpooledPart(filename="a.csv", content_type="text/csv", size=len(data), file=spool)


def test_upload_param_recorded() -> None:
    spec = spec_for(ImportCsv)
    assert spec.upload_params["file"] == UploadParam(
        name="file", many=False, optional=False, accept=Accept("text/csv", max_bytes=100)
    )
    assert spec.upload_params["file"].accept == Accept("text/csv", max_bytes=100)
    assert spec.record_params == {}
    assert set(spec.input_model.model_fields) == {"file"}


def test_no_upload_params_by_default() -> None:
    class Plain(Action):
        """Plain."""

        policy = "public"

        async def handle(self, ctx: Context, note: str) -> None:
            return None

    assert spec_for(Plain).upload_params == {}


def test_list_and_optional_forms() -> None:
    class Attach(Action):
        """Attach files."""

        policy = "public"

        async def handle(
            self,
            ctx: Context,
            files: list[Upload],
            cover: Upload | None = None,
            plain: Upload | None = None,
        ) -> None:
            return None

    spec = spec_for(Attach)
    assert spec.upload_params["files"] == UploadParam(name="files", many=True, optional=False, accept=None, max_files=20)
    assert spec.upload_params["cover"] == UploadParam(name="cover", many=False, optional=True, accept=None)
    model = spec.input_model
    assert model.model_validate({"files": ["v1.a.b", part()]}).model_dump(mode="json") == {
        "files": ["[upload]", "[upload]"],
        "cover": None,
        "plain": None,
    }
    assert model.model_validate({"files": [], "cover": "v1.a.b"}).model_dump(mode="json")["cover"] == "[upload]"
    with pytest.raises(ValidationError):
        model.model_validate({})  # a list of uploads is required


def test_optional_upload_defaults_to_none_without_a_default() -> None:
    class Maybe(Action):
        """Maybe a file."""

        policy = "public"

        async def handle(self, ctx: Context, file: Upload | None) -> None:
            return None

    assert spec_for(Maybe).input_model.model_validate({}).model_dump() == {"file": None}


def test_other_annotated_metadata_kept() -> None:
    class Described(Action):
        """Described."""

        policy = "public"

        async def handle(self, ctx: Context, file: Annotated[Upload, Field(description="The scan")]) -> None:
            return None

    spec = spec_for(Described)
    assert spec.upload_params["file"].accept is None
    assert spec.input_model.model_json_schema()["properties"]["file"]["description"] == "The scan"


@pytest.mark.parametrize("default", ["", 0, "v1.a.b"])
def test_upload_with_a_default_other_than_none_refused(default: Any) -> None:
    with pytest.raises(ConfigurationError, match="default"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, file: Upload | None = default) -> None:
                return None


def test_required_upload_with_none_default_refused() -> None:
    with pytest.raises(ConfigurationError, match="default"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, file: Upload = None) -> None:  # pyright: ignore[reportArgumentType]
                return None


def test_list_upload_with_a_default_refused() -> None:
    with pytest.raises(ConfigurationError, match="default"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, files: list[Upload] = []) -> None:  # noqa: B006
                return None


@pytest.mark.parametrize(
    "annotation",
    [
        dict[str, Upload],
        tuple[Upload, ...],
        list[Upload] | None,
        list[Upload | None],
        list[list[Upload]],
        Upload | int,
        Upload | str | None,
    ],
)
def test_nested_upload_refused(annotation: Any) -> None:
    with pytest.raises(ConfigurationError, match="Upload"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, file: annotation) -> None:  # pyright: ignore[reportInvalidTypeForm]
                return None


def test_upload_inside_a_model_refused() -> None:
    with pytest.raises(ConfigurationError, match="Upload"):

        class Payload(BaseModel):
            file: Upload


def test_upload_inside_a_dataclass_refused() -> None:
    @dataclasses.dataclass
    class Payload:
        file: Upload

    with pytest.raises(ConfigurationError, match="Upload"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, payload: Payload) -> None:
                return None


@pytest.mark.parametrize(
    "annotation",
    [Annotated[str, Accept("text/csv")], list[Annotated[int, Accept(max_bytes=3)]], Annotated[str | None, Accept()]],
)
def test_accept_on_a_non_upload_refused(annotation: Any) -> None:
    with pytest.raises(ConfigurationError, match="Accept"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, value: annotation) -> None:  # pyright: ignore[reportInvalidTypeForm]
                return None


def test_two_accepts_refused() -> None:
    with pytest.raises(ConfigurationError, match="Accept"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, file: Annotated[Upload, Accept("a/b"), Accept("c/d")]) -> None:
                return None


def test_accept_on_list_and_optional() -> None:
    class Attach(Action):
        """Attach."""

        policy = "public"

        async def handle(
            self,
            ctx: Context,
            files: Annotated[list[Upload], Accept("image/png")],
            cover: Annotated[Upload | None, Accept(max_bytes=5)] = None,
        ) -> None:
            return None

    spec = spec_for(Attach)
    assert spec.upload_params["files"].accept == Accept("image/png")
    assert spec.upload_params["cover"].accept == Accept(max_bytes=5)


def test_accept_shape() -> None:
    accept = Accept("text/csv", "application/pdf", max_bytes=5_000_000)
    assert accept.content_types == ("text/csv", "application/pdf")
    assert accept.max_bytes == 5_000_000
    assert Accept().content_types == () and Accept().max_bytes is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        accept.max_bytes = 1  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.parametrize("bad", [{"max_bytes": 0}, {"max_bytes": -1}, {"max_bytes": True}, {"max_bytes": 1.5}])
def test_accept_bad_max_bytes_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError, match="max_bytes"):
        Accept("text/csv", **bad)


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "3"])
def test_accept_bad_max_files_refused(bad: Any) -> None:
    with pytest.raises(ConfigurationError, match="max_files"):
        Accept(max_files=bad)


def test_max_files_on_a_single_upload_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"Accept\(max_files=\.\.\.\) applies only to list\[Upload\]"):

        class Attach(Action):  # pyright: ignore[reportUnusedClass]
            """Attach."""

            policy = "public"

            async def handle(self, ctx: Context, file: Annotated[Upload, Accept(max_files=3)]) -> None:
                return None


def test_list_upload_has_a_file_count_limit() -> None:
    class Attach(Action):
        """Attach."""

        policy = "public"

        async def handle(
            self, ctx: Context, files: list[Upload], few: Annotated[list[Upload], Accept(max_files=3)]
        ) -> None:
            return None

    spec = spec_for(Attach)
    assert Accept().max_files is None and Accept(max_files=3).max_files == 3
    assert (spec.upload_params["files"].max_files, spec.upload_params["few"].max_files) == (DEFAULT_MAX_FILES, 3)
    assert DEFAULT_MAX_FILES == 20
    model = spec.input_model
    model.model_validate({"files": ["r"] * 20, "few": ["r"] * 3})
    with pytest.raises(ValidationError) as caught:
        model.model_validate({"files": ["r"] * 21, "few": ["r"] * 4})
    assert sorted((error["loc"], error["type"]) for error in caught.value.errors()) == [
        (("few",), "too_long"),
        (("files",), "too_long"),
    ]
    properties = model.model_json_schema()["properties"]
    assert (properties["files"]["maxItems"], properties["few"]["maxItems"]) == (20, 3)


@pytest.mark.parametrize("bad", ["csv", "text/csv, text/plain", "", "text/\ncsv"])
def test_accept_bad_content_type_refused(bad: str) -> None:
    with pytest.raises(ConfigurationError, match="content type"):
        Accept(bad)


def test_input_model_accepts_string_and_part() -> None:
    model = spec_for(ImportCsv).input_model
    assert getattr(model.model_validate({"file": "v1.a.b"}), "file") == "v1.a.b"
    spooled = part()
    assert getattr(model.model_validate({"file": spooled}), "file") is spooled


@pytest.mark.parametrize("bad", [None, 3, b"v1.a.b", ["v1.a.b"], "x" * 4097, {"reference": "v1.a.b"}])
def test_input_model_refuses_anything_else(bad: Any) -> None:
    with pytest.raises(ValidationError) as caught:
        spec_for(ImportCsv).input_model.model_validate({"file": bad})
    # The message names no value (it may be a token).
    assert "x" * 50 not in str(caught.value.errors(include_input=False))


def test_reference_at_the_length_limit_accepted() -> None:
    assert spec_for(ImportCsv).input_model.model_validate({"file": "x" * 4096})


JOB_FORM = {"disk": "local", "path": "org-1/a.csv", "organization_id": 1}


def test_job_form_refused_without_context() -> None:
    model = spec_for(ImportCsv).input_model
    with pytest.raises(ValidationError):
        model.model_validate({"file": dict(JOB_FORM)})
    with pytest.raises(ValidationError):
        model.model_validate({"file": dict(JOB_FORM)}, context={"bast_job": False})
    with pytest.raises(ValidationError):
        model.model_validate({"file": dict(JOB_FORM)}, context={})


def test_job_form_accepted_with_context() -> None:
    model = spec_for(ImportCsv).input_model
    got = model.model_validate({"file": dict(JOB_FORM)}, context={"bast_job": True})
    assert getattr(got, "file") == JOB_FORM
    no_org = {**JOB_FORM, "organization_id": None}
    assert getattr(model.model_validate({"file": no_org}, context={"bast_job": True}), "file") == no_org


@pytest.mark.parametrize(
    "bad",
    [
        {"disk": "local", "path": "a"},
        {"disk": "local", "path": "a", "organization_id": 1, "extra": 1},
        {"disk": 1, "path": "a", "organization_id": 1},
        {"disk": "local", "path": None, "organization_id": 1},
        {"disk": "local", "path": "a", "organization_id": "1"},
        {"disk": "local", "path": "a", "organization_id": True},
    ],
)
def test_bad_job_form_refused_even_with_context(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        spec_for(ImportCsv).input_model.model_validate({"file": bad}, context={"bast_job": True})


def test_mcp_schema_is_string() -> None:
    schema = spec_for(ImportCsv).input_model.model_json_schema()
    assert schema["properties"]["file"]["type"] == "string"
    assert "reference" in schema["properties"]["file"]["description"]
    assert schema["required"] == ["file"]


def test_dump_never_shows_the_token() -> None:
    validated = spec_for(ImportCsv).input_model.model_validate({"file": "v1.secret.token"})
    assert "secret" not in str(validated.model_dump(mode="json"))
    assert "secret" not in str(validated.model_dump())
    assert "secret" not in validated.model_dump_json()


def test_top_level_exports() -> None:
    import bast

    assert {"Upload", "Accept"} <= set(bast.__all__)
    assert bast.Upload is Upload and bast.Accept is Accept  # pyright: ignore[reportAttributeAccessIssue]


def test_hidden_field_redaction_walks_an_upload_input_model() -> None:
    from bast._redaction import hidden_field_names, redact_hidden

    spec = spec_for(ImportCsv)
    assert hidden_field_names(spec) == frozenset()
    assert redact_hidden(spec, {"file": "[upload]"}) == {"file": "[upload]"}


def test_optional_and_list_schemas_show_strings() -> None:
    class Attach(Action):
        """Attach."""

        policy = "public"

        async def handle(self, ctx: Context, files: list[Upload], cover: Upload | None = None) -> None:
            return None

    properties = spec_for(Attach).input_model.model_json_schema()["properties"]
    assert properties["files"]["items"]["type"] == "string"
    assert {"type": "string", "description": properties["files"]["items"]["description"]} in properties["cover"]["anyOf"]


def test_over_long_reference_gets_the_uniform_message() -> None:
    from bast.errors import validation_details

    with pytest.raises(ValidationError) as caught:
        spec_for(ImportCsv).input_model.model_validate({"file": "x" * 4097})
    assert caught.value.errors()[0]["msg"] == "The upload reference is not valid"
    assert validation_details(caught.value.errors(include_input=False), {"file": "x" * 4097}) == {
        "file": [{"code": "upload_reference", "message": "The upload reference is not valid"}]
    }
    with pytest.raises(ValidationError) as caught:
        spec_for(ImportCsv).input_model.model_validate({"file": 3})
    assert caught.value.errors()[0]["msg"] == "An upload must be an upload reference (a string)"
    assert validation_details(caught.value.errors(include_input=False), {"file": 3}) == {
        "file": [{"code": "upload", "message": "An upload must be an upload reference (a string)"}]
    }


@pytest.mark.parametrize(
    "metadata",
    [
        PlainValidator(lambda v: v),  # pyright: ignore[reportUnknownLambdaType]
        WrapValidator(lambda v, h: v),  # pyright: ignore[reportUnknownLambdaType]
        BeforeValidator(lambda v: v),  # pyright: ignore[reportUnknownLambdaType]
        AfterValidator(lambda v: v),  # pyright: ignore[reportUnknownLambdaType]
        Field(default="v1.a.b"),
        Field(max_length=3),
        Field(description="ok", min_length=1),
        Field(default=None),
        Field(default_factory=lambda: "v1.a.b"),
        Field(strict=True),
        Field(exclude=True),
        Field(frozen=True),
        Field(validate_default=True),
        Field(json_schema_extra={"type": "integer"}),
        "a string",
    ],
)
def test_metadata_that_could_change_validation_refused(metadata: Any) -> None:
    with pytest.raises(ConfigurationError, match="Upload"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, file: Annotated[Upload, metadata]) -> None:  # pyright: ignore[reportInvalidTypeForm]
                return None


@pytest.mark.parametrize("field", [Field(alias="f"), Field(validation_alias="f"), Field(serialization_alias="f")])
def test_alias_on_upload_refused(field: Any) -> None:
    with pytest.raises(ConfigurationError, match="alias"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, file: Annotated[Upload, field]) -> None:  # pyright: ignore[reportInvalidTypeForm]
                return None


def test_title_description_examples_allowed() -> None:
    class Described(Action):
        """Described."""

        policy = "public"

        async def handle(
            self, ctx: Context, file: Annotated[Upload, Field(title="Scan", description="The scan", examples=["v1.a.b"])]
        ) -> None:
            return None

    schema = spec_for(Described).input_model.model_json_schema()["properties"]["file"]
    assert (schema["title"], schema["description"], schema["examples"]) == ("Scan", "The scan", ["v1.a.b"])


FIELD_INFO_PUBLIC_SLOTS = {
    "annotation", "default", "default_factory", "alias", "alias_priority", "validation_alias",
    "serialization_alias", "title", "field_title_generator", "description", "examples", "exclude",
    "exclude_if", "discriminator", "deprecated", "json_schema_extra", "frozen", "validate_default",
    "repr", "init", "init_var", "kw_only", "metadata",
}  # fmt: skip


def test_field_info_public_slots_are_known() -> None:
    # The Upload metadata check refuses any public FieldInfo slot that differs from a blank Field()
    # (but description, title, examples and annotation). A new slot is refused by default; this pins
    # the list so a pydantic upgrade that adds one gets looked at.
    from pydantic.fields import FieldInfo

    slots = {name for name in FieldInfo.__slots__ if not name.startswith("_")}
    assert slots == FIELD_INFO_PUBLIC_SLOTS, (
        f"pydantic's FieldInfo has new public slots {sorted(slots - FIELD_INFO_PUBLIC_SLOTS)} (and lost "
        f"{sorted(FIELD_INFO_PUBLIC_SLOTS - slots)}). For each new one: if it only documents the field, add it to "
        "bast.actions._UPLOAD_FIELD_ARGS and FIELD_INFO_PUBLIC_SLOTS; otherwise add it to FIELD_INFO_PUBLIC_SLOTS "
        "only, accepting that an Upload parameter's Field refuses it"
    )


def test_refused_metadata_message_lists_what_is_allowed() -> None:
    with pytest.raises(ConfigurationError) as caught:

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, file: Annotated[Upload, Field(repr=False)]) -> None:
                return None

    assert str(caught.value) == (
        "Bad.handle parameter 'file': an Upload parameter takes only Accept(...) and a Field(...) that sets "
        "nothing but description, title or examples as Annotated metadata: anything else could change how the "
        "upload is validated"
    )


@pytest.mark.parametrize(
    "field",
    [Field(repr=False), Field(kw_only=True), Field(init=False), Field(deprecated="old")],
)
def test_any_non_documenting_field_slot_refused(field: Any) -> None:
    with pytest.raises(ConfigurationError, match="Upload"):

        class Bad(Action):
            """Bad."""

            policy = "public"

            async def handle(self, ctx: Context, file: Annotated[Upload, field]) -> None:  # pyright: ignore[reportInvalidTypeForm]
                return None
