"""Which Bast features the shop uses: all of them (everything is off by default).

Settings (DATABASE_URL, APP_KEY, QUEUE_DRIVER, REDIS_URL, ...) come from the environment or `.env`; see `.env.example`.
"""

# --8<-- [start:features-list]
features = ["database", "auth", "organizations", "audit", "jobs", "mail", "storage"]
# --8<-- [end:features-list]
