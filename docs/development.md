# Development

You need Python 3.11 or newer, and Node.js 20.19 or newer. The backend lives in `backend/` and the web app in `ui/`. The [code layout](architecture.md#code-layout) says what's where.

## Setup

From the repo root:

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .\.venv\Scripts\Activate.ps1
cd backend
pip install -e ".[dev]"
cp .env.example .env             # optional; Windows: copy .env.example .env
```

`-e` installs the project in editable mode, so code changes apply without reinstalling. `[dev]` adds the test dependencies.

## Run

Start the backend from `backend/`:

```bash
python -m api.main
```

The API starts on http://127.0.0.1:5325 with auto-reload, and interactive docs are at http://127.0.0.1:5325/docs. The [first start](installation.md#first-sign-in) prints the admin password.

Then start the web app from `ui/`:

```bash
npm install
npm run dev
```

Open http://localhost:5173. The Vite dev server passes `/api` requests on to the backend, so no CORS setup is needed.

## Test

From `backend/`:

```bash
pytest
ruff check
```

Tests use a temporary data directory and never touch your real database. The history store's PostgreSQL tests are skipped unless `VSERVX_TEST_HISTORY_URL` names a PostgreSQL server the tests may create databases on.

From `ui/`:

```bash
npm test
npm run check
```

`npm test` runs the unit tests, and `npm run check` type-checks the app.

To check the builds, run `npm run build` from `ui/` and `docker build .` from the repo root. The workflow in `.github/workflows/ci.yml` runs all of these on GitHub, but only when started by hand from the Actions tab.

## After changing the API

Regenerate the web app's types from `ui/`. This runs the backend's Python from `.venv` to read the OpenAPI schema:

```bash
npm run gen:api
```

## After changing a model

The tables are defined by the models in `backend/api/models/`. Generate a migration from `backend/`:

```bash
alembic revision --autogenerate -m "Add GPU details to instances"
```

Review the generated file in `api/db/migrations/versions/` and commit it with the model change. The message is shown to users in the upgrade notice, so write it in plain words. Then upgrade your own database with `vservx db upgrade`.

`tests/test_database.py` fails if a model change has no migration.
