"""The Bast side of the ladder, one module per concern.

`bench.ladder.bast_app.create_app(rung)` imports only the modules its rung lists (importing
registers models, actions, policies, scopes and event handlers), so a rung's app serves nothing
beyond its own endpoints.
"""
