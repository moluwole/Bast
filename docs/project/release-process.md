# Release process

This page is for maintainers. It says how a version of Bast gets from `main` to PyPI, and how to set up
publishing the first time. Users want [Releases](releases.md) instead.

Bast is published by the `Release` workflow
([`.github/workflows/release.yml`](https://github.com/moluwole/Bast/blob/main/.github/workflows/release.yml))
with PyPI **Trusted Publishing**: PyPI trusts a GitHub Actions OIDC token from that workflow, in a named
environment, and gives it a short-lived upload credential. No API token is stored in GitHub or anywhere
else.

## What the workflow does

| Trigger | Jobs | Publishes |
|---|---|---|
| A pull request | `build`, `smoke` | Nothing: a dry run |
| Run by hand (Actions > Release > Run workflow) | `build`, `smoke`, `publish-testpypi` | To TestPyPI, through the `testpypi` environment |
| A pushed tag `v*` | `build`, `smoke`, `publish-pypi` | To PyPI, through the `pypi` environment |

- **`build`** builds the sdist, then the wheel from that sdist, with the build backend pinned by version
  and hash ([`.github/build-constraints.txt`](https://github.com/moluwole/Bast/blob/main/.github/build-constraints.txt)).
  On a tag it checks that the tag is `v` plus the package version and that the tagged commit is on
  `main`. It runs `twine check --strict` and prints the SHA-256 of each file.
- **`smoke`** installs the built wheel with the `sqlite` and `testing` extras into a clean virtual
  environment, on Python 3.12 and 3.13, outside the checkout, and runs
  [`scripts/smoke_wheel.py`](https://github.com/moluwole/Bast/blob/main/scripts/smoke_wheel.py): it
  imports Bast at the expected version, runs `bast --help` and `panther --help`, makes a project with
  `panther new`, runs that project's own test, then serves it with `panther run` and checks
  `GET /health`.
- **`publish-testpypi`** and **`publish-pypi`** upload exactly the files `build` made and `smoke`
  tested. They check nothing out and run no repository code. They are the only jobs with
  `id-token: write`; every other job has a read-only token. The upload carries
  [PEP 740](https://peps.python.org/pep-0740/) attestations, which PyPI shows on the file's page.

[`tests/release`](https://github.com/moluwole/Bast/tree/main/tests/release) checks these promises on
every change: one version source, the metadata, the built files' contents, and the workflow's triggers,
permissions and pinned actions.

## One-time setup

Only an owner of the `Bast` project on PyPI can do the PyPI part. Do it once, before the first release.

### 1. GitHub environments

In the repository's **Settings > Environments**, create two environments:

| Environment | Deployment branches and tags | Required reviewers |
|---|---|---|
| `testpypi` | Selected: the branch `main` | Optional |
| `pypi` | Selected: tags matching `v*` | At least one maintainer, with "Prevent self-review" on |

The required reviewer means a pushed tag builds and smoke-tests, then waits for a person to approve the
upload. Add no secrets to either environment: Trusted Publishing needs none.

### 2. Protect release tags

In **Settings > Rules > Rulesets**, add a tag ruleset for `v*` that restricts creation, update and
deletion to maintainers. A tag is what starts a PyPI upload, so only a maintainer may push one, and a
published tag may not move.

### 3. Trusted Publishers

On [pypi.org](https://pypi.org/manage/project/Bast/settings/publishing/), in the `Bast` project's
**Publishing** settings, add a GitHub Actions trusted publisher:

| Field | Value |
|---|---|
| Owner | `moluwole` |
| Repository name | `Bast` |
| Workflow name | `release.yml` |
| Environment name | `pypi` |

On [test.pypi.org](https://test.pypi.org/), do the same with environment `testpypi`. If the `Bast`
project does not exist on TestPyPI yet, add a **pending publisher** under your account's
[Publishing](https://test.pypi.org/manage/account/publishing/) page instead, with project name `Bast`;
the first upload creates the project.

The workflow name is the file name. If `release.yml` is ever renamed, or the environment names change,
change the trusted publishers to match first, or uploads are refused.

## Make a release

1. **Prepare it in a pull request.** Set `__version__` in `src/bast/__init__.py` (the only place the
   version is written; `pyproject.toml` reads it from there). In `CHANGELOG.md`, move what is under
   `Unreleased` to a new `## [VERSION] - YYYY-MM-DD` section, with the date you will tag, and update the
   links at the bottom. In `UPGRADE.md` and `docs/project/upgrading.md`, name the `Unreleased` section
   for the version. Update the version in [Releases](releases.md). Keep `Development Status` in
   `pyproject.toml` in step with the stage (`tests/release` fails if it is not). Merge it once CI passes,
   the `Release` dry run included.
2. **Rehearse on TestPyPI.** In Actions > Release, run the workflow on `main`. When it finishes,
   install from TestPyPI in a clean environment; TestPyPI does not have Bast's dependencies, so take
   them from PyPI:

    ```sh
    python -m venv /tmp/bast-check && . /tmp/bast-check/bin/activate
    pip install --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ \
        "Bast[sqlite]==VERSION"
    panther --help
    ```

    A version can be uploaded to TestPyPI once only. To rehearse again, bump the version in a pull
    request first.
3. **Tag the merged commit and push the tag:**

    ```sh
    git switch main && git pull
    git tag -a vVERSION -m "Bast VERSION"
    git push origin vVERSION
    ```

4. **Approve the upload.** The run waits at `publish-pypi` for a `pypi` environment reviewer. Check
   that `build` and `smoke` passed for this tag, then approve.
5. **Check the result.** Open `https://pypi.org/project/Bast/VERSION/`, then:

    ```sh
    python -m venv /tmp/bast-pypi && . /tmp/bast-pypi/bin/activate
    pip install "Bast==VERSION" && panther --help
    ```

6. **Write the GitHub release** for the tag, from the changelog section, marked as a pre-release for an
   `a`, `b` or `rc` version.

## Pre-releases and the 1.x series

The `Bast` project on PyPI also holds the 1.x series (the newest is 1.0.1). pip and uv skip pre-releases
unless asked, so while every Bast 2 version is a pre-release, `pip install Bast` still installs 1.0.1,
and only `pip install --pre Bast` or a pin such as `Bast==2.0.0a1` installs Bast 2. 2.0.0, the first
final 2.x version, becomes what a plain `pip install Bast` gets.

`tests/release` refuses a final version below 2.0.0 and a 2.0.0 that is not a pre-release, so this
cannot change by mistake. Do not delete or yank the 1.x releases: projects still pin them.

## When something goes wrong

- **The tag does not match the version, or is not on `main`.** `build` fails before anything is
  uploaded. Delete the tag (`git push origin :refs/tags/vVERSION`, by a maintainer the ruleset allows),
  fix the version or the commit, and tag again.
- **PyPI refuses the upload** with an OIDC or "invalid publisher" error. The trusted publisher's owner,
  repository, workflow file name or environment does not match the run. Fix it on PyPI and re-run the
  failed job.
- **A bad version reached PyPI.** A version number can never be uploaded twice, even after deletion.
  [Yank](https://pypi.org/help/#yanked) the bad version on PyPI (installs that pin it still work; new
  resolutions skip it), fix it, and release the next version. Note it in the changelog.

## Related

- [API stability and versioning](stability.md)
- [Releases](releases.md)
- [Contributing](contributing.md)
