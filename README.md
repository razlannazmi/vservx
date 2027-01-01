# vservx

> Point it at a server, see your vLLMs. No agents, no config.

**vservx** ("vLLM-serve-all") monitors and manages vLLM instances on GPU servers. It connects over SSH, finds every running vLLM instance, and shows its health, load and GPU usage in a web dashboard. You don't install anything on the servers.

Without it, finding out which models are running, on which ports, and how busy they are usually means signing in to each box and running commands by hand.

## Features

- **Discovery:** finds vLLM in Docker containers and systemd services, over SSH (through any number of jump hosts) or on the machine vservx runs on.
- **Live metrics:** requests, KV cache, tokens per second, time to first token and GPU use, read every 5 seconds.
- **Test:** send a model one tiny request, and see whether it answers and how fast.
- **Logs:** each instance's output, with secrets masked.
- **Actions:** start, stop, restart, force kill and redeploy. They're off until a workspace's owner allows them on a server.
- **Snapshots:** how each instance was launched, what changed since, and the command to bring it back.
- **Workspaces:** share servers and SSH keys with a team, with viewer, operator and owner roles.
- **History store (optional):** a PostgreSQL database that keeps charts, logs and an audit across restarts.

## Quick start

You need a Linux machine with Docker and the compose plugin.

1. Get the code and start vservx. If the machine has no NVIDIA container toolkit, delete the `deploy` block of the `vservx` service in `compose.yaml` first, or it won't start.

   ```bash
   git clone https://github.com/razlannazmi/vservx.git
   cd vservx
   docker compose up -d
   ```

2. Find the admin account's generated password in the log. It's printed once.

   ```bash
   docker compose logs vservx
   ```

3. Open http://127.0.0.1:5325 on that machine and sign in as `admin@example.com`.
4. Create a workspace, add a server, and test its connection. vservx watches the server once the test passes.

To open it from other machines, or to run it without Docker, follow the [installation guide](docs/installation.md).

## Documentation

**Using vservx**

| Guide | What's in it |
|---|---|
| [Connecting servers](docs/servers.md) | What a server needs, SSH keys, jump hosts, host keys, Docker through sudo, watching this machine |
| [Finding instances](docs/discovery.md) | How containers and systemd services are recognised, and what each state means |
| [Metrics and logs](docs/monitoring.md) | What's read, the charts, testing an instance, the Logs tab and masking |
| [Actions](docs/actions.md) | Start, stop, restart, force kill and redeploy, and what each one checks |
| [Snapshots](docs/snapshots.md) | Launch settings, the change list, and bringing an instance back |
| [Accounts and workspaces](docs/accounts.md) | Sign-up, roles, sessions and the audit |

**Running vservx**

| Guide | What's in it |
|---|---|
| [Installation](docs/installation.md) | Docker, from source, reverse proxies, and what Docker access allows |
| [Configuration](docs/configuration.md) | Every `VSERVX_*` setting, and the files to back up |
| [History store](docs/history-store.md) | Keeping history in PostgreSQL |
| [Upgrades](docs/upgrades.md) | Database upgrades, and going back to a backup |

**Working on vservx**

| Guide | What's in it |
|---|---|
| [Architecture](docs/architecture.md) | How it fits together, the code layout and the tech stack |
| [Development](docs/development.md) | Setup, tests, API types and database migrations |
