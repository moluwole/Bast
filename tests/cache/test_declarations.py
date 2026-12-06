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
