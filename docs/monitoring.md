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

## Testing an instance

Ready means vLLM's `/health` answered. A stuck model can still pass that. **Test**, on a ready instance's page, sends the model one tiny request and shows whether it answered and how fast.

vservx tries these in order, and stops at the first one the model takes:

| | Path | Prompt |
|---|---|---|
| Chat | `/v1/chat/completions` | `vservx test: reply with the word OK.` |
| Completion | `/v1/completions` | `vservx test: the capital of France is` |
| Embedding | `/v1/embeddings` | `vservx test: reply with the word OK.` |

The model may write 16 tokens (`VSERVX_INSTANCE_TEST_MAX_TOKENS`), and has 30 seconds for all tries together (`VSERVX_INSTANCE_TEST_TIMEOUT_SECONDS`). After that vservx hangs up.

| Result | What it means |
|---|---|
| **Working** | It answered. The page shows the time to the first token, the total time and the answer. What the answer says isn't judged. |
| **Slow** | It began to answer, and didn't finish in time |
| **No answer**, busy | Nothing came, but the instance produced tokens for other requests meanwhile, such as long answers |
| **No answer**, may be stuck | Nothing came, and the instance produced nothing for anyone. A very long prompt looks the same until vLLM has read all of it, so test again in a minute |
| **Not working** | vLLM answered with an error, closed its port, or dropped the connection. The title says which, with the status code: `Not working: HTTP 503 Service Unavailable` |
| **Unable to test** | Says nothing about the model: vLLM wants an API key vservx doesn't know, the model takes none of the three requests (a reranker, for example), or vservx lost its connection to the server |

When no answer came, the page also says how far the request got: vLLM accepted it, or never confirmed that it got it. An embedding request can't tell.

Good to know:

- Every member can test, viewers too. It changes nothing on the server, so it doesn't need **Allow actions**.
- Nothing is sent until someone presses Test. One test runs per instance at a time, and whoever presses Test meanwhile gets its result.
- The result isn't stored. The request counts in the instance's charts like any other.
- When the server allows no SSH port forwarding, the page shows only the total time.

**Recognising a test.** In vLLM's request log or traces, look for a prompt that starts with `vservx test:`. From vLLM 0.7.0 on, the request ID also holds `vservx-test-` and eight characters, as in `chatcmpl-vservx-test-1a2b3c4d`. vservx calls vLLM directly, so a tool such as Langfuse shows the test only when vLLM itself sends it traces, and not when a gateway in front of vLLM does.

## Why it crashed

When an instance reads Crashed or Restarting, its page shows why: a sentence for the causes vservx knows, and vLLM's own line under it.

```
Not enough free GPU memory: 9.2 GiB free, 21.6 GiB needed.
ValueError: Free memory on device cuda:0 (9.2/24.0 GiB) on startup is less than desired GPU memory utilization …
```

- **Known causes:** GPU memory, the KV cache, no GPU, a port in use, a model that's gated, not found or can't be downloaded, an unknown option, a model this vLLM doesn't support, and a full disk. Any other error shows only vLLM's line.
- **A container that restarts over and over** reads Starting most of the time. Its page shows why the run before failed, under "The previous run failed:".
- **Where it comes from:** the last 500 lines of that run's output (`VSERVX_LOG_TAIL_LINES`), read once per run. It needs no history store, and nothing is stored.
- **What doesn't count:** errors vLLM went on after. vservx knows that from a successful `/health` request after them, so it can't tell when vLLM doesn't log those.
- **Who sees it:** everyone who can see the instance's logs. Secrets are [masked](#masking) the same way.
- **When nothing shows,** vservx can't read the output, or found no error in it. An instance killed for running out of the server's memory says so instead, and a stopped one shows nothing.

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
