# vservx

> Point it at a server, see your vLLMs. No agents, no config.

**vservx** ("vLLM-serve-all") is a lightweight, agentless tool for monitoring vLLM instances on remote GPU servers. It connects over SSH, finds every running vLLM instance, and shows its health, load, and GPU usage in a web dashboard. You don't install anything on the servers.

## Why

On bare GPU servers, checking which models are running, on which ports, and how busy they are usually means SSH-ing into each box and running commands by hand. vservx puts all of that in one place.

## Key Components

### SSH Connection
- Connect with host, port, username, and a password or a saved key
- **Saved keys:** upload or paste a private key once, give it a name, and pick it for any number of servers. Replacing it updates every server that uses it.
- **Jump hosts:** any saved server can be the jump host for another, and chains can be any length (laptop → bastion-1 → bastion-2 → gpu-7). Each hop uses its own credentials.
- **Connection test:** test a saved server, or its settings before saving. The result shows each hop in order and, if one fails, which one and why.
- **Host keys remembered:** vservx records each server's host key on the first successful login and refuses to connect if it changes, until an operator of its workspace accepts the new key. A new address, or a new host key, also needs the stored passwords typed again, so a password is never sent to a machine it wasn't saved for. A new sign-in user needs the sudo password again. Servers behind a jump host that changed this way lose their saved passwords if they never passed a connection test. With an SSH key there's no password to send at all.
- Import from `~/.ssh/config`: upload your SSH config to get pre-filled servers to review; nothing is saved until you confirm. (API only; the web app doesn't offer it yet.)
- Nothing is installed on the remote server, and nothing on the machine running vservx (its `~/.ssh`, agent or config) is used

### Discovery
vservx watches every saved server that has passed a connection test, all the time, over one SSH connection per server that it keeps open. It looks for vLLM containers and systemd services every minute (and when you press Refresh). Nothing is installed on the server, but it needs:

- **Docker.** vLLM containers are found with `docker ps` and `docker inspect`. A container counts as vLLM when its image or its command mentions vLLM, so custom images are found too.
- **systemd.** vLLM run as a systemd service is found with `systemctl`, which needs no sudo; only [actions](#actions) on system services do. A server without systemd is skipped without an error. (Plain processes aren't found yet.)
- **`nvidia-smi`** for the GPU panel. Optional.
- **SSH TCP forwarding** (`AllowTcpForwarding`, on by default) **or `curl`** on the server, to reach vLLM's port from the server's own side. vLLM's port never needs to be exposed.

**Docker through sudo.** If your user can't run `docker` directly, vservx tries `sudo -n docker`, then `sudo` with a password: the server's sign-in password, or the sudo password in its settings for servers that sign in with a key. The password goes to sudo on standard input, never on a command line. Only docker runs through sudo (`docker ps`, `inspect` and `logs` for watching, and `start`, `stop`, `restart` and `kill` when someone uses an [action](#actions)), and `systemctl` for actions on system services. The safer setup is a sudoers rule that lets your user run only docker without a password, which vservx picks up by itself:

```
<user> ALL=(root) NOPASSWD: /usr/bin/docker
```

Being able to run docker is still root on that server, through this rule or the `docker` group: a container can mount the whole disk. Treat the account vservx signs in with that way.

**Which servers are watched.** Servers marked "jump host only" aren't searched. A server is watched only once a connection test has recorded its host key (and its jump hosts'), so vservx never starts trusting a key in the background. A rejected sign-in stops the watching until the server's settings change or a connection test passes, instead of retrying a wrong password.

**A container's environment.** Non-secret env vars come back in full, for snapshots. Secret-looking ones are filtered on the server, inside the `docker inspect` template, so only their names cross SSH. A name counts as secret when, upper-cased, it contains `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `API_KEY`, `ACCESS_KEY`, `PRIVATE_KEY` or `CREDENTIAL`, or ends in `_KEY` (so `HF_TOKEN`, `OPENAI_API_KEY` and `AWS_SECRET_ACCESS_KEY` are caught). The one exception is `VLLM_API_KEY`: its value is held in memory only, to ask `/v1/models` for the context length and to fingerprint it. If a server's Docker is too old to run the filter, every env var comes back as a name only.

**systemd services.** A unit counts as vLLM when its `ExecStart` runs vLLM (`vllm serve …` or `python -m vllm.entrypoints.openai.api_server …`). The port, model, context length and `--host` come from `ExecStart`, and `VLLM_API_KEY` from `Environment=`. vLLM is reached at `127.0.0.1` unless `--host` names an address other than `0.0.0.0` or `::`. Instance rows read `systemd · <unit>`, or `systemd --user · <unit>` for a user service.

- **Wrapper scripts.** A unit whose name contains `vllm` but whose `ExecStart` isn't recognised (for example `ExecStart=/opt/start-vllm.sh`) is checked while it runs: vservx reads the command lines of the processes in its cgroup. If one is a vLLM process, the unit counts and its settings come from that command line. A stopped wrapper unit is shown once it has been confirmed this way; one that has never been seen running isn't. A running unit whose file systemd can no longer read is checked the same way, whatever its name.
- **User services.** On SSH servers, vservx also reads the `systemctl --user` services of the user it signs in as. It skips them silently when that user has no user bus. Other users' user services are never read.
- **Skipped.** A unit whose `ExecStart` runs `docker run`, `docker start`, `docker compose` or `podman` is skipped, since its container is found through Docker. `EnvironmentFile=` contents are never read, so a setting that lives only there isn't seen.
- **Secrets.** `Environment=` values whose names look secret are filtered on the server, by the same rules as a container's env vars, so only their names cross SSH.
- **Actions need more than reading.** [Actions](#actions) on a system service try `systemctl`, then `sudo -n systemctl`, then `sudo` with the same password as Docker. A user service never needs sudo.

To allow those actions without a password, and nothing else, list the exact commands for each service in a sudoers rule. For `vllm-llama.service`:

```
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl --no-ask-password start -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password stop -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password restart -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password stop --no-block -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password kill -s SIGKILL -- vllm-llama.service, \
    /usr/bin/systemctl --no-ask-password daemon-reload
```

The fourth and fifth commands are for Force kill, and the last is for Redeploy. Leave out what you don't want to allow. A rule for `systemctl` without its arguments, or with `*` in them, is root on that server: `systemctl` can load a unit file from anywhere, and `*` also matches spaces and other units' names.

Each instance shows its state (Ready, Starting, Not responding, Restarting, Crashed, Stopped, Paused), model, port, context length, GPUs, and vLLM version, plus the image for a container. A crashed container shows its exit code, whether it ran out of memory, and how often Docker restarted it; a failed service shows the same from systemd. Paused only applies to containers.

### This machine
vservx can watch the machine it runs on, with no SSH. Pick **This machine** when you add a server. vservx then runs its commands as its own user and reaches vLLM's port directly. It finds containers and systemd services the same way as on an SSH server. In a container, it reads system services only.

- **Admins only.** Only app admins see the choice, and only they can switch a server to or from this machine or change its sudo password. The API enforces this on every endpoint that takes server settings, including a connection test of unsaved settings. Other members of the workspace can still see the server, and operators can rename and delete it. Anyone who can see the server can see the host's containers and services, including env values in snapshots whose names don't look secret.
- **Admin-owned workspaces only.** It can only be added to a workspace whose owner is an app admin, because the workspace's members are the whole access control. At most one per workspace, and it can't be a jump host or sit behind one. Handing such a workspace to a non-admin is refused while it holds this machine.
- **Linux only.** Elsewhere the choice shows as unavailable, with the reason.
- **When the owner stops being an admin.** If the owner is demoted or their account is disabled, this machine stops being watched and the server shows `Needs an admin owner`. Its instances, GPUs and snapshots are hidden from everyone but app admins until an admin owns the workspace again.
- **Docker.** The same order as SSH servers: `docker`, then `sudo -n docker`, then `sudo` with the sudo password from the server's settings.
- **Watched at once.** There's no host key to record, so it needs no connection test first. A test still works and reports the hostname and whether Docker and systemd can be reached.

To run vservx in a container and watch its host, use [Run in Docker](#run-in-docker). The server's watch and connection test then name any missing part (the Docker proxy or `DOCKER_HOST`, the D-Bus socket or systemd directory, the host PID namespace, or GPUs).

### Metrics
Every 5 seconds vservx reads each ready instance's `/health` and Prometheus `/metrics` through the SSH connection, and keeps:

- **Load:** running and waiting requests
- **KV cache:** cache usage percentage
- **Throughput:** prompt and output tokens per second
- **Latency:** time to first token, averaged over the last minute
- **GPU:** utilization, memory and temperature from `nvidia-smi`, and which containers use each GPU

The charts, an instance's panels and the server's GPU history, work two ways:

- **Without a history store:** the last 30 minutes (`VSERVX_HISTORY_MINUTES`) are kept in memory, and start again empty when vservx restarts.
- **With a history store:** the range picker reaches back as far as the store keeps one-minute averages (90 days by default), and an instance's state changes show as dashed markers on its panels. Ranges past the in-memory window are read from the store, at a coarser step the longer they are. While the store can't answer, the charts show the in-memory window with a notice. Setting one up: [History store](#history-store).

### Logs
An instance's **Logs** tab shows vLLM's output: `docker logs` for a container, `journalctl` for a systemd service.

- **With a history store:** every running instance's new output is read every 15 seconds (`VSERVX_LOG_INTERVAL_SECONDS`), and once more as soon as it stops or stops being ready, so a crash's last lines are kept. The tab follows the dashboard's range, filters by level and text on the server, and loads older lines a page at a time. Lines are kept for 7 days (`VSERVX_MODEL_LOG_DAYS`).
- **Without one:** the tab reads the newest 500 lines when it opens or refreshes, and nothing is kept.
- **Masking.** Secrets are masked before a line is stored or shown: the instance's API key wherever it appears, `--api-key` and other secret flags, `api_key=` and `hf_token=` in vLLM's printed arguments, `Bearer` tokens, `hf_…` tokens and secret-looking `NAME=value` env values. Colour codes are removed, and lines longer than 8 KB are cut.
- **Request lines.** vLLM's per-request lines (such as `Received request …`) can include prompts, so they're dropped unless the server's **Keep request lines** switch is on. Operators and owners can switch it. Switching it off deletes the request lines already stored for that server.
- **System services' output.** Reading a system service's journal needs the signed-in user to be in the `systemd-journal` group (or `adm` on some distributions), without sudo. A user service's journal is usually readable by its own user. The server's watch says when the group is missing. For [Run in Docker](#run-in-docker), mount the host's journal and add the group's number.
- **Docker log drivers.** Docker can read a container's output only with a log driver that keeps it locally (`json-file`, `local` or `journald`). The instance says so when its driver doesn't.

### Actions
Operators can start, stop, restart and force kill any instance vservx watches, from the instance's page, and redeploy one that runs from a docker compose file or as a systemd service. Actions are off until the workspace's owner turns on **Allow actions** in the server's settings.

- **The switch.** Only the owner can turn it on; for [This machine](#this-machine), only an app admin. Any operator can turn it off. It turns itself off when the server may be another machine or user from then on: its address, sign-in user or kind changes, another host key is accepted, or, for a server that was never tested, the route through its jump hosts changes.
- **What each does.** Start, Stop, Restart and Force kill run `docker start`, `stop`, `restart` and `kill` on a container, or `systemctl start`, `stop`, `restart` and `kill -s SIGKILL` on a service. Stop gives vLLM time to finish: 10 seconds in Docker and 90 in systemd, unless the container or unit sets another. Force kill ends it at once, for when Stop doesn't work. A service that's still stopping reads Stopped and offers only Force kill.
- **Redeploying a systemd service** runs `systemctl daemon-reload`, then restarts the service, so it starts from its unit file as it is now. A plain Restart keeps using the file as systemd last loaded it. The dialog says whether the file changed since. The reload covers every unit file on the server: it restarts nothing else, but an edit to another service takes effect at that service's next restart.
- **Redeploying a compose container** replaces it with a new one, from its compose file as it is now. [How that works](#redeploying-a-compose-container) is described below.
- **Asking first.** Everything but Start asks, naming the instance, its model, its server and how many requests will be cut off.
- **Stop lasts until something starts it.** A container with `restart: always` starts again when Docker or the server restarts, and an enabled service when the server does.
- **One at a time.** An instance takes one action at a time, and a compose redeploy runs alone among the containers of its service. Everyone who can see the server sees what's running, who started it, and that it failed. Only operators and owners see a failed command's output, with secrets masked as in [Logs](#logs).
- **What's recorded.** The database gets a row for every action before it runs: who, which instance, and how it ended. With a [history store](#history-store), the audit gets an entry when it ends.
- **Time limit.** After 120 seconds (`VSERVX_ACTION_TIMEOUT_SECONDS`), or 30 minutes for a redeploy (`VSERVX_REDEPLOY_TIMEOUT_SECONDS`), an action is reported as failed, and vservx stops waiting. The command may still finish on the server, and the instance's state shows it when it does.
- **Keeping vservx read-only.** With `VSERVX_ACTIONS_ENABLED=false`, nobody can act on any server, whatever its switch says.

#### Redeploying a compose container

vservx runs `docker compose up -d --no-deps --force-recreate` for the container's service, with the project name, folder, compose files and env files that compose noted on the container when it started it. The project's other services aren't touched. It needs the compose plugin (`docker compose`) on the server, not the old `docker-compose`.

Nothing changes until these have passed:

1. **The files can be trusted.** The dialog lists each compose and env file with its owner, its last change, and anyone besides root and the sign-in user who can change it. A file that everyone on the server can change, itself or through a folder above it or a link on the way, is refused.
2. **compose accepts them,** and the service is still in them. The dialog names variables that aren't set, and the service's other containers, which are replaced or removed with it. When a network's settings changed in the file, compose 2 would cut off every container on it to apply them, so that's refused: run `docker compose up` for the whole project first.
3. **They're still the files you were shown.** They're checked again right before the old container is replaced, and a change since the dialog is refused.
4. **A trial container starts.** It's the same service, without its ports, running `true` instead of vLLM while the old container runs on. A missing image, device or GPU shows here.

The redeploy goes on when the connection to the server drops.

What to know before using it:

- **vLLM's own errors come too late.** The trial can't find a wrong vLLM flag or too little GPU memory, and by then the old container is gone. Its settings are in [Snapshots](#snapshots).
- **Images aren't pulled again.** One that's already on the server is used as it is, unless the file's `pull_policy` says otherwise. A missing one is pulled.
- **Files that the compose file brings in,** with `include`, `extends` or a service's `env_file`, aren't checked for who can change them. A change to them since the dialog is still refused.
- **A missing folder isn't an error.** compose creates a bind mount's folder on the server when it isn't there, unless the file sets `create_host_path: false`.
- **Less is tried for some services.** With a fixed IP address, the old container still holds it, so the trial stops before its mounts and GPUs are tried.
- **Not for every container.** Those from `docker run` or `docker compose run` have no Redeploy; the menu says why. Neither do containers on [This machine](#this-machine) while vservx runs there as a systemd service, because restarting vservx could stop a redeploy halfway. The same machine added over SSH has it.

### Snapshots
vservx remembers how each vLLM container or systemd service was launched, so one that's gone can be started again and a redeploy can be traced. Open them with **Snapshots** in the server's header, or the history icon on an Instances row.

- **Automatic capture.** A snapshot is taken the first time vservx sees a container, and again whenever it's recreated or its launch config changes. Restarts, reordered env vars and vservx restarting don't count as changes.
- **A command to bring it back.** Each snapshot shows a rebuilt `docker run` with Copy. Secrets appear as placeholders such as `-e HF_TOKEN=<HF_TOKEN>` and `--api-key <VLLM_API_KEY>`, left unquoted so pasting one unfilled fails in the shell. A line under it lists what the rebuild covers, and containers started by docker compose say so.
- **Change list and compare.** Per container and for the whole server, newest first: when it happened, the kind (first seen, recreated, recreated with the same config, changed, removed), what differs from the snapshot before, and the container IDs. Any two snapshots on a server can be compared, with their commands as a line diff. A container recreated in the last 24 hours gets a "changed" tag in the table.
- **Removed containers.** A container that's `docker rm`'d keeps its snapshots. It stays greyed in the Instances table for 7 days and in the server's change list for good. Nothing is marked removed when the server can't be reached or `docker ps` fails.
- **systemd units.** A service's snapshot holds its unit text (the unit file and its drop-ins) from `systemctl cat`, in place of a `docker run`, followed by the `systemctl daemon-reload` and `enable --now` commands to bring it back (without sudo for a user unit). Secrets are masked before anything is stored: `Environment=` values with secret-looking names, secret flags such as `--api-key` on `Exec*=` lines, and the values of `SetCredential=`. `EnvironmentFile=` contents are never read. A unit snapshot changes when its masked text changes, or when vLLM's version changes after a restart (a `pip install -U vllm` leaves the unit file alone). It's removed when the unit file is gone.
- **API key fingerprint.** The vLLM API key is kept only as an 8-character keyed fingerprint (HMAC, keyed from vservx's key file). **Check a key** tells anyone whether a key they found matches, at most 10 times a minute per person. No secret value is ever stored.

## Accounts and workspaces

### Accounts

- **Signing up:** anyone can ask for an account from the sign-in page. The account waits until an app admin approves it; signing in before then says "Your account is waiting for approval". Rejecting a sign-up deletes it.
- **The sign-up switch:** an admin can close sign-up under Admin → Accounts. The sign-in page then has no "Create an account" link.
- **Admin or member:** admins approve sign-ups, make or remove admins, disable accounts and set new passwords, see every workspace and change its owner, and run database upgrades. Everyone else is a member. vservx always keeps at least one active admin.
- **Sessions:** signing in to the web app sets an HttpOnly session cookie that lasts 7 days (`VSERVX_ACCESS_TOKEN_MINUTES`). Changing your password signs out your other sessions, and Account → Sign out everywhere signs out all of them, this one included. API clients can use the bearer token from `POST /api/auth/login` instead.
- **Audit:** with a [history store](#history-store), vservx records who did what: sign-ins, including failed and refused ones; sign-ups, password changes and Sign out everywhere; admins' changes to accounts and sign-up; workspace, member, server, saved key and threshold changes; actions on instances; and database upgrades. Each entry keeps the time, the account's name and email, the address it came from, and which fields or settings changed, never their values: no passwords, keys or other secrets. A failed sign-in names the account only when the email belongs to one, and otherwise says "unknown account" without keeping what was typed. Admins read every entry under Admin → Audit, and vservx's own log under Admin → Logs. A workspace's owner reads its entries on the workspace's Activity page.
- **Password guessing:** after 20 failed sign-ins from one address within 15 minutes, or 100 for one email from any number of addresses, sign-in answers 429 until the oldest of them is 15 minutes old, without checking the password. Sign-up allows 5 requests per address per hour. The counts are kept in memory, so a restart clears them. Behind a reverse proxy on another machine, give `vservx serve --forwarded-allow-ips` the proxy's address ([Run in production](#run-in-production)); otherwise every client counts as the proxy.

### Workspaces

Servers and saved keys belong to a workspace, and only its members see them. Anyone with an approved account can create a workspace and becomes its owner. Each member has a role:

| | Viewer | Operator | Owner |
|---|:-:|:-:|:-:|
| See servers, saved keys (never the key itself), members and test results | ✓ | ✓ | ✓ |
| Test a saved server's connection | ✓ | ✓ | ✓ |
| Add, edit and delete servers and saved keys; accept a changed host key | | ✓ | ✓ |
| Start, stop, restart, force kill and redeploy instances, where the owner allows it | | ✓ | ✓ |
| Allow actions on a server | | | ✓ |
| Add and remove members, and change their roles | | | ✓ |
| Rename the workspace, hand it to another member, delete it | | | ✓ |
| Leave the workspace | ✓ | ✓ | after handing it over |

A workspace always has exactly one owner. An app admin only sees inside workspaces they're a member of; Admin → Workspaces lists every workspace and can give any of them a new owner.

## Architecture

```
┌──────────────┐        ┌───────────────────────────┐        SSH        ┌─────────────────────────────┐
│   Browser    │ <────> │    vservx (FastAPI)       │ <───────────────> │  GPU Server(s)              │
│   (Svelte)   │  JSON  │  - SSH pool (asyncssh)    │                   │  - vLLM (Docker, systemd)   │
└──────────────┘        │  - discovery              │                   │  - nvidia-smi               │
                        │  - metrics poller         │                   └─────────────────────────────┘
                        │  - snapshots              │
                        │  - SQLite                 │     no SSH        ┌─────────────────────────────┐
                        │                           │ <───────────────> │  This machine (no SSH)      │
                        └───────────────────────────┘                   │  - vLLM (Docker, systemd)   │
                                                                        └─────────────────────────────┘
```

The web app polls the API every 5 seconds while its tab is visible.

## Tech Stack

| Layer | Choice |
|---|---|
| Backend | Python, FastAPI |
| SSH | asyncssh |
| Storage | SQLite via SQLAlchemy (async), Alembic migrations; created automatically at `~/.config/vservx/vservx.db` |
| Secrets | Encrypted at rest (Fernet); account passwords hashed with Argon2 |
| Frontend | Svelte 5 + Vite, TypeScript, Tailwind CSS with shadcn-svelte |
| Charts | Hand-drawn SVG |
| Live updates | Polling |

## Development

Requires Python 3.11 or newer. The backend lives in `backend/`, and its dependencies are declared in `backend/pyproject.toml`.

### Setup

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .\.venv\Scripts\Activate.ps1
cd backend
pip install -e ".[dev]"
cp .env.example .env             # optional; Windows: copy .env.example .env
```

`-e` installs the project in editable mode, so code changes apply without reinstalling. `[dev]` adds the test dependencies.

### Run

For development, from `backend/`:

```bash
python -m api.main
```

The API starts on http://127.0.0.1:5325 with auto-reload, and interactive docs are at http://127.0.0.1:5325/docs. Production setup: [Run in production](#run-in-production).

On first start, vservx creates an admin account and prints its generated password to the console once. To choose the credentials yourself, set `VSERVX_ADMIN_EMAIL` and `VSERVX_ADMIN_PASSWORD` before the first start.

### Run the web app

The web app lives in `ui/` and needs Node.js 20.19 or newer. In development, start the backend on port 5325 as above, then from `ui/`:

```bash
npm install
npm run dev
```

Open http://localhost:5173. The Vite dev server passes `/api` requests on to the backend, so no CORS setup is needed.

For production, build it once from `ui/`:

```bash
npm run build
```

FastAPI then serves `ui/dist` at http://127.0.0.1:5325 next to the API, so vservx stays one process. Set `VSERVX_UI_DIR` to serve a build from somewhere else.

After changing the API, regenerate the web app's types from `ui/` (it runs the backend's Python from `.venv` to read the OpenAPI schema):

```bash
npm run gen:api
```

### Run in production

Build the web app (above), then start vservx without auto-reload:

```bash
vservx serve
```

It listens on `VSERVX_HOST` and `VSERVX_PORT` (127.0.0.1:5325 by default); `--host` and `--port` override them. Run a single vservx process. Each process watches every server, so several workers would watch them all several times over.

**Behind a reverse proxy.** vservx reads `X-Forwarded-For` and `X-Forwarded-Proto` only from the addresses in `--forwarded-allow-ips` (or the `FORWARDED_ALLOW_IPS` environment variable), `127.0.0.1,::1` by default. A proxy on the same machine needs nothing more. For one elsewhere, such as in another container, listen on an outside address and pass the proxy's:

```bash
vservx serve --host 0.0.0.0 --forwarded-allow-ips 10.0.0.5
```

Without it, every request looks like plain HTTP from the proxy: the session cookie isn't marked `Secure`, and sign-in limits count every client as one. `*` trusts any address; use it only when nothing but the proxy can reach vservx.

#### Run in Docker

From the repo root:

```bash
docker compose up -d
```

This builds the image and starts two services: vservx, and a read-only proxy for the Docker socket. vservx listens on `127.0.0.1:5325` of the host (`network_mode: host`), runs as a non-root user (uid 10001), and keeps its data in the `vservx-data` volume at `/data` (`VSERVX_DATA_DIR`). On first start it prints the generated admin password to the container's log: `docker compose logs vservx`. Then add the host as a [This machine](#this-machine) server. From a container, vservx can only read This machine: [actions](#actions) stay off there, whatever the switch says.

Each part of `compose.yaml` is optional. Without one, vservx still runs and says what's missing.

| Part of `compose.yaml` | What it unlocks |
|---|---|
| `docker-proxy` service, with `DOCKER_HOST: tcp://127.0.0.1:2375` | The host's Docker containers |
| `/run/dbus/system_bus_socket`, and `/run/systemd/system` (read-only) | `systemctl` inside the container, for the host's systemd services |
| `/etc/systemd/system` and `/usr/lib/systemd/system` (read-only) | Unit files, for service snapshots. On a distribution without a merged `/usr`, mount `/lib/systemd/system` instead. |
| `/var/log/journal`, `/run/log/journal` and `/etc/machine-id` (read-only), and `group_add` with the host's `systemd-journal` group number | systemd services' output, for the [Logs](#logs) tab. Find the number with `getent group systemd-journal` on the host. Delete a journal directory the host doesn't have. |
| `pid: host` and `cgroup: host` | GPU processes and the container or service that owns each GPU, matched to the host's |
| `deploy.resources.reservations.devices` (`nvidia`) | `nvidia-smi`, for the GPU panel. Delete this block on a host without the NVIDIA container toolkit, or `docker compose up` fails. |
| `network_mode: host` | `127.0.0.1:<port>` and container addresses are the host's |
| `vservx-data` volume at `/data` | The database and keys. The one thing to back up. |
| `postgres` service (`history` profile) and `vservx-history` volume | The [history store](#history-store): history kept across restarts |

To keep history across restarts, put a password and the matching URL in a `.env` file next to `compose.yaml`, then start with the `history` profile:

```bash
# .env
VSERVX_HISTORY_PASSWORD=<a long random password>
VSERVX_HISTORY_URL=postgresql://vservx:<the same password>@127.0.0.1:5432/vservx
```

```bash
docker compose --profile history up -d
```

PostgreSQL listens on the host's loopback only (`127.0.0.1:5432`), and keeps its data in the `vservx-history` volume. Back that volume up with `pg_dump` as well.

To reach vservx from another machine, or from a reverse proxy elsewhere, set `VSERVX_HOST: 0.0.0.0` and pass the proxy's address as in [Behind a reverse proxy](#run-in-production), for example `command: ["vservx", "serve", "--forwarded-allow-ips", "10.0.0.5"]`.

**Security.** The Docker socket is root on the host, and `:ro` on it doesn't help: anything that can connect can use the whole API. So only the proxy holds the socket, and it allows reads only. systemd's polkit lets a non-root caller read units but not start, stop or create them, and vservx runs as non-root for that reason. With both in place, a takeover of vservx can see the host's containers, services and processes, but can't control them.

Don't swap the proxy for a direct `docker.sock` mount, and don't run the container as root. Either one turns a takeover of vservx into root on the host. If that risk is too high, add the host as an ordinary SSH server with a low-privilege user instead.

### Test

From `backend/`:

```bash
pytest
ruff check
```

Tests use a temporary data directory and never touch your real database.

The history store's PostgreSQL tests are skipped unless `VSERVX_TEST_HISTORY_URL` names a PostgreSQL server the tests may create databases on.

From `ui/`, `npm test` runs the unit tests and `npm run check` type-checks the app.

To check the builds, run `npm run build` from `ui/` and `docker build .` from the repo root. The workflow in `.github/workflows/ci.yml` runs all of these on GitHub, but only when started by hand from the Actions tab.

### Configuration

Settings come from `VSERVX_*` environment variables or a `.env` file in the directory the app is started from. `backend/.env.example` lists every option with its default. Those for watching servers:

| Setting | Default | |
|---|---|---|
| `VSERVX_WATCH_ENABLED` | `true` | Watch servers at all |
| `VSERVX_USAGE_INTERVAL_SECONDS` | `5` | How often health, usage and GPUs are read |
| `VSERVX_DISCOVERY_INTERVAL_SECONDS` | `60` | How often vLLM containers are looked for |
| `VSERVX_HISTORY_MINUTES` | `30` | Usage history kept in memory for the charts |
| `VSERVX_HISTORY_POINTS` | `720` | Points a chart read returns when it doesn't ask for a number |
| `VSERVX_HISTORY_MAX_POINTS` | `2000` | Most points a chart read may ask for |
| `VSERVX_WATCH_CONCURRENCY` | `8` | Most servers doing SSH work at the same moment |

Those for [actions](#actions):

| Setting | Default | |
|---|---|---|
| `VSERVX_ACTIONS_ENABLED` | `true` | `false` keeps vservx read-only on every server |
| `VSERVX_ACTION_TIMEOUT_SECONDS` | `120` | The longest a start, stop, restart or force kill may take |
| `VSERVX_REDEPLOY_TIMEOUT_SECONDS` | `1800` | The same for a redeploy |
| `VSERVX_ACTION_OUTPUT_LINES` | `20` | Lines kept from a failed action's output |

Local data lives in `~/.config/vservx/` (override with `VSERVX_DATA_DIR`). This directory is the one thing to back up, and the one volume to mount when running in Docker:

| File | Purpose |
|---|---|
| `vservx.db` | SQLite database |
| `secret.key` | Encrypts stored passwords and saved keys. Back it up: without it, they can't be read. |
| `jwt.key` | Signs login tokens. Deleting it signs everyone out. |
| `backups/` | A copy of `vservx.db` made before each database upgrade. Never deleted automatically. |

#### History store

Without a history store, history lives in memory for `VSERVX_HISTORY_MINUTES` and is lost on restart. With one, vservx keeps usage and GPU history, state changes, model logs, an audit of who changed what, and its own log in a PostgreSQL 14 or newer database. It needs no extensions, and vservx creates its tables in an empty database. App data (accounts, workspaces, servers) stays in SQLite.

If the database can't be reached, vservx keeps running: records wait in memory (up to `VSERVX_HISTORY_QUEUE_MB`, oldest dropped first) and charts show the in-memory window.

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

Grafana, or any other PostgreSQL client, can read the store too: give it its own read-only PostgreSQL user.

### Database upgrades

A new version of vservx can change the database's tables. vservx never changes an existing database on its own: when it starts on a database that is older than the code, it waits until someone runs the upgrade. While it waits, `/api/health` reports `"database": "upgrade_required"`, only app admins can sign in, and every other API call returns 503 with `"code": "database_upgrade_required"`.

An admin runs the upgrade in either of two ways:

- **In the UI:** the upgrade notice's button, which calls `POST /api/database/upgrade`. `GET /api/database` lists what the upgrade will change.
- **From the command line:** `vservx db upgrade`, or `docker exec <container> vservx db upgrade` in Docker. `vservx db status` shows whether an upgrade is waiting.

Both back up the database to `backups/` first, then apply every change in one transaction, so a failed upgrade leaves the database as it was. vservx carries on without a restart, and `GET /api/database` reports when the last upgrade happened and who ran it.

To go back to a backup: stop vservx, replace `vservx.db` with the backup file, delete `vservx.db-wal` and `vservx.db-shm` if they exist, then start the vservx version that matches the backup. A newer vservx's database can't be opened by an older version; vservx reports `"database": "newer_than_app"` instead.

A database created before vservx had migrations can't be upgraded. vservx refuses to start on one: move it aside or delete it, and vservx creates a new one.

The history store has its own upgrades, run the same two ways: the upgrade button and `vservx db upgrade` upgrade SQLite first, then the store, and `vservx db status` and `GET /api/database` show both. Unlike SQLite, a store that needs an upgrade doesn't stop the API: history isn't kept until it's upgraded, and charts show the in-memory window. vservx doesn't back up the store, so back it up with `pg_dump` before upgrading, for example `pg_dump -Fc -f vservx-history.dump "$VSERVX_HISTORY_URL"`. A store written by a newer vservx is left alone, and reports `newer_than_app`.

### Schema changes

The tables are defined by the models in `backend/api/models/`. After changing a model, generate a migration from `backend/`:

```bash
alembic revision --autogenerate -m "Add GPU details to instances"
```

Review the generated file in `api/db/migrations/versions/` and commit it with the model change. The message is shown to users in the upgrade notice, so write it in plain words. Then upgrade your own database with `vservx db upgrade`. `tests/test_database.py` fails if a model change has no migration.