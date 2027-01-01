"""Bast 2.0: define your domain once, serve it as REST, GraphQL and AI tools.

The names below are loaded on first use (module `__getattr__`), so `import bast` costs only the
kernel: a feature module's code (SQLAlchemy behind `Model`, for example) is imported only when an
app uses one of its names.
"""

import importlib
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from bast._context import Actor, Context, context, system
    from bast.actions import Action, ActionSpec, ExtraInput
    from bast._redaction import DEFAULT_AUDIT_REDACTION
    from bast.app import Bast
    from bast.audit import AuditEntry
    from bast.change_log import ChangeEntry, record_event
    from bast.auth.stamps import CreatedBy, UserStamps
    from bast.errors import (
        BastError,
        ConfigurationError,
        CredentialExpired,
        InvalidInput,
        MissingContextError,
        NotFound,
        PolicyDenied,
        RateLimited,
        RelationNotLoaded,
        TransactionRolledBack,
        Unauthenticated,
    )
    from bast.error_reports import report_error
    from bast.events import on
    from bast.jobs import Job, Schedule, daily, every_minutes, hourly, monthly, weekly
    from bast._action_chain import ActionMiddleware, CallNext
    from bast._after_actions import AfterAction, Finished
    from bast.middleware import ActionCall, Middleware
    from bast.models import AppendOnly, ChangeLogged, Check, HasMany, Index, Lower, Model, SoftDelete, Trigger, append_only_lifted, field
    from bast.models.query import OffsetPage, Page, Q, Query
    from bast.models.related_sort import Related
    from bast.output_types import graphql_name
    from bast.notifications import InAppContent, MailContent, Notification, notify
    from bast.pipeline import run_action
    from bast.policies import policy, scope
    from bast.problems import ErrorCodes, Problem, UserError, user_errors
    from bast.rate_limits import RateLimit, RateLimitResult
    from bast.settings import Settings
    from bast.types import BigInt, Id
    from bast.uploads import Accept, Upload

__version__ = "2.0.0a1"

# Each public name and the module it comes from.
_EXPORTS: Final[dict[str, str]] = {
    "Accept": "bast.uploads",
    "Action": "bast.actions",
    "ActionCall": "bast.middleware",
    "ActionMiddleware": "bast._action_chain",
    "ActionSpec": "bast.actions",
    "AfterAction": "bast._after_actions",
    "Actor": "bast._context",
    "AppendOnly": "bast.models",
    "AuditEntry": "bast.audit",
    "DEFAULT_AUDIT_REDACTION": "bast._redaction",
    "ChangeEntry": "bast.change_log",
    "record_event": "bast.change_log",
    "Bast": "bast.app",
    "BastError": "bast.errors",
    "BigInt": "bast.types",
    "CallNext": "bast._action_chain",
    "Check": "bast.models",
    "ConfigurationError": "bast.errors",
    "CreatedBy": "bast.auth.stamps",
    "CredentialExpired": "bast.errors",
    "Context": "bast._context",
    "ExtraInput": "bast.actions",
    "Finished": "bast._after_actions",
    "ErrorCodes": "bast.problems",
    "HasMany": "bast.models",
    "Id": "bast.types",
    "InAppContent": "bast.notifications",
    "Index": "bast.models",
    "InvalidInput": "bast.errors",
    "Job": "bast.jobs",
    "Lower": "bast.models",
    "MailContent": "bast.notifications",
    "Middleware": "bast.middleware",
    "MissingContextError": "bast.errors",
    "Model": "bast.models",
    "NotFound": "bast.errors",
    "Notification": "bast.notifications",
    "OffsetPage": "bast.models.query",
    "Page": "bast.models.query",
    "PolicyDenied": "bast.errors",
    "Problem": "bast.problems",
    "Q": "bast.models.query",
    "Query": "bast.models.query",
    "RateLimit": "bast.rate_limits",
    "RateLimitResult": "bast.rate_limits",
    "RateLimited": "bast.errors",
    "Related": "bast.models.related_sort",
    "RelationNotLoaded": "bast.errors",
    "Schedule": "bast.jobs",
    "Settings": "bast.settings",
    "SoftDelete": "bast.models",
    "ChangeLogged": "bast.models",
    "TransactionRolledBack": "bast.errors",
    "Trigger": "bast.models",
    "Unauthenticated": "bast.errors",
    "Upload": "bast.uploads",
    "UserError": "bast.problems",
    "UserStamps": "bast.auth.stamps",
    "append_only_lifted": "bast.models",
    "context": "bast._context",
    "daily": "bast.jobs",
    "every_minutes": "bast.jobs",
    "field": "bast.models",
    "graphql_name": "bast.output_types",
    "hourly": "bast.jobs",
    "monthly": "bast.jobs",
    "notify": "bast.notifications",
    "on": "bast.events",
    "policy": "bast.policies",
    "report_error": "bast.error_reports",
    "run_action": "bast.pipeline",
    "scope": "bast.policies",
    "system": "bast._context",
    "user_errors": "bast.problems",
    "weekly": "bast.jobs",
}


# Modules backed by the database extra (SQLAlchemy): importing one without it names the extra to install.
_DATABASE_MODULES: Final[frozenset[str]] = frozenset(
    {"bast.models", "bast.models.query", "bast.audit", "bast.auth.stamps"}
)


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'bast' has no attribute {name!r}")
    try:
        imported = importlib.import_module(module)
    except ImportError as exc:
        if module not in _DATABASE_MODULES:
            raise
        from bast.errors import ConfigurationError

        raise ConfigurationError(
            f"bast.{name} needs the database extra ({exc}): pip install 'Bast[database]'"
        ) from exc
    value = getattr(imported, name)
    globals()[name] = value  # later lookups skip this function
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *_EXPORTS])


__all__ = [
    "Accept",
    "Action",
    "ActionCall",
    "ActionMiddleware",
    "ActionSpec",
    "AfterAction",
    "Actor",
    "AppendOnly",
    "AuditEntry",
    "DEFAULT_AUDIT_REDACTION",
    "Bast",
    "BastError",
    "BigInt",
    "CallNext",
    "ChangeEntry",
    "ChangeLogged",
    "Check",
    "ConfigurationError",
    "CreatedBy",
    "CredentialExpired",
    "Context",
    "ErrorCodes",
    "ExtraInput",
    "Finished",
    "HasMany",
    "Id",
    "InAppContent",
    "Index",
    "InvalidInput",
    "Job",
    "Lower",
    "MailContent",
    "Middleware",
    "MissingContextError",
    "Model",
    "NotFound",
    "Notification",
    "OffsetPage",
    "Page",
    "PolicyDenied",
    "Problem",
    "Q",
    "Query",
    "RateLimit",
    "RateLimitResult",
    "RateLimited",
    "Related",
    "RelationNotLoaded",
    "Schedule",
    "Settings",
    "SoftDelete",
    "TransactionRolledBack",
    "Trigger",
    "Unauthenticated",
    "Upload",
    "UserError",
    "UserStamps",
    "__version__",
    "append_only_lifted",
    "context",
    "daily",
    "every_minutes",
    "field",
    "graphql_name",
    "hourly",
    "monthly",
    "notify",
    "on",
    "policy",
    "record_event",
    "report_error",
    "run_action",
    "scope",
    "system",
    "user_errors",
    "weekly",
]
