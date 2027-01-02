# Actions

Operators can start, stop, restart and force kill any instance vservx watches, from the instance's page. They can also redeploy one that runs from a docker compose file or as a systemd service.

Actions are off until the workspace's owner turns on **Allow actions** in the server's settings.

## What each one does

| Action | Container | systemd service |
|---|---|---|
| Start | `docker start` | `systemctl start` |
| Stop | `docker stop` | `systemctl stop` |
| Restart | `docker restart` | `systemctl restart` |
| Force kill | `docker kill` | `systemctl kill -s SIGKILL` |
| Redeploy | [A new container](#redeploying-a-compose-container) from its compose file | [`daemon-reload`](#redeploying-a-systemd-service), then a restart |

**Stop** gives vLLM time to finish: 10 seconds in Docker and 90 in systemd, unless the container or unit sets another. **Force kill** ends it at once, for when Stop doesn't work. A service that's still stopping reads Stopped and offers only Force kill.

**Stop lasts until something starts it.** A container with `restart: always` starts again when Docker or the server restarts, and an enabled service when the server does.

**Everything but Start asks first,** naming the instance, its model, its server and how many requests will be cut off. Start asks only when [a check](#checks-before-a-start) warns.

**One at a time.** An instance takes one action at a time, and a compose redeploy runs alone among the containers of its service.

**Time limit.** After 120 seconds (`VSERVX_ACTION_TIMEOUT_SECONDS`), or 30 minutes for a redeploy (`VSERVX_REDEPLOY_TIMEOUT_SECONDS`), an action is reported as failed, and vservx stops waiting. The command may still finish on the server, and the instance's state shows it when it does.

## Checks before a start

Before Start, Restart and Redeploy, vservx reads three things on the server:

| Check | Warns when |
|---|---|
| Port | another instance or program already uses a port this instance needs |
| GPU memory | its GPUs won't have enough free memory, and it says who uses the rest |
| Model | the model isn't on the server, or only a part of it is |

- **They never block.** With a warning the button reads "Restart anyway", and it's your decision.
- **Start** runs them first and goes ahead when none warns. **Restart** and **Redeploy** show them in their dialog, and you can press the button before they're done.
- **Its own port and memory don't count against it.** A restart gives both back, and so do the containers a redeploy replaces.
- **Redeploy** is checked with the compose file as it is now.
- **"Not checked"** means vservx can't tell, and says why. All checks together get 10 seconds (`VSERVX_PREFLIGHT_TIMEOUT_SECONDS`).

How much memory vLLM needs depends on its version. Before 0.34 it's `--gpu-memory-utilization` of each GPU's whole memory. Later versions use what's free, so only the size of the model's weights counts.

What they don't see:

- **Later changes.** Another instance that's still loading can take the memory a second later.
- **Options in a file** (`--config`), and those a script sets when it starts vLLM.
- **An edited unit file** that systemd hasn't loaded yet.
- **The size of a model that isn't on the server,** and options that shrink one while it loads.
- **Some models inside a container or a named volume.** Docker can't list a folder of weights without reading them all, which would block the container meanwhile. So only Hugging Face's cache, which holds links, is checked there, and the size of a model with a single weight file stays unknown. A model in a bind mount is read on the server and has neither limit.
- **LoRA adapters, a separate tokenizer or a draft model.**

When a start fails anyway, the instance's page shows [why it crashed](monitoring.md#why-it-crashed).

To read the compose file's settings, vservx runs `docker compose config` on the server and takes only the service's command, environment, image, ports, mounts, user, network and GPUs. Environment variables with secret-looking names stay there.

## The Allow actions switch

Only the workspace's owner can turn it on; for [This machine](servers.md#this-machine), only an app admin. Any operator can turn it off.

It turns itself off when the server may be another machine or user from then on:

- its address, sign-in user or kind changes
- another host key is accepted
- the route through its jump hosts changes, for a server that was never tested

To keep vservx read-only on every server, whatever its switch says, set `VSERVX_ACTIONS_ENABLED=false`.

## Who sees what

Everyone who can see the server sees what's running, who started it, and that it failed. Only operators and owners see a failed command's output, with secrets masked as in [Logs](monitoring.md#masking).

The database gets a row for every action before it runs: who, which instance, and how it ended. With a [history store](history-store.md), the audit gets an entry when it ends.

## Sudo for system services

Reading a system service needs no sudo, but acting on one usually does. vservx tries `systemctl`, then `sudo -n systemctl`, then `sudo` with the [same password as Docker](servers.md#docker-through-sudo). A user service never needs sudo.

To allow these actions without a password, and nothing else, list the exact commands for each service in a sudoers rule. For `vllm-llama.service`:

```
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl --no-ask-password start -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password stop -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password restart -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password stop --no-block -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password kill -s SIGKILL -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password daemon-reload
```

The fourth and fifth commands are for Force kill, and the last is for Redeploy. Leave out what you don't want to allow.

A rule for `systemctl` without its arguments, or with `*` in them, is root on that server: `systemctl` can load a unit file from anywhere, and `*` also matches spaces and other units' names.

## Redeploying a systemd service

Redeploy runs `systemctl daemon-reload`, then restarts the service, so it starts from its unit file as it is now. A plain Restart keeps using the file as systemd last loaded it. The dialog says whether the file changed since.

The reload covers every unit file on the server. It restarts nothing else, but an edit to another service takes effect at that service's next restart.

## Redeploying a compose container

Redeploy replaces the container with a new one, from its compose file as it is now. vservx runs `docker compose up -d --no-deps --force-recreate` for the container's service, with the project name, folder, compose files and env files that compose noted on the container when it started it. The project's other services aren't touched.

It needs the compose plugin (`docker compose`) on the server, not the old `docker-compose`.

### Checks before anything changes

1. **The files can be trusted.** The dialog lists each compose and env file with its owner, its last change, and anyone besides root and the sign-in user who can change it. A file that everyone on the server can change, itself or through a folder above it or a link on the way, is refused.
2. **compose accepts them,** and the service is still in them. The dialog names variables that aren't set, and the service's other containers, which are replaced or removed with it. When a network's settings changed in the file, compose 2 would cut off every container on it to apply them, so that's refused: run `docker compose up` for the whole project first.
3. **They're still the files you were shown.** They're checked again right before the old container is replaced, and a change since the dialog is refused.
4. **A trial container starts.** It's the same service, without its ports, running `true` instead of vLLM while the old container runs on. A missing image, device or GPU shows here.

The redeploy goes on when the connection to the server drops.

### Limits

- **vLLM's own errors come too late.** The trial can't find a wrong vLLM flag, and by then the old container is gone. Its settings are in [Snapshots](snapshots.md). Too little GPU memory shows in the [checks before a start](#checks-before-a-start).
- **Images aren't pulled again.** One that's already on the server is used as it is, unless the file's `pull_policy` says otherwise. A missing one is pulled.
- **Files that the compose file brings in,** with `include`, `extends` or a service's `env_file`, aren't checked for who can change them. A change to them since the dialog is still refused.
- **A missing folder isn't an error.** compose creates a bind mount's folder on the server when it isn't there, unless the file sets `create_host_path: false`.
- **Less is tried for some services.** With a fixed IP address, the old container still holds it, so the trial stops before its mounts and GPUs are tried.

### Containers without Redeploy

- Those from `docker run` or `docker compose run`. The menu says why.
- Those on [This machine](servers.md#this-machine) while vservx runs there as a systemd service, because restarting vservx could stop a redeploy halfway. The same machine added over SSH has it.
