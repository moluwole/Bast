"""The shop's recurring jobs, queued by `panther scheduler`.

`CountPendingOrders` runs at the top of every hour in each organization, as the system actor
`schedule:pending-orders` (a real shop might pick `daily("08:00")`).
"""

from bast import Schedule, hourly

from ..actions import CountPendingOrders  # relative: the shop works wherever it is copied (`shop.config`)

schedule = [
    Schedule("pending-orders", CountPendingOrders, hourly(), per_organization=True),
]
