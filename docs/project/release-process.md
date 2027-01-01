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
| A pushed tag `v<digit>…` (`v2.0.0a1`, not `v1-final`) | `build`, `smoke`, `publish-pypi` | To PyPI, through the `pypi` environment |

- **`build`** builds the sdist, then the wheel from that sdist, with the build backend pinned by version
  and hash ([`.github/build-constraints.txt`](https://github.com/moluwole/Bast/blob/main/.github/build-constraints.txt)).
  On a tag it checks that the tag is `v` plus the package version and that the tagged commit is on
  `main`. It runs `twine check --strict` and prints the SHA-256 of each file.
- **`smoke`** installs the built wheel with the `sqlite` and `testing` extras into a clean virtual
  environment, on Python 3.12, 3.13 and 3.14 in turn (one job, a fresh environment for each), outside the
  checkout, and runs
  [`scripts/smoke_wheel.py`](https://github.com/moluwole/Bast/blob/main/scripts/smoke_wheel.py): it
  imports Bast at the expected version, then `bast.search` and `bast.ai` from the same install, runs
  `bast --help` and `panther --help`, makes a project with `panther new`, runs that project's own
  test, then serves it with `panther run` and checks `GET /health`.
- **`publish-testpypi`** and **`publish-pypi`** upload exactly the files `build` made and `smoke`
  tested. They check nothing out and run no repository code. They are the only jobs with
  `id-token: write`; every other job has a read-only token. The upload carries
  [PEP 740](https://peps.python.org/pep-0740/) attestations, which PyPI shows on the file's page.

[`tests/release`](https://github.com/moluwole/Bast/tree/main/tests/release) checks these promises on
every change: one version source, the metadata, the built files' contents, and the workflow's triggers,
permissions and pinned actions.

## One-time setup

Only an owner of the `Bast` project on PyPI can do the PyPI part. Do it once, before the first release,
**in this order**, and check it (step 4) before the first tag.

!!! warning "Protect first, then trust"
    Do not add the trusted publishers (step 3) until the environments and the tag ruleset (steps 1 and
    2) exist. When a job names an environment that does not exist, GitHub creates it with no protection.
    A publisher added first would let anyone with write access to the repository publish to PyPI by
    pushing a version tag on a commit of `main`, with nobody approving.

### 1. GitHub environments

In the repository's **Settings > Environments**, create two environments:

| Environment | Deployment branches and tags | Required reviewers |
|---|---|---|
| `testpypi` | Selected: the branch `main` | Optional |
| `pypi` | Selected: tags matching `v[0-9]*` | The repository owner (see below) |

The required reviewer means a pushed tag builds and smoke-tests, then waits for a person to approve the
upload. Choose one of two set-ups for `pypi`:

- **Two people.** Add a second reviewer and turn **Prevent self-review** on: the person who pushed the
  tag cannot approve their own upload.
- **One maintainer.** Leave Prevent self-review off (it would block the only reviewer), and treat the
  approval as a deliberate pause to check the run before anything is uploaded.

In both, turn **Allow administrators to bypass configured protection rules** off, so an admin cannot
skip the approval by accident. Add no secrets to either environment: Trusted Publishing needs none.

### 2. Protect release tags

In **Settings > Rules > Rulesets**, add a tag ruleset targeting `v[0-9]*`, enforcement **Active**, with the
rules **Restrict creations**, **Restrict updates** and **Restrict deletions**, and only the
**Repository admin** role on the bypass list (not "Maintain" or "Write"). A tag is what starts a PyPI
upload, so only an admin may push one, and a published tag may not move.

### 3. Trusted Publishers

On [pypi.org](https://pypi.org/manage/project/Bast/settings/publishing/), in the `Bast` project's
**Publishing** settings, add a GitHub Actions trusted publisher:

| Field | Value |
|---|---|
| Owner | `moluwole` |
| Repository name | `Bast` |
| Workflow name | `release.yml` |
| Environment name | `pypi` |

On [test.pypi.org](https://test.pypi.org/manage/project/Bast/settings/publishing/), do the same in the
existing `Bast` project with environment `testpypi`. (Were the project missing there, you would add a
**pending publisher** under your account's Publishing page instead.)

The workflow name is the file name. If `release.yml` is ever renamed, or the environment names change,
change the trusted publishers to match first, or uploads are refused.

While you are in each project's settings, check **Collaborators** (remove anyone who should no longer
publish), revoke any old **API tokens** that can upload to `Bast` (Trusted Publishing replaces them),
and confirm two-factor authentication is on for every owner.

### 4. Check the setup

Before the first tag, with the [GitHub CLI](https://cli.github.com/):

```sh
gh api repos/moluwole/Bast/environments --jq '.environments[] | {name, can_admins_bypass, protection_rules, deployment_branch_policy}'
gh api repos/moluwole/Bast/environments/pypi/deployment-branch-policies --jq '.branch_policies[] | {name, type}'
gh api repos/moluwole/Bast/environments/testpypi/deployment-branch-policies --jq '.branch_policies[] | {name, type}'
gh api repos/moluwole/Bast/rulesets --jq '.[] | {id, name, target, enforcement}'
gh api repos/moluwole/Bast/rulesets/RULESET_ID --jq '{conditions, rules: [.rules[].type], bypass_actors}'
```

Expect:

- `pypi` with `can_admins_bypass: false`, a `required_reviewers` rule, and a single deployment policy
  `v[0-9]*` of type `tag`;
- `testpypi` with a single deployment policy `main` of type `branch`;
- an `active` ruleset with target `tag` (put its `id` in the last command) whose conditions include
  `refs/tags/v[0-9]*`, whose rules are `creation`, `update` and `deletion`, and whose only bypass actor
  is the admin repository role.

If any is missing, fix it before you push a tag.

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
3. **Tag the merged commit and push the tag**, once `main`'s CI run for that commit has passed (a tag
   push runs only the Release workflow, not the full test suite):

    ```sh
    git switch main && git pull
    git tag -a vVERSION -m "Bast VERSION"
    git push origin vVERSION
    ```

4. **Approve the upload.** The run waits at `publish-pypi` for a `pypi` environment reviewer. Check
   that `build` and `smoke` passed for this tag, then approve. Nothing is uploaded until a reviewer
   approves, so the release is not on PyPI while the run shows as waiting.
5. **Check the result.** Open `https://pypi.org/project/Bast/VERSION/`, then:

    ```sh
    python -m venv /tmp/bast-pypi && . /tmp/bast-pypi/bin/activate
    pip install "Bast==VERSION" && panther --help
    ```

    PyPI's simple index, which pip reads, can take a minute or two to list a new upload after the
    project page shows it. If pip says `No matching distribution found for Bast==VERSION` straight
    after the upload, wait a couple of minutes and try again before treating it as a failure
    (`pip install --no-cache-dir` rules out pip's own cache).

6. **Write the GitHub release** for the tag, from the changelog section, marked as a pre-release for an
   `a`, `b` or `rc` version.
7. **Record it in the docs.** In a pull request, update the **Released** row in [Releases](releases.md)
   with the date and the PyPI and GitHub release links.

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
