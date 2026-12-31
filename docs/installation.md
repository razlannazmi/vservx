# Installation

Run vservx [in Docker](#docker), or [from source](#from-source). Either way, run a single vservx process. Each process watches every server, so several would watch them all several times over.

## First sign-in

On first start, vservx creates an admin account, `admin@example.com`, and prints its generated password to the console once. In Docker, that's the container's log: `docker compose logs vservx`.

To choose the credentials yourself, set `VSERVX_ADMIN_EMAIL` and `VSERVX_ADMIN_PASSWORD` before the first start.

## Docker

From the repo root:

```bash
docker compose up -d
```

This builds the image and starts two services: vservx, and a read-only proxy for the Docker socket. vservx listens on `127.0.0.1:5325` of the host, runs as a non-root user (uid 10001), and keeps its data in the `vservx-data` volume.

To watch vLLM on the same host, add it as a [This machine](servers.md#this-machine) server. From a container, vservx can only read This machine: [actions](actions.md) stay off there, whatever the switch says.

### Parts of `compose.yaml`

Each part is optional. Without one, vservx still runs and says what's missing.

| Part | What it unlocks |
|---|---|
| `docker-proxy` service, with `DOCKER_HOST: tcp://127.0.0.1:2375` | The host's Docker containers |
| `/run/dbus/system_bus_socket`, and `/run/systemd/system` (read-only) | `systemctl` inside the container, for the host's systemd services |
| `/etc/systemd/system` and `/usr/lib/systemd/system` (read-only) | Unit files, for service snapshots. On a distribution without a merged `/usr`, mount `/lib/systemd/system` instead. |
| `/var/log/journal`, `/run/log/journal` and `/etc/machine-id` (read-only), and `group_add` with the host's `systemd-journal` group number | systemd services' output, for the [Logs](monitoring.md#logs) tab. Find the number with `getent group systemd-journal` on the host. Delete a journal directory the host doesn't have. |
| `pid: host` and `cgroup: host` | GPU processes and the container or service that owns each GPU, matched to the host's |
| `deploy.resources.reservations.devices` (`nvidia`) | `nvidia-smi`, for the GPU panel. Delete this block on a host without the NVIDIA container toolkit, or `docker compose up` fails. |
| `network_mode: host` | `127.0.0.1:<port>` and container addresses are the host's |
| `vservx-data` volume at `/data` (`VSERVX_DATA_DIR`) | The database and keys. [Back it up.](configuration.md#data-directory) |
| `postgres` service (`history` profile) and `vservx-history` volume | The [history store](history-store.md#in-docker): history kept across restarts |

### What Docker access allows

The Docker socket is root on the host, and `:ro` on it doesn't help: anything that can connect can use the whole API. So only the proxy holds the socket, and it allows reads only.

systemd's polkit lets a non-root caller read units but not start, stop or create them, and vservx runs as non-root for that reason.

With both in place, a takeover of vservx can see the host's containers, services and processes, but can't control them.

Don't swap the proxy for a direct `docker.sock` mount, and don't run the container as root. Either one turns a takeover of vservx into root on the host. If that risk is too high, add the host as an ordinary SSH server with a low-privilege user instead.

## From source

You need Python 3.11 or newer, and Node.js 20.19 or newer to build the web app. From the repo root:

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .\.venv\Scripts\Activate.ps1
pip install -e backend
cd ui
npm install
npm run build
cd ..
vservx serve
```

vservx serves the web app and the API together at http://127.0.0.1:5325. `--host` and `--port` override `VSERVX_HOST` and `VSERVX_PORT`. To serve a web app build from somewhere else, set `VSERVX_UI_DIR`.

## Opening it from other machines

vservx listens on `127.0.0.1` only. To reach it from another machine, or from a reverse proxy elsewhere, listen on an outside address: `vservx serve --host 0.0.0.0`, or `VSERVX_HOST: 0.0.0.0` in `compose.yaml`.

vservx itself speaks plain HTTP. Put a reverse proxy with HTTPS in front of it on any network you don't trust.

### Behind a reverse proxy

vservx reads `X-Forwarded-For` and `X-Forwarded-Proto` only from the addresses in `--forwarded-allow-ips` (or the `FORWARDED_ALLOW_IPS` environment variable), `127.0.0.1,::1` by default. A proxy on the same machine needs nothing more. For one elsewhere, such as in another container, pass the proxy's address too:

```bash
vservx serve --host 0.0.0.0 --forwarded-allow-ips 10.0.0.5
```

In `compose.yaml`:

```yaml
command: ["vservx", "serve", "--forwarded-allow-ips", "10.0.0.5"]
```

Without it, every request looks like plain HTTP from the proxy: the session cookie isn't marked `Secure`, and sign-in limits count every client as one. `*` trusts any address; use it only when nothing but the proxy can reach vservx.
