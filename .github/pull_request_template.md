## Summary

<!-- What does this change, and why? Link the issue: Fixes #123 -->

## How it was tested

<!-- The commands you ran and what they showed. A fix includes a test that fails without it. -->

## Checklist

- [ ] Public behaviour changed? Docs updated in `docs/` and the docs build passes (`uv run zensical build --strict`, `uv run pytest tests/docs -q`). See [Writing the docs](https://bast.readthedocs.io/en/latest/project/writing-docs/).
- [ ] A change users would notice? A line under `Unreleased` in `CHANGELOG.md`.
- [ ] `uv run pytest -q` and `uv run pyright` pass.
- [ ] One change in this pull request, and the branch is up to date with `main`.

## Breaking change?

<!-- Say "No", or describe what breaks and what users must do. A breaking change also goes in UPGRADE.md. -->
