# Metrics and logs

## Metrics

Every 5 seconds vservx reads each ready instance's `/health` and Prometheus `/metrics` from the server's own side, and keeps:

- **Load:** running and waiting requests
- **KV cache:** cache usage percentage
- **Throughput:** prompt and output tokens per second
- **Latency:** time to first token, averaged over the last minute
- **GPU:** utilization, memory and temperature from `nvidia-smi`, and which instances use each GPU

## Charts

An instance's panels and the server's GPU history work two ways.

**Without a [history store](history-store.md),** the last 30 minutes (`VSERVX_HISTORY_MINUTES`) are kept in memory, and start again empty when vservx restarts.

**With one,** the range picker reaches back as far as the store keeps one-minute averages, 90 days by default. An instance's state changes show as dashed markers on its panels. Ranges past the in-memory window are read from the store, at a coarser step the longer they are. While the store can't answer, the charts show the in-memory window with a notice.

## Logs

An instance's **Logs** tab shows vLLM's output: `docker logs` for a container, `journalctl` for a systemd service.

**Without a history store,** the tab reads the newest 500 lines when it opens or refreshes, and nothing is kept.

**With one,** every running instance's new output is read every 15 seconds (`VSERVX_LOG_INTERVAL_SECONDS`), and once more as soon as it stops or stops being ready, so a crash's last lines are kept. The tab follows the dashboard's range, filters by level and text on the server, and loads older lines a page at a time. Lines are kept for 7 days (`VSERVX_MODEL_LOG_DAYS`).

### Masking

Secrets are masked before a line is stored or shown:

- the instance's API key, wherever it appears
- `--api-key` and other secret flags
- `api_key=` and `hf_token=` in vLLM's printed arguments
- `Bearer` tokens and `hf_…` tokens
- secret-looking `NAME=value` env values

Colour codes are removed, and lines longer than 8 KB are cut.

### Request lines

vLLM's per-request lines (such as `Received request …`) can include prompts. They're dropped unless the server's **Keep request lines** switch is on. Operators and owners can switch it. Switching it off deletes the request lines already stored for that server.

### When a log can't be read

- **System services.** Reading a system service's journal needs the signed-in user to be in the `systemd-journal` group (or `adm` on some distributions), without sudo. The server's watch says when the group is missing. A user service's journal is usually readable by its own user.
- **vservx in a container.** To read This machine's journal, [mount it and add the group's number](installation.md#parts-of-composeyaml).
- **Docker log drivers.** Docker can read a container's output only with a log driver that keeps it locally (`json-file`, `local` or `journald`). The instance says so when its driver doesn't.
