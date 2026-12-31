/** Words and rules for acting on an instance: start, stop, restart, force kill, redeploy. */

import type {
  ActionRead,
  ActionsOff,
  InstanceAction,
  InstanceSource,
  RedeployCheckRead,
  ServerKind,
  WatchedInstanceRead,
} from "$lib/api/client";
import { clockTime, secondsAgo } from "$lib/format";
import type { Tone } from "$lib/servers";
import { dayMonth, formatNumber } from "$lib/watch";

export const ACTION_LABELS: Record<InstanceAction, string> = {
  start: "Start",
  stop: "Stop",
  restart: "Restart",
  kill: "Force kill",
  redeploy: "Redeploy",
};

const RUNNING: Record<InstanceAction, string> = {
  start: "Starting…",
  stop: "Stopping…",
  restart: "Restarting…",
  kill: "Force killing…",
  redeploy: "Redeploying…",
};

// The others show in the instance's own state once they're done.
const DONE: Partial<Record<InstanceAction, string>> = { stop: "Stopped", kill: "Force killed" };

const DAY_MS = 24 * 60 * 60_000;

/** "at 14:02", or "on 7 Nov" once it's a day old. */
function when(iso: string, now: Date): string {
  return now.getTime() - Date.parse(iso) < DAY_MS ? `at ${clockTime(iso)}` : `on ${dayMonth(iso)}`;
}

/**
 * The line under an instance's state about its running or latest action; null when there's nothing left to say.
 * - `instance` is null when its container is gone: a failure stays, since nothing else explains it.
 * - Once the instance has been started since, what ended before that is old news.
 */
export function actionLine(
  action: ActionRead,
  instance: WatchedInstanceRead | null,
  now: Date = new Date(),
): { tone: Tone; text: string } | null {
  if (action.result === "running") {
    const text = `${RUNNING[action.action]} · started by ${action.by} ${secondsAgo(action.started_at, now)}`;
    return { tone: "none", text };
  }
  if (!action.ended_at) return null;
  if (instance?.started_at && Date.parse(instance.started_at) > Date.parse(action.ended_at)) return null;
  if (action.result === "failed") {
    return { tone: "bad", text: `${ACTION_LABELS[action.action]} failed ${when(action.ended_at, now)} (${action.by})` };
  }
  const done = DONE[action.action];
  if (action.result !== "ok" || !done || instance?.state !== "stopped") return null;
  return { tone: "none", text: `${done} by ${action.by} ${when(action.ended_at, now)}` };
}

/** "12 requests running and 3 waiting will be cut off.", from the latest reading; null when there are none. */
function cutOff(instance: WatchedInstanceRead): string | null {
  const running = instance.usage?.running ?? 0;
  const waiting = instance.usage?.waiting ?? 0;
  const requests = (count: number) => `${formatNumber(count)} ${count === 1 ? "request" : "requests"}`;
  if (running > 0 && waiting > 0) {
    return `${requests(running)} running and ${formatNumber(waiting)} waiting will be cut off.`;
  }
  if (running > 0) return `${requests(running)} running will be cut off.`;
  if (waiting > 0) return `${requests(waiting)} waiting will be cut off.`;
  return null;
}

const CONSEQUENCE: Partial<Record<InstanceAction, string>> = {
  stop: "It stays stopped until something starts it.",
  kill: "Ends vLLM at once, without letting requests finish. Use it when Stop doesn't work.",
};

/** What to ask before an action that ends the instance. */
export function confirmation(
  action: InstanceAction,
  instance: WatchedInstanceRead,
  serverName: string,
): { title: string; message: string; confirmLabel: string } {
  const where = instance.model ? `${instance.model} on ${serverName}.` : `On ${serverName}.`;
  return {
    title: `${ACTION_LABELS[action]} ${instance.name}?`,
    message: [where, cutOff(instance), CONSEQUENCE[action]].filter(Boolean).join(" "),
    confirmLabel: ACTION_LABELS[action],
  };
}

/**
 * What a redeploy does besides replacing the instance, from what was just read on the server.
 * `keepsLogs`: there's a history store, which has the logs that Docker deletes with a container.
 */
export function redeployNotes(source: InstanceSource, check: RedeployCheckRead, keepsLogs: boolean): string[] {
  if (source === "docker") {
    const others = `Also replaced or removed, as part of the same service: ${check.others.join(", ")}.`;
    return [...(check.others.length > 0 ? [others] : []), ...(keepsLogs ? [] : ["Its current logs will be deleted."])];
  }
  const file = {
    true: "Its unit file changed since systemd loaded it.",
    false: "Its unit file hasn't changed since systemd loaded it.",
    null: "systemd doesn't say whether its unit file changed.",
  }[`${check.unit_changed}`];
  const files = source === "systemd-user" ? "every user unit file of the server's sign-in user" : "every unit file on the server";
  return [
    file,
    `systemd reads ${files} again. Other services keep running, but an edit to one takes effect at its next restart.`,
  ];
}

/** What compose says isn't set; null when everything is. */
export function unsetWarning(check: RedeployCheckRead): string | null {
  if (check.unset.length === 0) return null;
  return (
    `Not set, so the new container gets them blank: ${check.unset.join(", ")}. ` +
    "This happens when they were set in someone's shell for the first deploy instead of an env file."
  );
}

/** Who may turn a server's Allow actions switch on: the workspace's owner, or an app admin for this machine. */
export function canAllowActions(kind: ServerKind, owner: boolean, admin: boolean): boolean {
  return kind === "this_machine" ? admin : owner;
}

/** Why the server's instances offer no actions, for operators; null when they do, or the page says so already. */
export function offNotice(off: ActionsOff | null, server: { kind: ServerKind }, canAllow: boolean): string | null {
  switch (off) {
    case "disabled":
      return "Actions are turned off in vservx's settings (VSERVX_ACTIONS_ENABLED).";
    case "read_only":
      return "vservx runs in a container with read-only access to this machine.";
    case "not_allowed": {
      if (canAllow) return "Actions are off for this server.";
      const who = server.kind === "this_machine" ? "An app admin" : "The workspace's owner";
      return `Actions are off for this server. ${who} can turn them on.`;
    }
    default:
      return null;
  }
}
