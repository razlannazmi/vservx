# Finding instances

vservx watches every [tested server](servers.md#connection-test) all the time, over one SSH connection per server that it keeps open. It looks for vLLM containers and systemd services every minute, and when you press Refresh. Plain processes, started without Docker or systemd, aren't found yet.

Each instance shows its state, model, port, context length, GPUs and vLLM version, plus the image for a container.

## States

| State | Meaning |
|---|---|
| Ready | vLLM answers its health check |
| Starting | It's running, but vLLM hasn't answered yet |
| Not responding | It was ready, but doesn't answer now |
| Unreachable | vservx has no way to reach its port; the instance says why |
| Restarting | Docker or systemd is restarting it |
| Crashed | It exited with an error code or ran out of memory. A force-killed container reads this too. |
| Stopped | It exited normally, or hasn't been started |
| Paused | Paused in Docker. Services can't be. |

A crashed container shows its exit code, whether it ran out of memory, and how often Docker restarted it. A failed service shows the same from systemd.

## Docker containers

Containers are found with `docker ps` and `docker inspect`. One counts as vLLM when its image or its command mentions vLLM, so custom images are found too.

### Environment variables

Env vars with ordinary names come back in full, for [snapshots](snapshots.md). Secret-looking ones are filtered on the server, inside the `docker inspect` template, so only their names cross SSH.

A name counts as secret when, upper-cased, it:

- contains `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `API_KEY`, `ACCESS_KEY`, `PRIVATE_KEY` or `CREDENTIAL`, or
- ends in `_KEY`.

So `HF_TOKEN`, `OPENAI_API_KEY` and `AWS_SECRET_ACCESS_KEY` are caught.

The one exception is `VLLM_API_KEY`. Its value is held in memory only, to ask `/v1/models` for the context length and to fingerprint it.

If a server's Docker is too old to run the filter, every env var comes back as a name only.

## systemd services

Services are found with `systemctl`, which needs no sudo. A server without systemd is skipped without an error.

A unit counts as vLLM when its `ExecStart` runs vLLM: `vllm serve …` or `python -m vllm.entrypoints.openai.api_server …`. The port, model, context length and `--host` come from `ExecStart`, and `VLLM_API_KEY` from `Environment=`. vLLM is reached at `127.0.0.1` unless `--host` names an address other than `0.0.0.0` or `::`.

Instance rows read `systemd · <unit>`, or `systemd --user · <unit>` for a user service.

**Wrapper scripts.** A unit whose name contains `vllm` but whose `ExecStart` isn't recognised (for example `ExecStart=/opt/start-vllm.sh`) is checked while it runs. vservx reads the command lines of the processes in its cgroup. If one is a vLLM process, the unit counts, and its settings come from that command line. A stopped wrapper unit is shown once it has been confirmed this way; one that has never been seen running isn't. A running unit whose file systemd can no longer read is checked the same way, whatever its name.

**User services.** On SSH servers, vservx also reads the `systemctl --user` services of the user it signs in as. It skips them silently when that user has no user bus. Other users' services are never read.

**Skipped units.** A unit whose `ExecStart` runs `docker run`, `docker start`, `docker compose` or `podman` is skipped. A Docker container it starts is found through Docker.

**Secrets.** `Environment=` values whose names look secret are filtered on the server, by the same rules as a container's env vars, so only their names cross SSH. `EnvironmentFile=` contents are never read, so a setting that lives only there isn't seen.
