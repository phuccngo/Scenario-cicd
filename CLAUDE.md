# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

CI pipeline and backend unit tests for a separate application, `ELCOM-PRIME/Scenario` (a hotel-guest messaging scheduler). **No application code lives here.** The tests import the app's top-level modules (`anti_spam`, `send_dispatch`, ...) through `PYTHONPATH`.

CI (`.github/workflows/ci.yml`) checks out the app's `phucnt` branch into `scenario/` using the `SCENARIO_REPO_TOKEN` secret. It treats the app as read-only: checks report problems and never modify or push app code. Consequences:

- A CI result depends on the current head of the app's `phucnt` branch, so CI can break with no change in this repo.
- Ruff and `compileall` run against `scenario/`, not against the tests here. Those failures are fixed in the app repo (or by adjusting the CI step).
- App changes belong in the `Scenario` repo, not here.

## Commands

Requires Python 3.10 (as in CI), the app's `requirements.txt` and this repo's `requirements-test.txt`. Run from the repo root.

Locally the app is usually checked out as the sibling `../Scenario`, with a Python 3.10 venv at `../Scenario/venv`. The system `python` may be a different version without the dependencies. Confirm the sibling is on `phucnt` and up to date before comparing results with CI.

PowerShell:

```powershell
$env:PYTHONPATH = "../Scenario"
$py = "../Scenario/venv/Scripts/python.exe"

# Install test tools
& $py -m pip install -r requirements-test.txt

# All tests (-c is required: the config is not at the repo root)
& $py -m pytest -c config/pytest.ini tests/backend/unit -v

# Single test
& $py -m pytest -c config/pytest.ini tests/backend/unit/test_send_dispatch.py::test_send_queue_is_deterministic

# Coverage gate, with the same module list as CI
$cov = [regex]::Matches((Get-Content .github/workflows/ci.yml -Raw), '--cov=[a-z_.]+').Value
& $py -m pytest -c config/pytest.ini tests/backend/unit $cov --cov-report=term-missing --cov-fail-under=80

# Lint the app, as in CI (read-only; do not use --fix)
& $py -m ruff check ../Scenario --exclude venv
& $py -m ruff format --check ../Scenario --exclude venv
```

## Test architecture

Tests run without Postgres, Redis or Celery, but use the real third-party packages (SQLAlchemy, requests).

- **Pure modules** (`anti_spam`, `scenario_stage_rules`, `send_errors`) are imported directly.
- **`tests/backend/conftest.py`** is the safety net: it disables `load_dotenv` (the app checkout may hold a real `.env`), sets fake env values, and fails any test that touches the network, even when the app swallows the error.
- **Modules that import `db`** must not be imported at the top of a test file, because the app's real `db.py` creates a PostgreSQL engine and patches `requests`. Load them with the `load_app_module` fixture, which imports the module against `fake_db` (an in-memory SQLite copy of the models) and neutralises import-time side effects. Use `session` for a database session and `freeze_time(module, now)` for the clock. When the app uses a new model or column, add it to `build_fake_db()`; add new `db`-dependent modules to `RELOADED_MODULES`. `test_scenario_queue.py` and `test_send_dispatch.py` predate this and use their own fixtures (`queue_module`, `dispatch_module`).
- **Known app bugs** are tests of the correct behaviour marked `xfail(strict=True, reason="APP BUG: ...")`. Once the app is fixed, the test fails as XPASS: remove the marker.
- **`send_dispatch`** also fakes `redis` and `scheduler`. `scheduler` must be faked even for Celery-path tests, because `dispatch_scheduler` imports it on every path. The lazily imported Celery task is injected with `install_task()`, which fakes `auto_scheduler.tasks`.
- **`service_scenario_matcher`** has an autouse fixture that makes `_EmbeddingBackend.encode` return `None`, so tests exercise only BM25 matching and need no embedding model.

The 80% coverage threshold applies to the combined total of the modules named by `--cov` in `ci.yml`. When adding tests for another app module, add a matching `--cov=<module>` there.
