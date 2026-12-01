# Publishing

Release steps for the `cursor-usage` package.

## 1. Check the names

- Install the PyPI distribution with `pip install cursor-usage`.
- The import package is `cursor_usage` under `src/`.
- The console command is `cursor-usage`.
- The GitHub repository is `javaisbetterthanpython/cursor-usage`.

The PyPI badge and install commands use `cursor-usage`. The Homepage and
Issues URLs and contributor author are already filled in.

## 2. Run the tests locally

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e . pytest
.venv/bin/pytest -q
uv run --no-project --python 3.8 --with pytest --with-editable . pytest -q
.venv/bin/cursor-usage --help
.venv/bin/cursor-usage --version
```

Tests use temporary files and mocked HTTP. They never hit the network or read
real credentials. For a live protocol check, see
[How to re-verify quickly](HOW_THIS_WAS_BUILT.md#9-how-to-re-verify-quickly).
On Windows, use `.venv\Scripts\python` / `pip` / `pytest` / `cursor-usage` instead.

## 3. Commit and tag the release

Bump the version in both `pyproject.toml` and `src/cursor_usage/__init__.py`.
Commit the changes, then substitute the release version for `X.Y.Z`.

```bash
git tag vX.Y.Z
git push origin main
git push origin vX.Y.Z
```

The README embeds `docs/demo.gif` from the default branch by its raw GitHub URL
so the demo renders on PyPI.

## 4. Publish to PyPI

Activate the venv (`source .venv/bin/activate`) first, then:

```bash
python -m pip install --upgrade build twine
python -m build                 # creates dist/*.whl and dist/*.tar.gz
twine check dist/*
twine upload dist/*
```

Upload with a PyPI API token scoped to `cursor-usage`, supplied through
twine's credential store or `TWINE_PASSWORD`. Keep the token out of shell
history, command arguments, and this repo. The installed CLI has no runtime
dependencies.

Then anyone can:

```bash
pip install cursor-usage
cursor-usage
```

<details>
<summary>Optional: automate PyPI releases on tag (requires GitHub Actions)</summary>

If you later want automated releases, add `.github/workflows/release.yml`
using PyPI Trusted Publishing (OIDC):

```yaml
name: release
on:
  push:
    tags: ["v*"]
permissions:
  id-token: write
jobs:
  pypi:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install build && python -m build
      - uses: pypa/gh-action-pypi-publish@release/v1
```

Configure the matching Trusted Publisher on PyPI for project **cursor-usage**,
repository **javaisbetterthanpython/cursor-usage**, and that workflow filename.
No workflow is included in the initial project.
</details>

## Note on data & secrets

Nothing account-specific belongs in this repo. Git ignores CSV exports
(`*.csv`), virtualenvs, build output, egg-info, and caches. The CLI reads
the Cursor session at runtime and keeps it out of output and exports.
