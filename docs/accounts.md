# Accounts and workspaces

## Accounts

**Signing up.** Anyone can ask for an account from the sign-in page. The account waits until an app admin approves it; signing in before then says "Your account is waiting for approval". Rejecting a sign-up deletes it. An admin can close sign-up under Admin → Accounts, and the sign-in page then has no "Create an account" link.

**App admins** can:

- approve sign-ups
- make or remove admins
- disable accounts and set new passwords
- see the list of every workspace and change its owner
- run [database upgrades](upgrades.md)

Everyone else is a member. vservx always keeps at least one active admin.

**Sessions.** Signing in to the web app sets an HttpOnly session cookie that lasts 7 days (`VSERVX_ACCESS_TOKEN_MINUTES`). Changing your password signs out your other sessions, and Account → Sign out everywhere signs out all of them, this one included. API clients can use the bearer token from `POST /api/auth/login` instead.

**Password guessing.** Sign-in answers 429, without checking the password, after 20 failed sign-ins from one address within 15 minutes, or 100 for one email from any number of addresses. It lasts until the oldest of them is 15 minutes old. Sign-up allows 5 requests per address per hour. The counts are kept in memory, so a restart clears them. Behind a reverse proxy on another machine, [tell vservx the proxy's address](installation.md#behind-a-reverse-proxy); otherwise every client counts as the proxy.

## Workspaces

Servers and saved keys belong to a workspace, and only its members see them. Anyone with an approved account can create a workspace and becomes its owner. Each member has a role:

| | Viewer | Operator | Owner |
|---|:-:|:-:|:-:|
| See servers, saved keys (never the key itself), members and test results | ✓ | ✓ | ✓ |
| Test a saved server's connection | ✓ | ✓ | ✓ |
| [Test an instance](monitoring.md#testing-an-instance) | ✓ | ✓ | ✓ |
| Add, edit and delete servers and saved keys; accept a changed host key | | ✓ | ✓ |
| Start, stop, restart, force kill and redeploy instances, where the owner allows it | | ✓ | ✓ |
| Allow actions on a server | | | ✓ |
| Add and remove members, and change their roles | | | ✓ |
| Rename the workspace, hand it to another member, delete it | | | ✓ |
| Leave the workspace | ✓ | ✓ | after handing it over |

A workspace always has exactly one owner. An app admin only sees inside workspaces they're a member of; Admin → Workspaces lists every workspace and can give any of them a new owner.

[This machine](servers.md#who-can-add-it) has stricter rules than other servers.

## Audit

With a [history store](history-store.md), vservx records who did what:

- sign-ins, including failed and refused ones
- sign-ups, password changes and Sign out everywhere
- admins' changes to accounts and sign-up
- workspace, member, server, saved key and threshold changes
- actions on instances
- database upgrades

Each entry keeps the time, the account's name and email, the address it came from, and which fields or settings changed, never their values: no passwords, keys or other secrets. A failed sign-in names the account only when the email belongs to one, and otherwise says "unknown account" without keeping what was typed.

Admins read every entry under Admin → Audit, and vservx's own log under Admin → Logs. A workspace's owner reads its entries on the workspace's Activity page.
