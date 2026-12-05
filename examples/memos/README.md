# The memos app

A small app that the [testing pages](https://github.com/moluwole/Bast/blob/main/docs/testing/index.md)
use for what the notes app does not have: the `audit` and `mcp` features. Members write memos, owners
and admins approve them, and both actions are served as tools.

```sh
# from the Bast checkout, in a virtual environment
pip install -e ".[sqlite,testing]"
cd examples/memos
python -m pytest
```

`tests/` runs on the `bast.testing.pytest` plugin. `manual/` does the plugin's job by hand.
