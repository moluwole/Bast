"""Which Bast features the shop uses: all of them, `mcp` and `realtime` included (everything is off by default).

Settings (DATABASE_URL, APP_KEY, QUEUE_DRIVER, REDIS_URL, ...) come from the environment or `.env`; see `.env.example`.
"""

# --8<-- [start:features-list]
features = ["database", "auth", "organizations", "audit", "jobs", "mail", "storage", "mcp", "realtime"]
# --8<-- [end:features-list]
