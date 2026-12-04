"""The shop's recurring jobs, queued by `panther scheduler`.

`CountPendingOrders` runs at the top of every hour in each organization, as the system actor
`schedule:pending-orders` (a real shop might pick `daily("08:00")`).
"""

from bast import Schedule, hourly

from examples.shop.actions import CountPendingOrders

schedule = [
    Schedule("pending-orders", CountPendingOrders, hourly(), per_organization=True),
]
