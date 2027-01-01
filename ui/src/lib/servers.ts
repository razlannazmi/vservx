/** What a server's latest connection test means at a glance, and how vservx reaches it. */

import type { components } from "$lib/api/schema";
import type { InstanceSource, ServerKind, ServerRead } from "$lib/api/client";
import { relativeTime } from "$lib/format";

export type Tone = "ok" | "bad" | "warn" | "none";
export type ConnectionFailure = components["schemas"]["ConnectionFailure"];

const FAILURE_WORDS: Record<ConnectionFailure, string> = {
  unreachable: "unreachable",
  timeout: "timed out",
  auth_failed: "sign-in failed",
  host_key_changed: "host key changed",
  credentials_unreadable: "credentials unreadable",
  error: "error",
};

// Whole class names, so Tailwind finds them.
export const TONE_DOT: Record<Tone, string> = {
  ok: "bg-status-ok",
  bad: "bg-status-bad",
  warn: "bg-status-warn",
  none: "bg-status-none",
};

// The tint behind something that just changed state, in its new status colour (InstanceTable rows, ServerCard).
export const TONE_FLASH: Record<Tone, string> = {
  ok: "before:bg-status-ok/15",
  bad: "before:bg-status-bad/15",
  warn: "before:bg-status-warn/15",
  none: "before:bg-muted",
};

/** Where a server is: "This machine", or "user@host:port". */
export function serverAddress(server: Pick<ServerRead, "kind" | "username" | "host" | "port">): string {
  return server.kind === "this_machine" ? "This machine" : `${server.username}@${server.host}:${server.port}`;
}

/** Where an instance comes from: a container's image, or the systemd unit. */
export function instanceOrigin(instance: { source: InstanceSource; name: string; image: string | null }): string {
  if (instance.source === "systemd") return `systemd · ${instance.name}`;
  if (instance.source === "systemd-user") return `systemd --user · ${instance.name}`;
  return instance.image ?? "";
}

export function failureWords(failure: ConnectionFailure | null | undefined): string {
  return failure ? FAILURE_WORDS[failure] : "failed";
}

/** A changed host key needs someone to look (amber); any other failure is red. */
export function failureTone(failure: ConnectionFailure | null | undefined): Tone {
  return failure === "host_key_changed" ? "warn" : "bad";
}

/** The card's dot and line. */
export function serverStatus(server: ServerRead, now: Date = new Date()): { tone: Tone; label: string } {
  const test = server.last_test;
  if (!test) return { tone: "none", label: "never tested" };
  if (test.ok) return { tone: "ok", label: `OK · tested ${relativeTime(test.at, now)}` };
  if (test.failure === "host_key_changed") return { tone: "warn", label: "host key changed" };
  return { tone: "bad", label: `${failureWords(test.failure)} · ${relativeTime(test.at, now)}` };
}

/** Names from vservx to the server: "vservx", the outermost jump host first, the server last. */
export function routeOf(server: ServerRead, all: ServerRead[]): string[] {
  const byId = new Map(all.map((each) => [each.id, each]));
  const hops = [server.name];
  const seen = new Set([server.id]);
  let jump = server.jump_server_id;
  // The backend refuses loops; the seen set only keeps a bad list from hanging the page.
  while (jump !== null && !seen.has(jump)) {
    const next = byId.get(jump);
    if (!next) break;
    hops.unshift(next.name);
    seen.add(next.id);
    jump = next.jump_server_id;
  }
  return ["vservx", ...hops];
}

type Address = { kind: ServerKind; host: string; port: number; jump: number | null };

/** Whether an edit keeps the server's stored passwords. The API wants them typed again when another machine may answer. */
export function passwordsStay(server: ServerRead, next: Address): boolean {
  if (next.kind !== server.kind) return false;
  if (server.kind === "this_machine") return true;
  if (next.host !== server.host || next.port !== server.port) return false;
  return server.host_key_fingerprint !== null || next.jump === server.jump_server_id;
}

/** The sudo password is typed again for another user as well: that user decides what `sudo` runs. */
export function sudoPasswordStays(server: ServerRead, next: Address & { username: string }): boolean {
  return passwordsStay(server, next) && (server.kind === "this_machine" || next.username === server.username);
}

/**
 * What else is forgotten when `server` may be another machine: the passwords of the servers reached through it.
 * One with a recorded host key keeps its own, and so do the servers behind that one.
 */
export function forgottenNote(server: ServerRead, all: ServerRead[]): string | null {
  const reached = new Set([server.id]);
  let found = true;
  while (found) {
    found = false;
    for (const each of all) {
      if (reached.has(each.id) || each.jump_server_id === null || each.host_key_fingerprint !== null) continue;
      if (!reached.has(each.jump_server_id)) continue;
      reached.add(each.id);
      found = true;
    }
  }
  const names = all
    .filter((each) => each.id !== server.id && reached.has(each.id) && (each.has_password || each.has_sudo_password))
    .map((each) => each.name);
  if (names.length === 0) return null;
  const [its, passwords, them] = names.length === 1 ? ["its", "password is", "it"] : ["their", "passwords are", "them"];
  const list = new Intl.ListFormat("en-GB").format(names);
  return `${list} never passed a connection test, so ${its} saved ${passwords} deleted too. Enter ${them} again there.`;
}
