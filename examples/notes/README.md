# The notes app

The finished app of the Bast tutorial ([Tutorial: build a notes app](https://github.com/moluwole/Bast/blob/main/docs/tutorial/index.md)).
It is the end state of chapter 11, copied from a real run and covered by tests.

Notebooks and notes over REST and GraphQL, sign-in, organizations with roles, a digest mailed by a
job when a note is pinned, file attachments by signed link, and a nightly clean-up job.

## Run it

You need Python 3.12 or newer, a Bast checkout, and Redis (or Valkey) for the jobs.

```sh
# from the Bast checkout, in a virtual environment
pip install -e ".[sqlite,auth,jobs]"
cp -r examples/notes ~/notes && cd ~/notes
cp .env.example .env && echo APP_ENV=local >> .env
panther generate:key
docker run -d --name notes-redis -p 6379:6379 redis:7
panther migration:create -m start
panther migration:run
panther run          # terminal 1
panther worker       # terminal 2
```

The example ships no migrations, so you create them for your own database. Register a user with
`POST /api/auth/register` (see the tutorial, chapter 2 and chapter 7), then follow the chapters.
Mail goes to the `outbox/` folder.

## Test it

```sh
pip install -e ".[sqlite,auth,jobs,testing]"   # from the Bast checkout
python -m pytest
```

The tests use the memory queue and the memory mailer: no Redis is needed.

## Layout

| Path | Chapter |
|---|---|
| `models/notes.py`, `policies/notes.py`, `actions/notes.py`, `actions/pin_note.py`, `actions/ping.py` | 1 to 6 |
| `config/app.py`, `config/mail.py`, `mailers/outbox.py` | 2, 7 |
| `actions/digest.py` | 8 |
| `models/files.py`, `actions/files.py`, `policies/files.py` | 9 |
| `tests/`, `pytest.ini`, `app.py` (`create_app`) | 10 |
| `actions/prune.py`, `policies/prune.py`, `config/schedule.py`, `.env.example` | 11 |

The example imports nothing from the Bast repository except `bast` itself, and it is tested by
`tests/e2e/test_notes.py` in the repository.
