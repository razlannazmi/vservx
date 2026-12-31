# History store

Without a history store, usage history lives in memory for `VSERVX_HISTORY_MINUTES` (30 by default) and is lost on restart. With one, vservx keeps these in a PostgreSQL database:

- usage and GPU history
- instances' state changes
- model logs
- the [audit](accounts.md#audit) of who changed what
- vservx's own log

App data (accounts, workspaces, servers, snapshots) stays in SQLite either way.

## Setting it up

You need PostgreSQL 14 or newer and an empty database. It needs no extensions, and vservx creates its tables. Set the address and restart vservx:

```bash
VSERVX_HISTORY_URL=postgresql://user:password@host:5432/database
```

How long each kind of history is kept, and how the store reads and writes, are in the [settings](configuration.md#history-store).

### In Docker

`compose.yaml` has a PostgreSQL service ready. Put a password and the matching URL in a `.env` file next to it:

```bash
VSERVX_HISTORY_PASSWORD=<a long random password>
VSERVX_HISTORY_URL=postgresql://vservx:<the same password>@127.0.0.1:5432/vservx
```

Then start with the `history` profile:

```bash
docker compose --profile history up -d
```

PostgreSQL listens on the host's loopback only (`127.0.0.1:5432`), and keeps its data in the `vservx-history` volume.

## When the database can't be reached

vservx keeps running. Records wait in memory, up to `VSERVX_HISTORY_QUEUE_MB`, with the oldest dropped first, and charts show the in-memory window.

## Backups

vservx doesn't back up the store. Use `pg_dump`:

```bash
pg_dump -Fc -f vservx-history.dump "$VSERVX_HISTORY_URL"
```

Do this before every [upgrade](upgrades.md#the-history-store) too.

## Reading it from Grafana

Grafana, or any other PostgreSQL client, can read the store. Give it its own read-only PostgreSQL user.
