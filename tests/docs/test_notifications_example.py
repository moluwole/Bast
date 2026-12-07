"""The Python examples on docs/features/notifications.md run as written.

The page's titled blocks (the notification, the action, the event handler) are written into a project with a
small `Invoice` model, the app is built in a fresh interpreter, and the action is called over REST: it must
write the in-app row, send the mail and reach the handler. The handler module is loaded the way the page says,
by listing it in `Bast(modules=[...])`.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

PAGE = Path(__file__).resolve().parents[2] / "docs" / "features" / "notifications.md"
TITLED_BLOCK = re.compile(r'^```python title="([^"]+)"\n(.*?)^```', re.MULTILINE | re.DOTALL)

MODEL = '''
from bast import Model
from bast.auth.models import User


class Invoice(Model):
    number: str
    paid: bool = False
    owner: User
    owner_id: int
'''

POLICY = '''
from typing import Any

from bast import Actor, policy


@policy("invoices.mark_paid")
def invoices_mark_paid(actor: Actor, record: Any | None = None) -> bool:
    return actor.type != "anonymous"
'''

APP = '''
from bast import Bast, Settings

app = Bast(
    modules=["models", "policies", "actions", "notifications", "handlers"],
    features=["database", "auth", "notifications", "mail"],
    settings=Settings(database_url="sqlite+aiosqlite:///docs.db", app_key="docs-notifications-key-at-least-32-bytes!!", mail_mailer="memory"),
)
'''

RUN = '''
import asyncio, json, httpx
from bast import context
from bast._context import system
from bast.hooks import get_hooks
from bast.auth import User, hash_password, issue_access_token
from bast.models import registry
from bast.notifications.models import InAppNotification
from app import app
import handlers
from models.invoice import Invoice


async def main():
    async with app.database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    async with context(actor=system("docs"), org=None):
        user = User(email="ada@example.com", password_hash=hash_password("pw"), name="Ada")
        await user.save()
        invoice = Invoice(number="1042", owner_id=user.id)
        await invoice.save()
        ids = (user.id, invoice.id)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"Authorization": f"Bearer {issue_access_token(ids[0])}"}
        sent = await client.post(f"/api/invoices/{ids[1]}/mark-paid", json={}, headers=headers)
        listed = await client.post("/api/notifications", json={}, headers=headers)
    mailed = [[list(message.to), message.subject] for message, _ in get_hooks().mail.get().transport.sent]
    print(json.dumps([[sent.status_code, sent.text], listed.json(), handlers.seen, mailed]))


asyncio.run(main())
'''


def test_the_notifications_page_examples_run_as_written(tmp_path: Path) -> None:
    files = {name: body for name, body in TITLED_BLOCK.findall(PAGE.read_text(encoding="utf-8"))}
    assert set(files) == {"notifications/invoice_paid.py", "actions/mark_invoice_paid.py", "handlers.py"}
    files["handlers.py"] = files["handlers.py"].replace("    ...  # tell the user's open connections to poll now", "    seen.append(payload)")
    files["handlers.py"] += "\n\nseen: list[dict] = []\n"
    files.update({"models/invoice.py": MODEL, "policies/invoices.py": POLICY, "app.py": APP, "run.py": RUN})
    for package in ("models", "policies", "actions", "notifications"):
        (tmp_path / package).mkdir(exist_ok=True)
        (tmp_path / package / "__init__.py").write_text("", encoding="utf-8")
    for name, body in files.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    result = subprocess.run([sys.executable, "run.py"], capture_output=True, text=True, cwd=tmp_path, timeout=120)
    assert result.returncode == 0, result.stderr
    status, page, seen, mailed = json.loads(result.stdout.strip().splitlines()[-1])
    assert status[0] == 200, status
    assert [(item["kind"], item["title"], item["data"]) for item in page["items"]] == [
        ("invoice_paid", "Invoice 1042 paid", {"invoice_id": 1})
    ]
    assert [(event["kind"], event["user_id"]) for event in seen] == [("invoice_paid", 1)]
    assert mailed == [[["ada@example.com"], "Invoice 1042 paid"]]
