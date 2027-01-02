# Configuration

Settings come from `VSERVX_*` environment variables, or from a `.env` file in the directory the app is started from. Environment variables win. `backend/.env.example` lists every option with its default.

In Docker, set them under `environment` of the `vservx` service in `compose.yaml`.

## Server

| Setting | Default | |
|---|---|---|
| `VSERVX_HOST` | `127.0.0.1` | Address to listen on |
| `VSERVX_PORT` | `5325` | Port to listen on |
| `VSERVX_UI_DIR` | `ui/dist` in the repo | The built web app |
| `VSERVX_CORS_ORIGINS` | `[]` | Other origins allowed to call the API with a signed-in session, as a JSON list. The web app doesn't need it. Each one can act as whoever is signed in, so list only ones you trust. |
| `VSERVX_DATA_DIR` | `~/.config/vservx` | The [data directory](#data-directory) |

## Sign-in

| Setting | Default | |
|---|---|---|
| `VSERVX_ACCESS_TOKEN_MINUTES` | `10080` | How long a sign-in lasts (7 days) |
| `VSERVX_ADMIN_NAME` | `Admin` | The first admin's name. This and the next two are used only while there are no accounts. |
| `VSERVX_ADMIN_EMAIL` | `admin@example.com` | The first admin's email |
| `VSERVX_ADMIN_PASSWORD` | none | The first admin's password. Unset: a random one is generated and printed once. |

## Watching servers

| Setting | Default | |
|---|---|---|
| `VSERVX_SSH_CONNECT_TIMEOUT` | `10` | Seconds each hop has to connect and sign in |
| `VSERVX_WATCH_ENABLED` | `true` | Watch servers at all |
| `VSERVX_USAGE_INTERVAL_SECONDS` | `5` | How often health, usage and GPUs are read |
| `VSERVX_DISCOVERY_INTERVAL_SECONDS` | `60` | How often vLLM instances are looked for |
| `VSERVX_HISTORY_MINUTES` | `30` | Usage history kept in memory for the charts |
| `VSERVX_HISTORY_POINTS` | `720` | Points a chart read returns when it doesn't ask for a number |
| `VSERVX_HISTORY_MAX_POINTS` | `2000` | Most points a chart read may ask for |
| `VSERVX_WATCH_CONCURRENCY` | `8` | Most servers doing SSH work at the same moment |
| `VSERVX_INSTANCE_TEST_TIMEOUT_SECONDS` | `30` | Seconds a model has to answer a [test](monitoring.md#testing-an-instance). Keep it below your reverse proxy's own limit, often 60. |
| `VSERVX_INSTANCE_TEST_MAX_TOKENS` | `16` | Most tokens a model may write in a test |

## Actions

For [actions](actions.md) on instances.

| Setting | Default | |
|---|---|---|
| `VSERVX_ACTIONS_ENABLED` | `true` | `false` keeps vservx read-only on every server |
| `VSERVX_ACTION_TIMEOUT_SECONDS` | `120` | The longest a start, stop, restart or force kill may take |
| `VSERVX_REDEPLOY_TIMEOUT_SECONDS` | `1800` | The same for a redeploy |
| `VSERVX_ACTION_OUTPUT_LINES` | `20` | Lines kept from a failed action's output |
| `VSERVX_PREFLIGHT_TIMEOUT_SECONDS` | `10` | The longest all [checks before a start](actions.md#checks-before-a-start) may take together |

## History store

The [history store](history-store.md) is used only when `VSERVX_HISTORY_URL` is set. The two `VSERVX_LOG_TAIL_*` settings are for running without one.

| Setting | Default | |
|---|---|---|
| `VSERVX_HISTORY_URL` | none | `postgresql://user:password@host:5432/database`. Unset: no store. |
| `VSERVX_HISTORY_RAW_DAYS` | `7` | Days of readings at full detail |
| `VSERVX_HISTORY_MINUTE_DAYS` | `90` | Days of one-minute averages |
| `VSERVX_HISTORY_HOUR_DAYS` | `365` | Days of one-hour averages |
| `VSERVX_MODEL_LOG_DAYS` | `7` | Days of vLLM output |
| `VSERVX_APP_LOG_DAYS` | `30` | Days of vservx's own log |
| `VSERVX_EVENT_DAYS` | `365` | Days of state changes |
| `VSERVX_AUDIT_DAYS` | `365` | Days of the audit |
| `VSERVX_LOG_INTERVAL_SECONDS` | `15` | How often each running instance's output is read |
| `VSERVX_LOG_FIRST_READ_LINES` | `2000` | Lines read the first time an instance's output is read |
| `VSERVX_LOG_LINES_PER_READ` | `5000` | Most lines kept from one read, newest kept, behind a "lines skipped" line |
| `VSERVX_LOG_LINE_BYTES` | `8192` | Longer lines are cut to this many bytes |
| `VSERVX_LOG_PAGE_LINES` | `200` | Lines in one page of stored output, when a read doesn't ask for a number |
| `VSERVX_LOG_PAGE_MAX_LINES` | `1000` | Most lines one page may ask for |
| `VSERVX_LOG_TAIL_LINES` | `500` | Without a store: lines the Logs tab reads, and the most it may ask for |
| `VSERVX_LOG_TAIL_SECONDS` | `5` | Without a store: one read of an instance's output serves every ask for this long |
| `VSERVX_HISTORY_PAGE_ROWS` | `100` | Audit entries or vservx log records in one page, when a read doesn't ask for a number |
| `VSERVX_HISTORY_PAGE_MAX_ROWS` | `500` | Most entries one page of the audit or vservx's log may ask for |

How the store reads, writes and looks after itself. The defaults suit most installs:

| Setting | Default | |
|---|---|---|
| `VSERVX_HISTORY_READ_TIMEOUT_SECONDS` | `3` | Time limit of each read, including getting a connection |
| `VSERVX_HISTORY_READ_FAILURES` | `3` | Failed reads in a row before reads skip the store for a while |
| `VSERVX_HISTORY_READ_PAUSE_SECONDS` | `30` | How long reads skip the store after those failures |
| `VSERVX_HISTORY_EVENT_LIMIT` | `2000` | Most state changes one read returns, newest kept |
| `VSERVX_HISTORY_CONNECT_TIMEOUT_SECONDS` | `10` | Time limit of each connection attempt |
| `VSERVX_HISTORY_RETRY_SECONDS` | `30` | Wait between attempts while unreachable or waiting for an upgrade |
| `VSERVX_HISTORY_POOL_SIZE` | `5` | Connections kept open to the store |
| `VSERVX_HISTORY_QUEUE_MB` | `64` | Records kept in memory while the store is unreachable; oldest dropped beyond it |
| `VSERVX_HISTORY_BATCH_SIZE` | `1000` | Records written per batch |
| `VSERVX_HISTORY_FLUSH_SECONDS` | `2` | Seconds between writes; a full batch is written at once |
| `VSERVX_HISTORY_BACKOFF_MIN_SECONDS` | `1` | Wait after a failed write, doubling each time |
| `VSERVX_HISTORY_BACKOFF_MAX_SECONDS` | `60` | Longest wait after failed writes |
| `VSERVX_HISTORY_STOP_FLUSH_SECONDS` | `5` | How long shutdown waits for queued records |
| `VSERVX_HISTORY_PARTITION_DAYS_AHEAD` | `2` | Day partitions made ahead of today |
| `VSERVX_HISTORY_DELETE_BATCH` | `10000` | Rows deleted per table on each expiry run, outside whole-day partitions |
| `VSERVX_HISTORY_MAINTAIN_SECONDS` | `60` | Seconds between partition and rollup runs |
| `VSERVX_HISTORY_EXPIRE_SECONDS` | `3600` | Seconds between expiry runs |
| `VSERVX_HISTORY_ROLLUP_BUCKETS` | `1440` | Rollup buckets computed per run, so a backlog is caught up in short steps |

## Data directory

Local data lives in `~/.config/vservx/`, or in the `vservx-data` volume in Docker. Back up this directory: apart from the [history store](history-store.md#backups), it holds everything vservx keeps.

| File | Purpose |
|---|---|
| `vservx.db` | SQLite database, created on the first start |
| `secret.key` | Encrypts stored passwords and saved keys. Back it up: without it, they can't be read. |
| `jwt.key` | Signs login tokens. Deleting it signs everyone out. |
| `backups/` | A copy of `vservx.db` made before each database upgrade. Never deleted automatically. |
