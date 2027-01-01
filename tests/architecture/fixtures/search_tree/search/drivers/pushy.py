"""Planted: a search driver that imports the other doors and the push side of subscriptions (lazily: still counted)."""


def push() -> tuple[object, ...]:
    import bast._graphql_subscriptions
    import bast.realtime.connection
    import bast.realtime.graphql_ws
    import bast.realtime.runtime
    import bast.views.pages

    return (
        bast._graphql_subscriptions,  # pyright: ignore[reportPrivateUsage]
        bast.realtime.connection,
        bast.realtime.graphql_ws,
        bast.realtime.runtime,
        bast.views.pages,
    )
