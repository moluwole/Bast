"""The shop's recurring jobs, queued by `panther scheduler`.

`CountPendingOrders` runs every minute in each organization, as the system actor
`schedule:pending-orders` (a real shop would pick `daily("08:00")` or similar).
"""

from bast import Schedule, every_minutes

from examples.shop.actions import CountPendingOrders

schedule = [
    Schedule("pending-orders", CountPendingOrders, every_minutes(1), per_organization=True),
]
