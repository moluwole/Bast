"""Every audit entry Bast builds goes through one builder, `bast.hooks.audit_record`, which applies the secret and
personal-data redaction and the address policy (17tnw2bvnj4): no other Bast module calls `AuditRecord(...)`, so no
entry can reach a sink without the app's policy.

See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

import ast
from pathlib import Path

import bast

SOURCE = Path(bast.__file__).parent
BUILDER = SOURCE / "hooks.py"


def _constructions(tree: ast.AST) -> list[int]:
    """The lines of every call of a name or attribute called `AuditRecord` in `tree`."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = node.func
            name = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else None
            if name == "AuditRecord":
                lines.append(node.lineno)
    return lines


def test_the_checker_finds_a_construction() -> None:
    planted = ast.parse("from bast.hooks import AuditRecord\nAuditRecord(actor=1)\nimport bast.hooks\nbast.hooks.AuditRecord()\n")
    assert _constructions(planted) == [2, 4]


def test_only_the_builder_constructs_an_audit_record() -> None:
    found = {
        str(path.relative_to(SOURCE)): lines
        for path in sorted(SOURCE.rglob("*.py"))
        if path != BUILDER and (lines := _constructions(ast.parse(path.read_text(), filename=str(path))))
    }
    assert found == {}, "build audit entries with bast.hooks.audit_record, which applies the app's policy"
    assert _constructions(ast.parse(BUILDER.read_text())), "the builder itself builds the record"
