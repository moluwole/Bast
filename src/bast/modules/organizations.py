"""The `organizations` feature: tenancy (every tenant model belongs to an organization).

For now the `auth` module's caller step resolves the organization header together with the
credentials, so this module installs no hook of its own.
"""

from typing import Final

from bast.modules import Module

MODULE: Final = Module(name="organizations", requires=("auth",), imports=("bast.tenancy",))
