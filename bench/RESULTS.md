<!-- results:start -->
Run on 2026-12-03 with `bench/run.sh` (oha `-z 3s -c 64` per endpoint, each app under Granian with 1 worker).

### GET /api/orders?first=25 (10 000 orders in the organization)

| app | requests/s | p50 (ms) | p99 (ms) | status codes |
|---|---:|---:|---:|---|
| bast | 1,192 | 49.1 | 165.6 | 200: 3515 |
| fastapi | 1,703 | 34.9 | 97.7 | 200: 5049 |

### POST /api/orders/{id}/approve (random pending order out of 2 000 000)

| app | requests/s | p50 (ms) | p99 (ms) | status codes |
|---|---:|---:|---:|---|
| bast | 802 | 75.9 | 186.4 | 200: 2339, 403: 4 |
| fastapi | 1,007 | 60.9 | 127.5 | 200: 2955, 403: 5 |

Database state after each approve run (orders approved; audit rows by outcome):

- bast: approved 2403; denied 4; succeeded 2403
- fastapi: approved 3019; denied 5; succeeded 3019

### Versions and machine

- Machine: Apple M5, 10 cores, 16 GiB; `macOS-26.3-arm64-arm-64bit`
- Python 3.12.13; Bast 2.0.0.dev0 at commit `7f4111f (dirty)`; FastAPI 0.165.0; Starlette 1.10.0; Granian 2.8.9; SQLAlchemy 2.1.9; asyncpg 0.32.0; PyJWT 2.15.1; orjson 3.13.0
- Postgres 16.16 (Debian 16.16-1.pgdg13+1) (`postgres:16`, Docker); oha: `ghcr.io/hatoo/oha:1.17.0`; Docker 29.8.0
<!-- results:end -->
