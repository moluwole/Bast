"""Which Bast features the shop uses: all of them (everything is off by default).

Settings (DATABASE_URL, APP_KEY, ...) come from the environment or `.env`; see `.env.example`.
"""

features = ["database", "auth", "organizations", "audit", "mail"]
