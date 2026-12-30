"""Secret redaction of audited inputs: the values of every `field(hidden=True)` of an action's
models, of every input typed as a pydantic secret (`SecretStr`, `SecretBytes`, `Secret[...]`), and of every
input whose type carries the `SecretText` mark (`bast.auth.actions.Password`, `NewPassword`, `Token`) are
replaced by `"[redacted]"`, whatever the field is called.

Key-pattern redaction (`bast.audit.redact`) only knows names such as `password` or `token`; a
hidden field named anything else (`pin_code`) would otherwise reach the audit hook. "The action's
models" are its `resource`, its record parameters' models, and every model whose generated input
model (`Model.input_model()`, create or patch), or a subclass of it, is validated anywhere in the
action's input: found in the input model's resolved pydantic core schema, so a list, dict,
optional, type alias, NewType, TypedDict, dataclass or other pydantic model around it is seen. Values are redacted by
name at any depth of the inputs: a non-hidden key that shares a hidden field's name is redacted
too (over-redacting is safe; leaking is not).

The kernel imports this module, so it never imports `bast.models` (see `bast._lazy`).
"""

import hashlib
import hmac
import ipaddress
import json
import math
import re
import secrets
import weakref
from collections import deque
from collections.abc import Mapping
from copy import copy
from dataclasses import dataclass, field, fields, is_dataclass
from operator import is_
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, cast, get_args

from pydantic import BaseModel, RootModel, Secret, SecretBytes, SecretStr

from bast._lazy import is_model_class

if TYPE_CHECKING:
    from bast.actions import ActionSpec

REDACTED: Final = "[redacted]"
"""The marker that replaces a redacted value (the same as `bast.audit.REDACTED`)."""

SENSITIVE_NAME: Final = re.compile(
    r"password|passwd|secret|token|authorization|api[_-]?key|credential|cookie|private[_-]?key|session"
    r"|reset[_-]?code|recovery[_-]?code|backup[_-]?code|mfa[_-]?code|totp|invite[_-]?link|link[_-]?token|signature"
    r"|passphrase|passcode|bearer"
    # A MAC only as the name's last word, or a MAC key: `mac`, `request_mac`, `X-Mac`, `requestMac`, `hmac`,
    # `mac_key`, `macKey`; never `machine`, `macro`, `mac_address` or `tarmac`. The camelCase form is matched
    # case-sensitively, so `imac` is not one.
    r"|(?:^|[_\-\s])h?mac(?:[_\-\s]?key)?$|(?-i:(?<=[a-z0-9])(?:Mac|MAC|Hmac|HMAC)(?:Key)?$)|^h?mac(?-i:Key)$"
    # `auth` and `otp` only as whole words: `basic_auth`, `otp_seed`; never `author` or `authority`.
    r"|(?:^|[_\-\s])(?:auth|otp)(?:$|[_\-\s])",
    re.IGNORECASE,
)
"""Key names whose value is never audited (matched against `str(key)`), at any depth. A bare `code` is not one:
SKU and order codes are business data."""


def is_sensitive_name(name: str) -> bool:
    """Whether a key named `name` holds a secret by its name (`SENSITIVE_NAME`)."""
    return SENSITIVE_NAME.search(name) is not None

SECRET_MARK: Final = "bast_secret"
"""The core-schema metadata key `SecretText` sets: the field holds a secret kept as plain text (`Password`, `Token`)."""


class SecretText:
    """`Annotated` metadata marking a plain `str` input as a secret: the audit log redacts any field of a type that
    carries it, whatever the field is called (`bast.auth.actions.Password`, `NewPassword`, `Token`). The value
    validates and dumps as the plain string it is; only the redactor reads the mark."""

    __slots__ = ()

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        schema = handler(source)
        metadata = schema.setdefault("metadata", {})
        metadata[SECRET_MARK] = True
        return schema

    def __repr__(self) -> str:
        return "SecretText()"


def _marked(node: Mapping[str, Any]) -> bool:
    metadata = node.get("metadata")
    return isinstance(metadata, Mapping) and cast("Mapping[str, Any]", metadata).get(SECRET_MARK) is True


MODEL_TAG: Final = "__bast_model__"
"""The attribute a generated input model (`Model.input_model()`) carries: the Model it was built from."""

type _Cache[T] = dict[int, tuple["weakref.ref[ActionSpec]", T]]
type _NameCache = _Cache[frozenset[str]]

_cache: _NameCache = {}
"""Hidden names by `id(spec)`, with a weak reference to the spec: an entry is used only while it
still names that spec, and is dropped when the spec goes (a registry restored in tests, a reload), so
the cache keeps neither old specs nor their models alive."""

_secret_cache: _NameCache = {}
"""Secret names by `id(spec)`, held the same way."""

_plan_cache: "_Cache[InputPlan]" = {}
"""Each spec's `InputPlan`, held the same way."""


def forget_all() -> None:
    """Drop every cached answer: the registry calls this when it starts over (`registry.configure()`), because a
    spec outlives it and its models' hidden fields change with the app's extensions (`bast.models.extensions`)."""
    _cache.clear()
    _secret_cache.clear()
    _plan_cache.clear()


def _cached[T](cache: _Cache[T], spec: "ActionSpec") -> T | None:
    entry = cache.get(id(spec))
    return entry[1] if entry is not None and entry[0]() is spec else None


def _remember[T](cache: _Cache[T], spec: "ActionSpec", value: T) -> T:
    key = id(spec)

    def forget(ref: "weakref.ref[ActionSpec]") -> None:
        if cache.get(key, (None,))[0] is ref:  # not an entry made since for a new spec at that id
            del cache[key]

    cache[key] = (weakref.ref(spec, forget), value)
    return value

_FIELD_CONTAINERS: Final = frozenset({"model-fields", "typed-dict", "dataclass-args"})
"""Core schema kinds that hold named fields; a field's own check stops at these, so a model nested
in a field is not itself called secret because one of its fields is."""


def _hidden_names_of(model: Any) -> set[str]:
    """The hidden fields of a Model: those it declares and those in its current features."""
    info = model.__bast__
    specs = {**info.declared_fields, **info.fields}
    return {name for name, spec in specs.items() if spec.hidden}


def _linked_model(cls: type) -> Any:
    """The Model `cls` stands for: itself if it is one, else the Model whose generated input
    model it is or inherits from (the tag is looked up through the MRO), else None."""
    if is_model_class(cls):
        return cls
    for base in cls.__mro__:
        model = base.__dict__.get(MODEL_TAG)
        if model is not None:
            return model
    return None


def _models_in(schema: Any, found: set[Any], seen: set[int]) -> None:
    """Add to `found` the Model linked to every class in a pydantic core schema.

    The core schema is what pydantic actually validates and dumps: type aliases, NewTypes and
    forward references are already resolved, and every model, dataclass and TypedDict node carries
    its concrete class under `cls`, so no annotation form needs a case of its own. Every key is
    walked, `metadata` included: field and parameter names share the mappings with schema keys."""
    if id(schema) in seen:
        return
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        for key, value in schema.items():  # pyright: ignore[reportUnknownVariableType]
            if key == "cls" and isinstance(value, type):
                model = _linked_model(value)
                if model is not None:
                    found.add(model)
                continue
            _models_in(value, found, seen)
    elif isinstance(schema, list | tuple):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            _models_in(item, found, seen)


def hidden_field_names(spec: "ActionSpec") -> frozenset[str]:
    """The names of every hidden field of the action's models (computed once per spec)."""
    cached = _cached(_cache, spec)
    if cached is not None:
        return cached
    models: set[Any] = set(spec.record_params.values())
    if spec.resource is not None:
        models.add(spec.resource)
    _models_in(spec.input_model.__pydantic_core_schema__, models, set())
    names: set[str] = set()
    for model in models:
        names |= _hidden_names_of(model)
    return _remember(_cache, spec, frozenset(names))


def _definitions(schema: Any, found: dict[str, Any], seen: set[int]) -> dict[str, Any]:
    """Every node of a core schema that carries a `ref`, by that ref: what a `definition-ref` node
    points at. Pydantic moves a type used more than once (a `type ApiKey = SecretStr` alias given
    to two fields, a recursive model) into the schema's `definitions` and leaves a reference in its
    place, so a field's own schema does not hold its type."""
    if id(schema) in seen:
        return found
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        ref = node.get("ref")
        if isinstance(ref, str):
            found.setdefault(ref, node)
        for value in node.values():
            _definitions(value, found, seen)
    elif isinstance(schema, list | tuple):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            _definitions(item, found, seen)
    return found


def _is_secret_type(
    schema: Any, seen: set[int], definitions: Mapping[str, Any], *, through_fields: bool = False
) -> bool:
    """Whether a field's core schema is, or wraps (list, dict, optional, ...), a pydantic secret,
    following each `definition-ref` to the type it names (`definitions`, from `_definitions`). With
    `through_fields`, a secret in the fields of a model, TypedDict or dataclass inside it counts too.

    `SecretStr`, `SecretBytes` and `Secret` carry their class in an `is-instance` node. A bare
    `Secret[T]` carries none: its only marker is pydantic's own serialiser function, matched by
    name (a pydantic internal, pinned by `test_secret_inputs.py`: the bare `Secret[...]` parameter
    and the `dict[str, Secret[int]]` tests fail loudly if a pydantic upgrade renames it)."""
    if id(schema) in seen:
        return False
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        kind = node.get("type")
        if kind in _FIELD_CONTAINERS and not through_fields:
            return False
        if _marked(node):
            return True
        if kind == "definition-ref":
            target = definitions.get(cast(str, node.get("schema_ref")))
            if target is not None and _is_secret_type(target, seen, definitions, through_fields=through_fields):
                return True
        cls = node.get("cls")
        if isinstance(cls, type) and issubclass(cls, (Secret, SecretStr, SecretBytes)):
            return True
        if getattr(node.get("function"), "__name__", None) == "_serialize_secret":
            return True
        return any(_is_secret_type(value, seen, definitions, through_fields=through_fields) for value in node.values())
    if isinstance(schema, list | tuple):
        items = cast("list[Any] | tuple[Any, ...]", schema)
        return any(_is_secret_type(item, seen, definitions, through_fields=through_fields) for item in items)
    return False


def _alias_names(value: Any) -> set[str]:
    """Every string in an alias: a plain name, an `AliasPath` or the choices of an `AliasChoices`
    (pydantic stores them as a string, a list or a list of lists; path indexes are not strings)."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        names: set[str] = set()
        for item in cast("list[Any]", value):
            names |= _alias_names(item)
        return names
    return set()


def _add_secret_field(entry: Mapping[str, Any], name: str, found: set[str]) -> None:
    """Add a secret field's name, and every alias it is sent or dumped under: the audited inputs
    are keyed as the caller sent them, so an aliased secret would otherwise go out in clear."""
    found.add(name)
    found |= _alias_names(entry.get("validation_alias")) | _alias_names(entry.get("serialization_alias"))


def _secret_fields_in(schema: Any, found: set[str], seen: set[int], definitions: Mapping[str, Any]) -> None:
    """Add to `found` the name of every field in a core schema whose type is a pydantic secret,
    at any depth (the same walk as `_models_in`, over the same resolved schema; the definitions
    are walked where they sit, so each model is seen once)."""
    if id(schema) in seen:
        return
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        kind = node.get("type")
        fields = node.get("fields")
        if kind in ("model-fields", "typed-dict") and isinstance(fields, Mapping):
            for name, entry in fields.items():  # pyright: ignore[reportUnknownVariableType]
                if isinstance(name, str) and _is_secret_type(entry, set(), definitions):
                    _add_secret_field(cast("Mapping[str, Any]", entry), name, found)
        elif kind == "dataclass-args" and isinstance(fields, list):
            for entry in fields:  # pyright: ignore[reportUnknownVariableType]
                name = cast("Mapping[str, Any]", entry).get("name") if isinstance(entry, Mapping) else None
                if isinstance(name, str) and _is_secret_type(entry, set(), definitions):
                    _add_secret_field(cast("Mapping[str, Any]", entry), name, found)
        for value in node.values():
            _secret_fields_in(value, found, seen, definitions)
    elif isinstance(schema, list | tuple):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            _secret_fields_in(item, found, seen, definitions)


def secret_field_names(spec: "ActionSpec") -> frozenset[str]:
    """The names to redact from an action's inputs: every hidden field of its models plus every
    field typed as a pydantic secret anywhere in its input model (computed once per spec)."""
    cached = _cached(_secret_cache, spec)
    if cached is not None:
        return cached
    names = set(hidden_field_names(spec))
    schema = spec.input_model.__pydantic_core_schema__
    _secret_fields_in(schema, names, set(), _definitions(schema, {}, set()))
    return _remember(_secret_cache, spec, frozenset(names))


def _strip(value: Any, names: frozenset[str], seen: set[int]) -> Any:
    """`value` with every key in `names` redacted, through mappings, lists and tuples. `seen` holds
    the containers on the path down (one set, added to and taken from, not a copy per level)."""
    if not isinstance(value, Mapping | list | tuple):
        return value
    marker = id(value)  # pyright: ignore[reportUnknownArgumentType]
    if marker in seen:
        return "[circular]"
    seen.add(marker)
    try:
        if isinstance(value, Mapping):
            return {
                key: REDACTED if key in names else _strip(item, names, seen)
                for key, item in value.items()  # pyright: ignore[reportUnknownVariableType]
            }
        return [_strip(item, names, seen) for item in value]  # pyright: ignore[reportUnknownVariableType]
    finally:
        seen.discard(marker)


def redact_secrets(spec: "ActionSpec", inputs: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of `inputs` with the value of every key named like a secret of the action (see
    `secret_field_names`), at any depth, replaced by `"[redacted]"`; the caller's inputs are left
    unchanged."""
    names = secret_field_names(spec)
    if not names:
        return dict(inputs)
    return _strip(inputs, names, set())


def redact_hidden(spec: "ActionSpec", inputs: Mapping[str, Any]) -> dict[str, Any]:
    """The hidden-field redaction of `inputs` (hidden names only, secret types excluded)."""
    names = hidden_field_names(spec)
    if not names:
        return dict(inputs)
    return _strip(inputs, names, set())


def _strip_names(value: Any, seen: frozenset[int]) -> Any:
    """`value` with the value of every key matching `SENSITIVE_NAME` redacted, through mappings,
    lists and tuples (tuples become lists); other values are kept as they are."""
    if not isinstance(value, Mapping | list | tuple):
        return value
    if id(value) in seen:  # pyright: ignore[reportUnknownArgumentType]
        return "[circular]"
    seen = seen | {id(value)}  # pyright: ignore[reportUnknownArgumentType]
    if isinstance(value, Mapping):
        return {  # pyright: ignore[reportUnknownVariableType]
            key: REDACTED if SENSITIVE_NAME.search(_key_text(key)) else _strip_names(item, seen)  # pyright: ignore[reportUnknownArgumentType]
            for key, item in value.items()  # pyright: ignore[reportUnknownVariableType]
        }
    return [_strip_names(item, seen) for item in value]  # pyright: ignore[reportUnknownVariableType]


def redact_names(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of `inputs` with the value of every key whose name matches `SENSITIVE_NAME`, at any
    depth, replaced by `"[redacted]"`; the caller's inputs are left unchanged."""
    return _strip_names(inputs, frozenset())


def audit_inputs(inputs: Mapping[str, Any], spec: "ActionSpec | None" = None) -> dict[str, Any]:
    """The inputs as every audit sink may see them: the action's secret names (hidden fields of its
    models and its Secret-typed fields, `redact_secrets`, when `spec` is given) and sensitive key
    names redacted."""
    if spec is None:
        return redact_names(inputs)
    return redact_names(redact_secrets(spec, inputs))


# --- the app's personal-data policy (`Bast(audit_redaction=...)`, the `AUDIT_*` settings) ---------------------------

type RedactionMode = Literal["remove", "mask", "hash"]
type AddressMode = Literal["keep", "truncate", "drop"]
type UserAgentMode = Literal["keep", "drop"]

REDACTION_MODES: Final = frozenset(get_args(RedactionMode.__value__))

DEFAULT_AUDIT_REDACTION: Final[Mapping[str, RedactionMode]] = MappingProxyType({"email": "mask", "new_email": "mask"})
"""The personal data both audit logs keep only masked unless the app says otherwise (`Bast(audit_redaction=...)`):
Bast's own address keys. An app's mapping replaces it; extend it with `{**DEFAULT_AUDIT_REDACTION, ...}`."""

_MASK: Final = "***"


@dataclass(frozen=True)
class AuditPrivacy:
    """What the audit log and the change log keep of personal data: the app's listed keys and their modes, the client
    address and the User-Agent. Built once by the app (`Bast.audit_privacy`) and read through `Hooks.audit_privacy`.
    `hash_key` is the key `hash` digests with, derived from APP_KEY by the app (None when no key is hashed)."""

    keys: Mapping[str, RedactionMode] = DEFAULT_AUDIT_REDACTION
    client_address: AddressMode = "truncate"
    user_agent: UserAgentMode = "keep"
    hash_key: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        folded: dict[str, RedactionMode] = {}
        for key, mode in self.keys.items():
            if not isinstance(key, str) or not key.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
                raise ValueError(f"An audit_redaction key must be a non-empty name, not {key!r}")
            if mode not in REDACTION_MODES:
                raise ValueError(f"audit_redaction[{key!r}]: the mode must be remove, mask or hash, not {mode!r}")
            folded[key.casefold()] = mode
        object.__setattr__(self, "keys", MappingProxyType(folded))


_LONGEST_DOMAIN: Final = 253
"""The longest domain DNS allows. What follows the `@` of a longer text is no domain, so it is masked as any text."""


def _masked_value(value: Any) -> Any:
    if not isinstance(value, str):
        return REDACTED
    local, at, domain = value.partition("@")
    if at and local and domain and "@" not in domain and len(domain) <= _LONGEST_DOMAIN:
        return f"{local[0]}{_MASK}@{domain}"
    return f"{_MASK}{value[-2:]}" if len(value) >= 5 else _MASK


def _hashed_value(value: Any, key: bytes | None) -> str:
    if key is None:
        from bast.errors import ConfigurationError

        raise ConfigurationError("audit_redaction hashes a key, and there is no APP_KEY to hash it with")
    stored = storable(value)  # what both logs store, whichever form of it they hold when it is hashed
    text = stored if isinstance(stored, str) else json.dumps(stored, sort_keys=True, separators=(",", ":"), default=str)
    return "hmac:" + hmac.new(key, text.encode(), hashlib.sha256).hexdigest()[:32]


def _personal(value: Any, privacy: AuditPrivacy, seen: set[int]) -> Any:
    if not isinstance(value, Mapping | list | tuple):
        return value
    marker = id(value)  # pyright: ignore[reportUnknownArgumentType]
    if marker in seen:
        return "[circular]"
    seen.add(marker)
    try:
        if isinstance(value, Mapping):
            out: dict[Any, Any] = {}
            for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
                mode = privacy.keys.get(_key_text(key).casefold())  # pyright: ignore[reportUnknownArgumentType]
                if mode is None:
                    out[key] = _personal(item, privacy, seen)
                elif item is None:
                    out[key] = None  # an empty field is no personal data, and must not read as a value
                elif item == REDACTED or mode == "remove":
                    out[key] = REDACTED
                elif mode == "mask":
                    out[key] = _masked_value(item)
                else:
                    out[key] = _hashed_value(item, privacy.hash_key)
            return out
        return [_personal(item, privacy, seen) for item in value]  # pyright: ignore[reportUnknownVariableType]
    finally:
        seen.discard(marker)


def redact_personal(value: Any, privacy: AuditPrivacy) -> Any:
    """A copy of `value` with the value of every key the app listed (`privacy.keys`, matched by exact name ignoring
    case), at any depth through mappings and lists, removed, masked or hashed; tuples become lists. A value already
    `"[redacted]"` stays so. Secrets are redacted before this (`audit_inputs`), and win."""
    if not privacy.keys:
        return value
    return _personal(value, privacy, set())


_OCTET: Final = "(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])"
_IPV4: Final = re.compile(rf"((?:{_OCTET}\.){{3}}){_OCTET}")
"""An IPv4 address as it is ordinarily written, its first three parts captured with their last dot. Matches only what
`ipaddress` accepts, so no leading zero and only ASCII digits: any other text is left to `ipaddress`."""


def stored_address(address: str | None, mode: AddressMode) -> str | None:
    """What an entry keeps of the caller's address: all of it (`keep`), none (`drop`), or its network (`truncate`:
    IPv4 /24, IPv6 /48, an IPv4-mapped address as IPv4, a 6to4 address with its IPv4 address's /24; a value that is no IP address is not kept)."""
    if address is None or mode == "keep":
        return address
    if mode == "drop":
        return None
    # Nearly every caller, once an entry: parsing it is slow. An address object, never declared, was always taken too.
    if isinstance(address, str) and (plain := _IPV4.fullmatch(address)) is not None:  # pyright: ignore[reportUnnecessaryIsInstance]
        return f"{plain[1]}0"
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour is not None:
        # 6to4 (2002::/16) carries the whole client IPv4 address in the /48 that would be kept: keep its /24.
        network = int(ipaddress.ip_network(f"{ip.sixtofour}/24", strict=False).network_address)
        return str(ipaddress.IPv6Address((0x2002 << 112) | (network << 80)))
    prefix = 24 if isinstance(ip, ipaddress.IPv4Address) else 48
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False).network_address)


def stored_user_agent(agent: str | None, mode: UserAgentMode) -> str | None:
    """What a change log entry keeps of the caller's `User-Agent`."""
    return None if mode == "drop" else agent


# --- values a database's JSON refuses --------------------------------------------------------------


_SURROGATE: Final = re.compile("[\ud800-\udfff]")
_UNSTORABLE: Final = re.compile("[\x00\ud800-\udfff]")
UNREADABLE: Final = "[not JSON]"
"""The audited form of an input that cannot be written as JSON at all (bytes that are not UTF-8 text)."""


def number_text(value: int | float) -> str:
    """`value` as text: a whole number too long for Python to write in decimal (`sys.get_int_max_str_digits`) in
    hexadecimal."""
    try:
        return str(value)
    except ValueError:
        return f"{value:#x}"


def _key_text(key: Any) -> str:
    return number_text(key) if isinstance(key, int) else str(key)


def storable(value: Any) -> Any:
    """`value`, plain JSON, as every database's JSON takes it. PostgreSQL refuses a NUL character; it, MySQL and
    MariaDB refuse a lone surrogate, a NaN and an infinity; MySQL a whole number past the float range. The characters
    are written out as their escapes (`\\u0000`, `\\ud800`), in keys too, and the numbers as text (`"nan"`, `"inf"`, the
    digits). Two values can so become one text: compare and redact first, and call this last."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _storable_text(value)
    if isinstance(value, int | float):
        try:
            return value if math.isfinite(value) else str(value)
        except OverflowError:  # a whole number no float can hold
            return number_text(value)
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        copies: dict[str, int] = {}
        for key, item in cast("dict[Any, Any]", value).items():
            # Only an app's own `audit_record` call has a key that is no text: `json` writes those left.
            name = number_text(key) if type(key) is int else key
            if isinstance(name, str):
                name = _unused(_storable_text(name), out, copies)
            out[name] = storable(item)
        return out
    if isinstance(value, list | tuple):
        return [storable(item) for item in cast("list[Any]", value)]
    return value


def _storable_text(text: str) -> str:
    if text.isascii() and "\0" not in text:
        return text
    return _UNSTORABLE.sub(lambda found: f"\\u{ord(found[0]):04x}", text)


def _unused(name: str, taken: Mapping[str, Any], copies: dict[str, int]) -> str:
    """`name`, or `name (2)`, `name (3)`... when another key of the same mapping is stored under it, so that none is
    lost. `copies` is how many each name has so far: a caller can send thousands that become the same text."""
    unused = name
    while unused in taken:
        copies[name] = copies.get(name, 1) + 1
        unused = f"{name} ({copies[name]})"
    return unused


# --- what an entry keeps of a large value ----------------------------------------------------------


KEPT_LENGTH: Final = 10_000
"""The most characters an entry keeps of one input, a changed column or an event's mapping, its marks included."""
KEPT_TEXT_LENGTH: Final = 1_000
"""The characters an entry keeps of a text or a key of an input longer than `KEPT_LENGTH`."""
KEPT_LEVELS: Final = 20
"""The levels of lists and mappings an entry keeps."""
TOO_DEEP: Final = "[nested too deep]"
_MORE: Final = "[more]"
_MARK_ROOM: Final = 60
"""Characters held back in each open list or mapping for the mark of what is left out of it."""


class _TooLarge(Exception):
    """The value does not fit whole."""


def kept(value: Any) -> Any:
    """What an entry of either log keeps of `value`, plain JSON already compared, redacted, masked and hashed (a cut
    must never come first): its `storable` form, bounded.

    Up to `KEPT_LENGTH` characters it is whole. A larger one keeps that many: its texts and keys keep their first
    `KEPT_TEXT_LENGTH` characters and say their length, and a list or mapping with no room left says how many items or
    keys are left out. Nesting stops at `KEPT_LEVELS` either way. Characters are counted in that form (a NUL is
    the six of its escape), with the quotes, separators and brackets of JSON, but not the quotes of a text on its own, nor
    the escapes JSON adds (a quote, a control character).

    Two walks at most, each of which stops at the limit, so a huge value costs no more than one just over it."""
    room = KEPT_LENGTH + 2 if isinstance(value, str) else KEPT_LENGTH
    try:
        return _Cut(room, whole=True).value(value, 0)
    except _TooLarge:
        return _Cut(room, whole=False).value(value, 0)


def kept_each(values: Mapping[str, Any]) -> dict[str, Any]:
    """`values` with each one bounded on its own (`kept`), so a large one takes no room from the others: an action's
    inputs, a row's columns. The names are the app's, not a caller's: they are only made storable, neither cut nor
    counted. A mapping whose keys a caller chooses goes through `kept` as a whole."""
    out: dict[str, Any] = {}
    copies: dict[str, int] = {}
    for name, value in values.items():
        out[_unused(_storable_text(name), out, copies)] = kept(value)
    return out


class _Cut:
    """One walk of `kept`. `room` is the characters left: under 0, the value just walked does not fit, and the list or
    mapping it is in leaves it out. A `whole` walk raises `_TooLarge` there instead."""

    __slots__ = ("room", "whole")

    def __init__(self, room: int, *, whole: bool) -> None:
        self.room = room
        self.whole = whole

    def value(self, value: Any, level: int) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict | list | tuple):
            if level == KEPT_LEVELS:
                return self.text(TOO_DEEP)
            self.spend(2 if self.whole else 2 + _MARK_ROOM)
            if self.room < 0:
                return None
            if isinstance(value, dict):
                return self.mapping(cast("dict[Any, Any]", value), level)
            return self.items(cast("list[Any]", value), level)
        stored = storable(value)
        if isinstance(stored, str):  # a number no database's JSON takes
            return self.text(stored)
        self.spend(len(str(stored)))
        return stored

    def spend(self, length: int) -> None:
        self.room -= length
        if self.whole and self.room < 0:
            raise _TooLarge

    def text(self, text: str) -> str:
        stored = self.cut(text)
        self.spend(len(stored) + 2)
        return stored

    def cut(self, text: str) -> str:
        """`text` as it is stored. It is cut before its characters are written as escapes, so none is split."""
        if self.whole:
            if len(text) > self.room:
                raise _TooLarge  # before its characters are read
            return _storable_text(text)
        if len(text) <= KEPT_TEXT_LENGTH:
            return _storable_text(text)
        return f"{_storable_text(text[:KEPT_TEXT_LENGTH])}... [{len(text):,} characters]"

    def mapping(self, value: dict[Any, Any], level: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        copies: dict[str, int] = {}
        for key, item in value.items():
            before = self.room
            name = _unused(self.cut(_key_text(key)), out, copies)
            self.spend(len(name) + (6 if out else 4))
            stored = self.value(item, level + 1) if self.room >= 0 else None
            if self.room < 0:
                self.room = before
                break
            out[name] = stored
        if left := len(value) - len(out):
            out[_unused(_MORE, out, copies)] = f"{left:,} more {'key' if left == 1 else 'keys'}"
        elif not self.whole:
            self.room += _MARK_ROOM
        return out

    def items(self, value: list[Any] | tuple[Any, ...], level: int) -> list[Any]:
        out: list[Any] = []
        for item in value:
            before = self.room
            if out:
                self.spend(2)
            stored = self.value(item, level + 1) if self.room >= 0 else None
            if self.room < 0:
                self.room = before
                break
            out.append(stored)
        if left := len(value) - len(out):
            out.append(f"[{left:,} more {'item' if left == 1 else 'items'}]")
        elif not self.whole:
            self.room += _MARK_ROOM
        return out


def dump_inputs(validated: BaseModel) -> dict[str, Any]:
    """An action's validated inputs as JSON for the audit log: `model_dump(mode="json")`, which never fails and keeps
    what that call does not. It raises for a lone surrogate in a key (or replaces it, so that two keys become one):
    those characters alone go through it as others, and come back in the dump. It writes a NaN or an infinity of an
    untyped value as null: named in the dump afterwards. So every value keeps its type and its key its name, and the
    app's own serializers (which may mask a value) work as they do without them. A field that cannot be dumped at all
    is `UNREADABLE`, and the others are kept."""
    keys = _Swapped()
    given = keys.swap(validated)
    dumped = keys.put_back(_dump(given))
    if keys.found_number:  # which nulls stand for a number: those a finite number would not leave null
        dumped = _name_numbers(given, dumped, keys.put_back(_dump(_Swapped(finite=True).swap(given))), keys)
    return dumped


def _dump(model: BaseModel) -> dict[str, Any]:
    try:
        return model.model_dump(mode="json")
    except ValueError:  # pydantic's serialization error and `UnicodeError` are both one
        return {name: _dump_field(model, name) for name in type(model).model_fields}


def _dump_field(model: BaseModel, name: str) -> Any:
    try:
        return model.model_dump(mode="json", warnings=False, include={name}).get(name)
    except ValueError:
        return UNREADABLE


_CARRIED: Final = frozenset({str, int, bool, type(None)})
"""The types whose values pydantic's JSON dump carries as they are: skipped inline, since a caller can send many."""


class _Swapped:
    """What one dump goes through with: its lone surrogates in keys, each written as a mark no caller can guess and one more character, all
    of them private-use ones: like a surrogate, no letter or digit, so a key's name reads the same beside them.
    With `finite`, it swaps numbers that are not finite for a finite one instead (which one does not matter)."""

    def __init__(self, *, finite: bool = False) -> None:
        self.found_number = False
        self._finite = finite
        self._mark = ""

    def swap(self, value: Any) -> Any:
        """`value` with its keys swapped, looking into dicts, lists, tuples, deques, models and dataclasses: a copy
        down to each, or `value` itself when there is nothing to swap. The action's own values are never changed."""
        if value is None or isinstance(value, str | int):
            return value
        if isinstance(value, float):
            if math.isfinite(value):
                return value
            self.found_number = True
            return 1.5 if self._finite else value
        if isinstance(value, dict):
            mapping = cast("dict[Any, Any]", value)
            items = [(self._key(key), item if type(item) in _CARRIED else self.swap(item)) for key, item in mapping.items()]
            same = all(a is c and b is d for (a, b), (c, d) in zip(items, mapping.items(), strict=True))
            return mapping if same else dict(items)
        if isinstance(value, list | tuple | deque):
            sequence = cast("list[Any]", value)
            if _CARRIED.issuperset(map(type, sequence)):
                return sequence
            swapped = [item if type(item) in _CARRIED else self.swap(item) for item in sequence]
            if all(map(is_, swapped, sequence)):
                return sequence
            if isinstance(value, list):
                return swapped
            make: Any = getattr(cast("Any", value), "_make", deque if isinstance(value, deque) else tuple)  # a named tuple stays one
            return make(swapped)
        if isinstance(value, BaseModel):
            return self._model(value)
        if is_dataclass(value) and not isinstance(value, type):
            names = [each.name for each in fields(value) if hasattr(value, each.name)]
            changed = {name: new for name in names if (new := self.swap(old := getattr(value, name))) is not old}
            if not changed:
                return value
            twin = copy(value)
            for name, new in changed.items():
                object.__setattr__(twin, name, new)  # a frozen one too
            return twin
        return value

    def _key(self, key: Any) -> Any:
        if self._finite or not isinstance(key, str) or key.isascii() or not _SURROGATE.search(key):
            return key
        if not self._mark:
            self._mark = "".join(chr(0x100000 + secrets.randbelow(0xF000)) for _ in range(8))
        return _SURROGATE.sub(lambda found: self._mark + chr(ord(found[0]) - 0xD800 + 0x10F000), key)

    def _model(self, model: BaseModel) -> BaseModel:
        changed: dict[str, Any] = {}
        for name, old in model.__dict__.items():
            if type(old) not in _CARRIED and (new := self.swap(old)) is not old:
                changed[name] = new
        extra = self.swap(model.__pydantic_extra__)
        if not changed and extra is model.__pydantic_extra__:
            return model
        twin = model.model_copy(update=changed)
        object.__setattr__(twin, "__pydantic_extra__", extra)
        return twin

    def put_back(self, value: Any) -> Any:
        """The surrogates back in a dump, in text too: a serializer may have written a key into it."""
        if not self._mark:
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(key): self.put_back(item) for key, item in cast("dict[str, Any]", value).items()}
        if isinstance(value, list):
            return [self.put_back(item) for item in cast("list[Any]", value)]
        return value

    def text(self, text: str) -> str:
        if not self._mark or self._mark not in text:
            return text
        # Only what `_key` wrote: a serializer may have cut the key after the mark.
        return re.sub(f"{self._mark}([\U0010F000-\U0010F7FF])", lambda found: chr(ord(found[1]) - 0x10F000 + 0xD800), text)


def _name_numbers(given: Any, dumped: Any, finite: Any, keys: _Swapped) -> Any:
    """`dumped`, the dump of `given`, with a NaN or an infinity in place of the null pydantic wrote for it. `finite` is
    the dump with finite numbers instead: a null there too is the app's own serializer's, and stays."""
    if dumped is None:
        lost = isinstance(given, float) and not math.isfinite(given) and finite is not None
        return given if lost else None
    if isinstance(given, RootModel):
        return _name_numbers(cast("RootModel[Any]", given).root, dumped, finite, keys)
    if isinstance(dumped, dict) and isinstance(finite, dict):
        out, probe = cast("dict[str, Any]", dumped), cast("dict[str, Any]", finite)
        held: dict[Any, Any]
        if isinstance(given, dict):
            held = cast("dict[Any, Any]", given)
        elif isinstance(given, BaseModel):
            held = {**given.__dict__, **(given.__pydantic_extra__ or {})}
        elif is_dataclass(given):
            held = {each.name: getattr(given, each.name, None) for each in fields(given)}
        else:
            return out
        # A name the dump does not have (an alias, an enum, a date) is the one at its place, when nothing else changed.
        names = list(out) if len(out) == len(held) else None
        for place, (key, item) in enumerate(held.items()):
            if type(item) in _CARRIED:
                continue
            name = keys.text(_key_text(key))
            if name not in out and names is not None:
                name = names[place]
            if name in out and name in probe:
                out[name] = _name_numbers(item, out[name], probe[name], keys)
        return out
    if isinstance(given, list | tuple | deque) and isinstance(dumped, list) and isinstance(finite, list):
        items, each, probes = cast("list[Any]", given), cast("list[Any]", dumped), cast("list[Any]", finite)
        if len(items) == len(each) == len(probes):
            return [_name_numbers(*three, keys) for three in zip(items, each, probes, strict=True)]
    return cast("Any", dumped)


# --- what `split_inputs` needs to know about a job's input schema -----------------------------------


@dataclass(frozen=True)
class InputPlan:
    """What `bast.jobs.job.split_inputs` needs to know about an action's input schema, worked out once
    per spec (`input_plan`)."""

    inert: bool
    """No value of these inputs can be a secret (`inert_inputs`): their JSON dump is the public copy."""
    revealed_by: str | None
    """The name of a field holding a pydantic secret, or a model with a hidden field, under a serializer
    of the developer's own, which may dump it as plain text or reshape it, where nothing would know
    to redact it: such inputs are refused."""
    hidden: frozenset[str]
    """Every hidden name of the action's models: redacted by name wherever the walk cannot tell which
    model a mapping stands for (over-redacting is safe)."""
    top: frozenset[str]
    """The hidden names of the action's resource and record parameters' models: a top-level input may
    stand for one of their fields, so those names are redacted at the top level."""
    by_class: Mapping[type, frozenset[str]]
    """The hidden fields of every class in the input schema (none for a class that is no Model's)."""
    serialized: Mapping[type, frozenset[str]]
    """For each model in the input schema (the input model included), the fields whose type carries a
    serializer of the developer's own (`serialized_fields`): it may reorder or reshape what it dumps, so
    the walk does not pair such a field with its validated value by position. No secret type or
    hidden-field model sits below one (`revealed_by`); one passed in an untyped place there is refused
    when the inputs are split."""
    serialized_models: frozenset[type]
    """The models in the input schema that dump through a serializer of the developer's own as a whole
    (`serialized_model`)."""
    plain_classes: frozenset[type]
    """The pydantic models in the input schema whose own schema is inert (as `inert_inputs` judges a
    spec's): an instance of one, dumped by its schema, holds no secret, so the walk skips it."""


def input_plan(spec: "ActionSpec") -> InputPlan:
    """The action's `InputPlan` (computed once per spec, held like the name caches)."""
    cached = _cached(_plan_cache, spec)
    if cached is not None:
        return cached
    schema = spec.input_model.__pydantic_core_schema__
    hidden = hidden_field_names(spec)
    top: set[str] = set()
    for model in {*spec.record_params.values(), *([spec.resource] if spec.resource is not None else [])}:
        top |= _hidden_names_of(model)
    classes: set[type] = set()
    _classes_in(schema, classes, set())
    definitions = _definitions(schema, {}, set())
    plan = InputPlan(
        inert=not hidden and _plain_schema(schema, set()),
        revealed_by=_revealing_field(schema, definitions, None, set()),
        hidden=hidden,
        top=frozenset(top),
        by_class={cls: hidden_names_of_class(cls) for cls in classes},
        serialized={cls: serialized_fields(cls) for cls in {*classes, spec.input_model}},
        serialized_models=frozenset(cls for cls in {*classes, spec.input_model} if serialized_model(cls)),
        plain_classes=frozenset(cls for cls in classes if _plain_model(cls)),
    )
    return _remember(_plan_cache, spec, plan)


def serialized_fields(cls: type) -> frozenset[str]:
    """The fields of a pydantic model (by name and by alias) whose own type carries a serializer of the
    developer's own: on the field, or anywhere down its type short of another model's fields (a nested
    model's `model_serializer` counts; its fields are that model's own). Empty for anything else."""
    schema: Any = getattr(cls, "__pydantic_core_schema__", None)
    model_fields: Any = getattr(cls, "__pydantic_fields__", None)
    if _node(schema) is None or _node(model_fields) is None:
        return frozenset()
    definitions = _definitions(schema, {}, set())
    fields: Any = None
    node: Any = schema
    seen: set[int] = set()
    while fields is None:  # down to the model's own fields
        current = _node(node)
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        kind = current.get("type")
        if kind == "model-fields":
            fields = current.get("fields")
        elif kind == "definition-ref":
            node = definitions.get(cast(str, current.get("schema_ref")))
        else:
            node = current.get("schema")
    if not isinstance(fields, Mapping):
        return frozenset()
    names: set[str] = set()
    for name, entry in cast("Mapping[str, Any]", fields).items():
        if _own_serializer(entry, definitions, set()):
            names.add(name)
            info = cast("Mapping[str, Any]", model_fields).get(name)
            for alias in (getattr(info, "alias", None), getattr(info, "serialization_alias", None)):
                if isinstance(alias, str):
                    names.add(alias)
    return frozenset(names)


def serialized_model(cls: type) -> bool:
    """Whether a pydantic model dumps through a serializer of the developer's own as a whole: a
    `model_serializer` (plain or wrap) on the class, or a `RootModel` whose root type carries one. Its
    dump may then reshape everything it holds."""
    schema: Any = getattr(cls, "__pydantic_core_schema__", None)
    if _node(schema) is None:
        return False
    definitions = _definitions(schema, {}, set())
    node: Any = schema
    seen: set[int] = set()
    while True:  # down to the model's own node
        current = _node(node)
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        kind = current.get("type")
        if kind == "model":
            serialization = _node(current.get("serialization"))
            if serialization is not None and getattr(serialization.get("function"), "__name__", None) not in _SECRET_SERIALIZERS:
                return True
            # a RootModel's node holds its root type directly, not as a field
            return bool(current.get("root_model")) and _own_serializer(current.get("schema"), definitions, set())
        node = definitions.get(cast(str, current.get("schema_ref"))) if kind == "definition-ref" else current.get("schema")
    return False


def _node(value: Any) -> Mapping[str, Any] | None:
    """`value` as a core schema node, or None if it is not a mapping."""
    return cast("Mapping[str, Any]", value) if isinstance(value, Mapping) else None


def _own_serializer(schema: Any, definitions: Mapping[str, Any], seen: set[int]) -> bool:
    """Whether a core schema holds (through `definition-ref`s) a node with a serializer other than
    pydantic's own secret serializers, short of a pydantic model's fields: a model's own serializer
    counts, but its fields are judged as that model's (`serialized_fields`)."""
    if id(schema) in seen:
        return False
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        kind = node.get("type")
        if isinstance(kind, str):
            serialization = node.get("serialization")
            if isinstance(serialization, Mapping) and getattr(
                cast("Mapping[str, Any]", serialization).get("function"), "__name__", None
            ) not in _SECRET_SERIALIZERS:
                return True
            if kind == "definition-ref":
                target = definitions.get(cast(str, node.get("schema_ref")))
                return target is not None and _own_serializer(target, definitions, seen)
            if kind == "model":  # the instance is walked as a model, field by field
                return False
        return any(_own_serializer(value, definitions, seen) for key, value in node.items() if key != "metadata")
    if isinstance(schema, list | tuple):
        return any(_own_serializer(item, definitions, seen) for item in cast("list[Any] | tuple[Any, ...]", schema))
    return False


def _plain_model(cls: type) -> bool:
    """Whether `cls` is a pydantic model whose core schema is inert: plain nodes only, and no model in it
    with a hidden field."""
    schema = getattr(cls, "__pydantic_core_schema__", None)
    if not isinstance(schema, Mapping) or not _plain_schema(schema, set()):
        return False
    models: set[Any] = set()
    _models_in(schema, models, set())
    return not any(_hidden_names_of(model) for model in models)


def inert_inputs(spec: "ActionSpec") -> bool:
    """Whether no value of the action's inputs can be a secret, proven from its input model's core
    schema: no hidden field anywhere, every node a plain value type (`_PLAIN_NODES`), and nothing that
    lets a function choose a value (a validator, a serializer, a computed field, an extra field, a
    default factory other than an empty container's). Pydantic dumps by the declared schema, not by
    the runtime type, so a secret object cannot reach such a dump. Anything unknown is not inert, and
    the inputs are walked (fail closed)."""
    return input_plan(spec).inert


def hidden_names_of_class(cls: type) -> frozenset[str]:
    """The hidden fields of the Model `cls` stands for (`_linked_model`); none if it stands for none."""
    model = _linked_model(cls)
    return frozenset(_hidden_names_of(model)) if model is not None else frozenset()


def _classes_in(schema: Any, found: set[type], seen: set[int]) -> None:
    """Add to `found` every class a core schema names under `cls` (the same walk as `_models_in`)."""
    if id(schema) in seen:
        return
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        for key, value in schema.items():  # pyright: ignore[reportUnknownVariableType]
            if key == "cls" and isinstance(value, type):
                found.add(value)
                continue
            _classes_in(value, found, seen)
    elif isinstance(schema, list | tuple):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            _classes_in(item, found, seen)


_PLAIN_NODES: Final = frozenset({
    "model", "model-fields", "model-field", "typed-dict", "typed-dict-field", "str", "int", "float", "bool",
    "none", "nullable", "list", "tuple", "dict", "set", "frozenset", "union", "tagged-union", "literal",
    "enum", "date", "datetime", "time", "timedelta", "uuid", "url", "multi-host-url", "decimal", "bytes",
    "default", "definitions", "definition-ref", "lax-or-strict", "chain",
})  # fmt: skip
"""Core schema node types that only ever hold a plain value, or plain values inside them. Not here,
so never inert: `any` and `object`, `is-instance` (the secret classes), every `function-*` node, a
dataclass, and any type a future pydantic adds."""

_FUNCTION_KEYS: Final = ("serialization", "function", "extras_schema")
"""Node keys through which a function, or an extra field of any type, could put a secret in a dump."""

_NOT_SCHEMA: Final = frozenset({"metadata", "default", "expected", "members", "cls", "ref", "schema_ref", "config"})
"""Keys of a node that hold values, classes or settings rather than schemas (a default is checked on
its own; a literal's or an enum's values are never secrets)."""

_LEAF_DEFAULTS: Final = (str, int, float, bool, type(None))
_EMPTY_DEFAULTS: Final = (list, dict, set, frozenset, tuple)


def _plain_schema(schema: Any, seen: set[int]) -> bool:
    """Whether every node of a core schema is on `_PLAIN_NODES`, with no function, extra field,
    computed field or default that could hold a secret (see `inert_inputs`)."""
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        if id(node) in seen:
            return True
        seen.add(id(node))
        kind = node.get("type")
        if not isinstance(kind, str):  # not a node: a model's fields by name, a tagged union's choices
            return all(_plain_schema(value, seen) for value in node.values())
        if kind not in _PLAIN_NODES or any(key in node for key in _FUNCTION_KEYS) or node.get("computed_fields"):
            return False
        if _marked(node):  # a secret kept as plain text (`SecretText`)
            return False
        config = node.get("config")
        if node.get("extra_behavior") == "allow" or (
            isinstance(config, Mapping) and cast("Mapping[str, Any]", config).get("extra_fields_behavior") == "allow"
        ):
            return False
        if kind == "default" and not _plain_default(node):
            return False
        return all(_plain_schema(value, seen) for key, value in node.items() if key not in _NOT_SCHEMA)
    if isinstance(schema, list | tuple):
        return all(_plain_schema(item, seen) for item in schema)  # pyright: ignore[reportUnknownVariableType]
    return True


def _plain_default(node: Mapping[str, Any]) -> bool:
    """Whether a `default` node's default is plain: pydantic does not validate a default, so a secret
    given as one would be dumped as it is."""
    factory = node.get("default_factory")
    if factory is not None and factory not in _EMPTY_DEFAULTS:
        return False
    if "default" not in node:
        return True
    value = node["default"]
    return type(value) in _LEAF_DEFAULTS or (type(value) in _EMPTY_DEFAULTS and not value)


_SECRET_SERIALIZERS: Final = frozenset({"_serialize_secret", "_serialize_secret_field"})
"""The names of pydantic's own serializers of `Secret`, `SecretStr` and `SecretBytes`, which dump a
secret as itself in Python mode (pydantic internals, pinned by the serializer tests)."""


def _holds_hidden_model(schema: Any, definitions: Mapping[str, Any], seen: set[int]) -> bool:
    """Whether a core schema names, at any depth (through `definition-ref`s), a class standing for a
    Model with a hidden field."""
    if id(schema) in seen:
        return False
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        cls = node.get("cls")
        if isinstance(cls, type) and hidden_names_of_class(cls):
            return True
        if node.get("type") == "definition-ref":
            target = definitions.get(cast(str, node.get("schema_ref")))
            if target is not None and _holds_hidden_model(target, definitions, seen):
                return True
        return any(_holds_hidden_model(value, definitions, seen) for key, value in node.items() if key != "metadata")
    if isinstance(schema, list | tuple):
        return any(_holds_hidden_model(item, definitions, seen) for item in cast("list[Any] | tuple[Any, ...]", schema))
    return False


def _revealing_field(schema: Any, definitions: Mapping[str, Any], field: str | None, seen: set[int]) -> str | None:
    """The first field (the innermost field name above it) where a node with a serializer other than
    pydantic's own holds a pydantic secret or a model with a hidden field: a `field_serializer`, a
    `PlainSerializer`, a `WrapSerializer` or a `model_serializer` may dump it as plain text, reorder it
    or rename its keys, where the walk could neither see nor place what to redact."""
    if id(schema) in seen:
        return None
    seen.add(id(schema))
    if isinstance(schema, Mapping):
        node = cast("Mapping[str, Any]", schema)
        kind = node.get("type")
        serialization = node.get("serialization") if isinstance(kind, str) else None
        if (
            isinstance(serialization, Mapping)
            and getattr(cast("Mapping[str, Any]", serialization).get("function"), "__name__", None)
            not in _SECRET_SERIALIZERS
            and (
                _is_secret_type(node, set(), definitions, through_fields=True)
                or _holds_hidden_model(node, definitions, set())
            )
        ):
            cls = node.get("cls")
            return field or (cls.__name__ if isinstance(cls, type) else "inputs")
        fields = node.get("fields")
        if kind in ("model-fields", "typed-dict") and isinstance(fields, Mapping):
            for name, entry in cast("Mapping[str, Any]", fields).items():
                found = _revealing_field(entry, definitions, name, seen)
                if found is not None:
                    return found
        elif kind == "dataclass-args" and isinstance(fields, list):
            for entry in cast("list[Any]", fields):
                name = cast("Mapping[str, Any]", entry).get("name") if isinstance(entry, Mapping) else None
                found = _revealing_field(entry, definitions, name if isinstance(name, str) else field, seen)
                if found is not None:
                    return found
        for key, value in node.items():
            if key != "metadata":
                found = _revealing_field(value, definitions, field, seen)
                if found is not None:
                    return found
    elif isinstance(schema, list | tuple):
        for item in cast("list[Any] | tuple[Any, ...]", schema):
            found = _revealing_field(item, definitions, field, seen)
            if found is not None:
                return found
    return None
