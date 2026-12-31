# Architecture

```
┌──────────────┐        ┌───────────────────────────┐        SSH        ┌─────────────────────────────┐
│   Browser    │ <────> │    vservx (FastAPI)       │ <───────────────> │  GPU server(s)              │
│   (Svelte)   │  JSON  │  - SSH pool (asyncssh)    │                   │  - vLLM (Docker, systemd)   │
└──────────────┘        │  - discovery              │                   │  - nvidia-smi               │
                        │  - metrics poller         │                   └─────────────────────────────┘
                        │  - actions                │
                        │  - snapshots              │     no SSH        ┌─────────────────────────────┐
                        │  - SQLite                 │ <───────────────> │  This machine               │
                        └─────────────┬─────────────┘                   │  - vLLM (Docker, systemd)   │
                                      │                                 └─────────────────────────────┘
                                      ▼
                        ┌───────────────────────────┐
                        │  PostgreSQL (optional)    │
                        │  the history store        │
                        └───────────────────────────┘
```

## One process

vservx is a single Python process. It answers the API under `/api`, serves the built web app at `/`, and runs the watcher in the background.

The watcher keeps one SSH connection open to every watched server and holds what it sees in memory. API reads of instances, usage and GPUs are answered from there, so they never wait for a server. The web app polls the API every 5 seconds while its tab is visible.

An action also runs in the background. The request that starts it returns at once, and the server's watch shows how it goes.

## Code layout

| Path | Contents |
|---|---|
| `backend/api/main.py` | The app, its startup and shutdown, and serving the web app |
| `backend/api/cli.py` | The `vservx` command: `serve`, `db status`, `db upgrade` |
| `backend/api/config.py` | Settings from `VSERVX_*` environment variables or `.env` |
| `backend/api/routers/` | HTTP endpoints |
| `backend/api/schemas/` | Request and response models, which define the OpenAPI schema |
| `backend/api/service/` | The logic the routers call |
| `backend/api/models/` | The SQLite tables |
| `backend/api/db/` | The SQLite engine, encrypted columns, migrations and upgrades |
| `backend/api/auth/` | Passwords, session tokens, rate limits and workspace roles |
| `backend/api/ssh/` | Jump-host chains, host keys, private keys, `~/.ssh/config` import |
| `backend/api/watch/` | The watcher: Docker, systemd, vLLM, GPUs, logs, and the commands behind actions |
| `backend/api/snapshots/` | Launch settings, diffs, the `docker run` rebuild and key fingerprints |
| `backend/api/history/` | The history store: writing, reading, upkeep and its own migrations |
| `backend/tests/` | Backend tests |
| `ui/src/` | The web app |

## Tech stack

| Layer | Choice |
|---|---|
| Backend | Python, FastAPI |
| SSH | asyncssh |
| Storage | SQLite via SQLAlchemy (async), with Alembic migrations; optional PostgreSQL for history |
| Secrets | Encrypted at rest (Fernet); account passwords hashed with Argon2 |
| Frontend | Svelte 5 and Vite, TypeScript, Tailwind CSS with shadcn-svelte |
| Charts | uPlot |
| Live updates | Polling |
