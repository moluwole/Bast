"""The example on the docs home page (docs/index.md) runs as written.

The page's titled code blocks (`actions/greet.py`, `app.py`) are written into an empty project,
the app is built in a fresh interpreter (the registries are process-wide), and every request the
page shows is sent through both doors. Each response must match the JSON the page prints.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

PAGE = Path(__file__).resolve().parents[2] / "docs" / "index.md"
TITLED_BLOCK = re.compile(r'^```python title="([^"]+)"\n(.*?)^```', re.MULTILINE | re.DOTALL)
JSON_BLOCK = re.compile(r"^    ```json\n(.*?)^    ```", re.MULTILINE | re.DOTALL)
ANNOTATION = re.compile(r"\s*# \(\d+\)!")

CLIENT = """
import asyncio, json, httpx
from app import app

async def main():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rest = await client.post("/api/greet", json={"name": "Ada"})
        graphql = await client.post("/graphql", json={"query": '{ greet(name: "Ada") }'})
        invalid = await client.post("/api/greet", json={})
    print(json.dumps([[rest.status_code, rest.json()], [graphql.status_code, graphql.json()],
                      [invalid.status_code, invalid.json()]]))

asyncio.run(main())
"""


def test_the_home_page_example_runs_as_written(tmp_path: Path) -> None:
    text = PAGE.read_text(encoding="utf-8")
    files = {name: ANNOTATION.sub("", body) for name, body in TITLED_BLOCK.findall(text)}
    assert set(files) == {"actions/greet.py", "app.py"}
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    (tmp_path / "actions" / "__init__.py").write_text("", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-c", CLIENT], capture_output=True, text=True, cwd=tmp_path, timeout=60
    )
    assert result.returncode == 0, result.stderr
    responses = json.loads(result.stdout.strip().splitlines()[-1])

    documented = [json.loads(block) for block in JSON_BLOCK.findall(text)]
    assert [body for _, body in responses] == documented
    assert [status for status, _ in responses] == [200, 200, 422]
