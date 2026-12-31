# Snapshots

vservx remembers how each vLLM container or systemd service was launched, so one that's gone can be started again and a redeploy can be traced. Open them with **Snapshots** in the server's header, or the history icon on an Instances row.

## When one is taken

A snapshot is taken the first time vservx sees an instance, and again whenever it's recreated or its launch settings change. Restarts, reordered env vars and vservx restarting don't count as changes.

The launch settings are also read again before every [action](actions.md) that ends an instance, and saved if they changed.

## Bringing a container back

Each container snapshot shows a rebuilt `docker run` with Copy. A line under it lists what the rebuild covers, and containers started by docker compose say so.

Secrets appear as placeholders such as `-e HF_TOKEN=<HF_TOKEN>` and `--api-key <VLLM_API_KEY>`. They're left unquoted, so pasting one unfilled fails in the shell.

## Bringing a systemd service back

A service's snapshot holds its unit text (the unit file and its drop-ins) from `systemctl cat`, in place of a `docker run`. The `systemctl daemon-reload` and `enable --now` commands to bring it back follow it, without sudo for a user unit.

Secrets are masked before anything is stored:

- `Environment=` values with secret-looking names
- secret flags such as `--api-key` on `Exec*=` lines
- the values of `SetCredential=`

`EnvironmentFile=` contents are never read.

A unit snapshot changes when its masked text changes, or when vLLM's version changes after a restart (a `pip install -U vllm` leaves the unit file alone).

## Change list and compare

The change list, per instance and for the whole server, is newest first. Each entry shows when it happened, its kind (first seen, recreated, recreated with the same config, changed, removed), what differs from the snapshot before, and the container IDs.

Any two snapshots on a server can be compared, with their commands as a line diff. A container recreated in the last 24 hours gets a "changed" tag in the table.

## Removed instances

A container that's `docker rm`'d keeps its snapshots. It stays greyed in the Instances table for 7 days, and in the server's change list for good. A service counts as removed when its unit file is gone.

Nothing is marked removed when the server can't be reached or `docker ps` fails.

## API key fingerprint

The vLLM API key is kept only as an 8-character keyed fingerprint (HMAC, keyed from vservx's key file). **Check a key** tells anyone who can see the server whether a key they found matches, at most 10 times a minute per person. No secret value is ever stored.
