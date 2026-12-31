# Upgrades

A new version of vservx can change the database's tables. vservx never changes an existing database on its own. When it starts on a database that is older than the code, it waits until someone runs the upgrade.

While it waits, only app admins can sign in, `/api/health` reports `"database": "upgrade_required"`, and every other API call returns 503 with `"code": "database_upgrade_required"`.

## Running the upgrade

An admin runs it in either of two ways:

- **In the web app:** the upgrade notice's button, which calls `POST /api/database/upgrade`. `GET /api/database` lists what the upgrade will change.
- **From the command line:** `vservx db upgrade`, or `docker compose exec vservx vservx db upgrade` in Docker. `vservx db status` shows whether an upgrade is waiting.

Both back up the database to `backups/` in the [data directory](configuration.md#data-directory) first, then apply every change in one transaction, so a failed upgrade leaves the database as it was. vservx carries on without a restart, and `GET /api/database` reports when the last upgrade happened and who ran it.

## Going back to a backup

1. Stop vservx.
2. Replace `vservx.db` with the backup file.
3. Delete `vservx.db-wal` and `vservx.db-shm` if they exist.
4. Start the vservx version that matches the backup.

An older vservx can't open a newer one's database. It reports `"database": "newer_than_app"` instead.

## Databases from before migrations

A database created before vservx had migrations can't be upgraded, and vservx refuses to start on one. Move it aside or delete it, and vservx creates a new one.

## The history store

The [history store](history-store.md) has its own upgrades, run the same two ways. The button and `vservx db upgrade` upgrade SQLite first, then the store. `vservx db status` and `GET /api/database` show both.

Unlike SQLite, a store that needs an upgrade doesn't stop the API. History isn't kept until it's upgraded, and charts show the in-memory window.

vservx doesn't back up the store, so [back it up](history-store.md#backups) before upgrading. A store written by a newer vservx is left alone, and reports `newer_than_app`.
