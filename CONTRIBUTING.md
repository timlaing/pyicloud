# Contributing to PyiCloud

First off, thanks for taking the time to contribute! This project is open
source, community-driven, and relies on people like you.

By participating, you agree to abide by our **[Code of Conduct](CODE_OF_CONDUCT.md)**.
Please read the **[Terms of Use](TERMS_OF_USE.md)** before using or
contributing to this library. PyiCloud interacts with Apple iCloud web
services; please only build against your own iCloud account and remain
mindful of Apple's Terms of Service.

## Getting started

Read the [compatibility contract](docs/guides/compatibility.md) before changing
public imports, parameter order, defaults, serialized fields or persisted formats.

1. Fork the repository and clone it locally.
2. Create a branch for your change (`git checkout -b feature/your-branch`).
3. Set up a development environment (see below).
4. Make your changes, add tests, and run the checks.
5. Push your branch and open a pull request (see
   [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md)).

## Development environment

The recommended workflow uses `uv`. From the repository root:

```sh
scripts/setup.sh            # full bootstrap (creates .venv, installs deps)
scripts/startup.sh          # re-install deps + npm install
```

`scripts/setup.sh` (and `startup.sh`) install everything needed for runtime,
dev, and CLI work via `requirements_all.txt`. Activate the environment with
`.venv/bin/...`.

## Code style & checks

The test workflow gates standard CPython 3.10 through 3.15. Python 3.15 also
checks clean runtime-only and CLI wheel installations outside the source tree.
Free-threaded Python is not part of this support claim. Coverage is uploaded
only from 3.14: the [Sonar Python analyzer](https://docs.sonarsource.com/sonarqube-cloud/analyzing-source-code/languages/python/)
currently documents support through 3.14, so the analyzer settings intentionally
stop there even though runtime tests include 3.15.

The project uses **Ruff** as its sole formatter and linter (line length 88,
`preview=true`), plus **mypy** (strict), **pylint**, **cspell**, **yamllint**,
and **prettier**. Pre-commit hooks are managed with **`prek`** (a pre-commit
drop-in), not `pre-commit`.

Format and lint:

```sh
ruff check --fix .
ruff format .
mypy .                     # strict mode
pylint pyicloud
```

Run the full default hook set (installs and runs all hooks):

```sh
prek install
prek run --all-files
```

Anything that fails in `prek run --all-files` must be addressed before a pull
request can be merged.

## Tests

Run the test suite:

```sh
pytest
```

Run a single file or test:

```sh
pytest tests/services/test_drive.py
pytest tests/test_base.py::test_name -k
```

Important test constraints:

- Tests **must not make network calls** and must complete fast. `pyproject.toml`
  adds `--disable-socket --allow-unix-socket --timeout=2` via `addopts`.
- `tests/conftest.py` **blocks filesystem access outside the
  `python-test-results` sandbox** (`tempfile.gettempdir()/python-test-results`;
  a resolved-prefix match, so on macOS it lives under `/var/folders/...`, not
  `/tmp`). Reads (`os.stat`/`listdir`/`scandir`/`walk`/…), writes and removals
  (`os.mkdir`/`makedirs`/`chmod`/`remove`/`rename`/…), `shutil`, and
  `builtins.open`/`os.open`/`io.open` all raise outside it. Mock the call in the
  test (e.g. `patch("os.path.exists", return_value=False)`) or write inside the
  sandbox.
- Tooling and library behaviour is exempt, never test I/O: gettext/click `.mo`
  lookups, coverage's path-only metadata resolution plus its reads of package
  sources and write-only `coverage.xml` output, fixture reads performed through
  `tests/fixture_loader.load_fixture`, and the inventory scan's package-source
  reads via `tests.conftest.allow_source_reads`.
- Add JSON fixtures under `tests/fixtures/` and load them with `load_fixture(...)`
  from `tests/fixture_loader.py`. Standalone response constants live in the
  `tests/const/` package and are imported directly.

## Coverage

Run coverage to review what your change exercises:

```sh
pytest --cov=pyicloud --cov-branch --cov-report=term-missing
```

Every measured source file must have **strictly above 90% combined line-and-branch
coverage**, and aggregate coverage must remain **at least 90%**. Existing generated
protobuf omissions are unchanged. Empty modules have no executable opportunities;
an empty measured inventory is an error. Exact counts, not rounded display values,
decide the per-file gate. CI and the manual `pytest` hook enforce both requirements:

```sh
python scripts/check/tests.py
prek run --hook-stage manual pytest --all-files
python scripts/check/file_coverage.py coverage.xml  # inspect a completed report
```

Failures name offending files and show covered/possible line-plus-branch counts.
Historical [#394](https://github.com/timlaing/pyicloud/issues/394) is policy context,
not evidence of a current low-coverage defect. Coverage is also reported to
SonarQube Cloud. Pull requests must not introduce new
SonarQube issues; the SonarQube workflow waits for the quality gate configured
in SonarQube Cloud. The filesystem guard allows coverage's own metadata
resolution, package-source reads, and write-only `coverage.xml` output, so these
commands run unchanged.

## Documentation

User documentation is an [MkDocs](https://www.mkdocs.org/) site under `docs/`,
published to [Read the Docs](https://pyicloud.readthedocs.io/). The API reference
is generated from docstrings with `mkdocstrings`, and the CLI reference from the
Typer app with `mkdocs-typer2`.

- `mkdocs.yml` — site configuration and navigation.
- `.readthedocs.yaml` — the Read the Docs build; it installs
  `docs/requirements.txt` and the package with the `cli` extra.
- `docs/requirements.txt` — docs-only dependencies (MkDocs, Material, plugins).
- `.github/workflows/docs.yml` — runs `mkdocs build --strict` on pushes and pull
  requests to `main`.

Preview the site locally:

```sh
pip install -r docs/requirements.txt
pip install ".[cli]"
mkdocs serve           # live preview at http://127.0.0.1:8000
mkdocs build --strict  # the check CI and Read the Docs run
```

`docs/research/` (maintainer design notes) and `docs/hooks/` are excluded from
the published site. Add any new page to the `nav:` in `mkdocs.yml`, or it will
not appear.

## Adding or changing dependencies

Each dependency is declared in exactly one place: `requirements.txt`
(runtime), `requirements_dev.txt` (dev tools and tests),
`requirements_cli.txt` (CLI extra), and `requirements_mcp.txt` (MCP extra).
`pyproject.toml` links these files dynamically, so the `dev` extra always
resolves to them, and `requirements_all.txt` aggregates all four for the
install scripts and CI.

There is no second copy to keep in sync: the local Python prek hooks
(mypy/pylint/pytest) carry only `uv` and run
`uv run --active --with "{config_dir}[dev]" <tool> ...`, resolving their
environment from the same files (uv's `[tool.uv] cache-keys` in
`pyproject.toml` list every file that feeds the project metadata, so a
requirements-only edit is never served stale cached metadata). Just edit
the requirements file; Dependabot maintains the pins.

One exception: a runtime lower bound changed in `requirements.txt` must
also be updated in `requirements_min.txt`, whose exact `==` pins must match
the declared lower bounds (`scripts/check/minimum.py` enforces this, and
the minimum-install CI job installs from it). The other exception is the
ruff/yamllint hook-repo `rev`s in `.pre-commit-config.yaml`, which must be
kept in step with the `ruff`/`yamllint` pins in `requirements_dev.txt` by
design (the `hook-versions` hook enforces this).

## Generated protobuf

`pyicloud/services/notes/protobuf/` and
`pyicloud/services/reminders/protobuf/` contain committed, generated
`*_pb2.py` files from `.proto` sources.

- **Do not hand-edit `*_pb2.py` files.** Edit the `.proto` (and
  `typedef.json`/`typedef.py` where present) and regenerate with
  `grpcio-tools` (in `requirements_dev.txt`).

## Versioning

The version is derived from git tags via **setuptools-scm**. Never hand-edit a
`__version__` / `version =` value.

## Architecture notes

- `pyicloud/` is the library. `pyicloud.base.PyiCloudService` is the entry point
  (re-exported from `pyicloud/__init__.py`).
- `pyicloud/cli/` holds the optional CLI app (`icloud` console script →
  `pyicloud.cmdline:main` → `pyicloud.cli.app:main`). Keep the CLI thin; it
  should delegate to service libraries.
- `pyicloud/services/` holds per-service modules. Notes and reminders have
  heavier sub-packages (`models/`, `protobuf/`, `rendering/`, and for reminders
  `_reads.py`/`_writes.py`/`_protocol.py`).
- `docs/research/invites_service_design.md` describes the invites/CloudKit wire
  protocol — read it before touching that service.

## Reporting bugs & requesting features

Use the GitHub issue templates:

- Bugs → [`.github/ISSUE_TEMPLATE/bug.yml`](.github/ISSUE_TEMPLATE/bug.yml)
- Feature requests → [`.github/ISSUE_TEMPLATE/feature_request.yml`](.github/ISSUE_TEMPLATE/feature_request.yml)

Blank issues are disabled. Questions and help requests belong in
[GitHub Discussions](https://github.com/timlaing/pyicloud/discussions).

For security vulnerabilities, please follow the guidance in
[`SECURITY.md`](SECURITY.md) and **do not** open a public issue.

## Pull requests

- Use a pull request description that follows
  [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md).
- Use conventional-commit-style titles (`fix:`, `feat:`, `docs:`, `refactor:`,
  `test:`, `chore:`, ...).
- Keep changes focused; prefer splitting unrelated work into separate PRs.
- Make sure local tests pass — **a PR cannot be merged unless tests pass.**
- Run `prek run --all-files` and the test suite before pushing.

## License

By contributing, you agree that your contributions are licensed under the same
[MIT License](LICENSE) as the project.
