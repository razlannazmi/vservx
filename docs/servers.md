# Connecting servers

vservx reaches a GPU server over SSH, or watches [the machine it runs on](#this-machine). It installs nothing on the server. It also uses nothing from the machine vservx runs on: not its `~/.ssh`, its SSH agent or its SSH config.

## What a server needs

- **Docker or systemd,** whichever runs vLLM. A server without one of them is fine.
- **`nvidia-smi`** for the GPU panel. Optional.
- **SSH TCP forwarding** (`AllowTcpForwarding`, on by default) **or `curl`,** to reach vLLM's port from the server's own side. vLLM's port never needs to be exposed.

## Signing in

A server has a host, a port, a username, and a password or a saved key.

**Saved keys.** Upload or paste a private key once, give it a name, and pick it for any number of servers. Replacing it updates every server that uses it.

**Jump hosts.** Any saved server can be the jump host for another, and chains can be any length (laptop → bastion-1 → bastion-2 → gpu-7). Each hop uses its own credentials.

**Import from `~/.ssh/config`.** Upload your SSH config to get pre-filled servers to review. Nothing is saved until you confirm. This is in the API only; the web app doesn't offer it yet.

## Connection test

You can test a saved server, or its settings before saving them. The result shows each hop in order. If one fails, it says which one and why.

A server is watched only once a test has recorded its host key, and its jump hosts' keys. vservx never starts trusting a key in the background.

Two kinds of server aren't watched:

- **Jump host only.** Servers marked this way aren't searched for vLLM.
- **A rejected sign-in.** Watching stops until the server's settings change or a connection test passes, instead of retrying a wrong password.

## Host keys

vservx records each server's host key on the first successful login. If the key changes, it refuses to connect until an operator of the workspace accepts the new one.

Stored passwords are never sent to a machine they weren't saved for:

- A new address, or a new host key, needs the stored passwords typed again.
- A new sign-in user needs the sudo password again.
- A server behind a jump host that changed this way loses its saved passwords if it never passed a connection test.

With an SSH key there's no password to send at all.

## Docker through sudo

If your user can't run `docker` directly, vservx tries these in order:

1. `sudo -n docker`, which needs no password.
2. `sudo` with a password: the server's sign-in password, or the sudo password in its settings for servers that sign in with a key. It goes to sudo on standard input, never on a command line.

Only two programs run through sudo:

- **`docker`:** `ps`, `inspect` and `logs` for watching. [Actions](actions.md) also use `start`, `stop`, `restart` and `kill`, and a redeploy uses `docker compose`, and `docker rm` for its trial container.
- **`systemctl`,** only for [actions on system services](actions.md#sudo-for-system-services).

The safer setup is a sudoers rule that lets your user run only docker, without a password. vservx picks it up by itself:

```
<user> ALL=(root) NOPASSWD: /usr/bin/docker
```

Being able to run docker is still root on that server, through this rule or the `docker` group: a container can mount the whole disk. Treat the account vservx signs in with that way.

## This machine

vservx can watch the machine it runs on, with no SSH. Pick **This machine** when you add a server. vservx then runs its commands as its own user, and reaches vLLM's port directly. It finds containers and systemd services the same way as on an SSH server. When vservx itself runs in a container, it reads system services only, not user services.

**Linux only.** Elsewhere the choice shows as unavailable, with the reason.

**No connection test needed.** There's no host key to record, so it's watched at once. A test still works, and reports the hostname and whether Docker and systemd can be reached.

**Docker.** The order is the same as for SSH servers: `docker`, then `sudo -n docker`, then `sudo` with the sudo password from the server's settings.

**vservx in a container.** The [Docker setup](installation.md#docker) gives the container what it needs to watch its host. The server's watch and connection test name any missing part: the Docker proxy or `DOCKER_HOST`, the D-Bus socket or systemd directory, the host PID namespace, or GPUs.

### Who can add it

- **App admins only.** Only they see the choice, and only they can switch a server to or from this machine or change its sudo password. The API enforces this on every endpoint that takes server settings, including a connection test of unsaved settings.
- **Workspaces owned by an app admin only,** because the workspace's members are the whole access control. Handing such a workspace to a non-admin is refused while it holds this machine.
- **One per workspace.** It can't be a jump host or sit behind one.

Other members of the workspace can still see the server, and operators can rename and delete it. Anyone who can see the server can see the host's containers and services, including env values in snapshots whose names don't look secret.

If the owner is demoted or their account is disabled, this machine stops being watched and the server shows `Needs an admin owner`. Its instances, GPUs and snapshots are hidden from everyone but app admins until an admin owns the workspace again.
