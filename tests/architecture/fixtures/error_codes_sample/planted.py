"""Planted: codes Bast would write, some listed and through `public_code`, some not. Never imported, only parsed."""

from enum import IntEnum
from typing import Any

from bast.realtime.protocol import error as protocol_error


class CloseCode(IntEnum):
    BAD_MESSAGE = 4400


def public_code(code: str) -> str:
    return code


def error_body(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": public_code(code), "message": message}}  # kept: through public_code


def frame(id: str | None, code: str, text: str) -> dict[str, Any]:
    return {"type": "error", "id": id, "error": {"code": code, "message": text}}  # planted-dict: a bare code


def _refusal(id: str, code: str, message: str) -> list[dict[str, Any]]:
    return [{"message": message, "extensions": {"code": public_code(code)}}]  # kept


def _error(status: int, code: str, message: str) -> dict[str, Any]:
    """Forwards its `code` to `error_body`: a literal passed to it is checked too."""
    del status
    return error_body(code, message)


def extend(exc: "Listed", body: dict[str, Any]) -> None:
    body["extensions"]["code"] = exc.code  # planted-dict: assigned bare
    body["code"] = public_code(exc.code)  # kept
    body.update(code=exc.code)  # planted-dict: updated bare
    body.setdefault("code", exc.code)  # planted-dict: defaulted bare
    body.setdefault("code", -1)  # kept


class MadeUp(Exception):
    code = "made_up"  # planted-code: a code not in BAST_ERROR_CODES


class Listed(Exception):
    code: str = "forbidden"  # kept


class Refuser:
    def _refuse(self, close: int, code: str, text: str) -> None:
        del close, code, text

    def run(self, exc: Listed) -> list[object]:
        self._refuse(CloseCode.BAD_MESSAGE, "made_up_refuse", "No")  # planted-code: not listed
        return [
            {"code": exc.code},  # planted-dict: a code not through public_code
            {"jsonrpc": "2.0", "error": {"code": -32600, "data": {"code": exc.code}}},  # planted-dict: the data's code
            {"code": 1000},  # kept: a close code
            dict(code="not_found"),  # planted-dict: a bare code, by keyword
            error_body("made_up_body", "No"),  # planted-code: not listed
            error_body("not_found", "No"),  # kept
            protocol_error("1", "made_up_error", "No", None),  # planted-code: not listed
            _refusal("1", "made_up_refusal", "No"),  # planted-code: not listed
            public_code("made_up_public"),  # planted-code: not listed
            error_body(code="made_up_keyword", message="No"),  # planted-code: by keyword, not listed
            _error(400, "made_up_forward", "No"),  # planted-code: through a forwarder, not listed
            _error(404, "not_found", "No"),  # kept
        ]
