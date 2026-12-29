/** Whether vservx keeps history in a database, and how far back the charts can go. */

import { api, type HistoryStatusRead, type StateChangeRead } from "$lib/api/client";
import type { Dashboard } from "$lib/charts/dashboard.svelte";
import { INSTANCE_WORDS } from "$lib/watch";

/** How often a range longer than the in-memory window is fetched again while live. */
export const LONG_RANGE_POLL_MS = 60_000;

/** The notice above panels served from memory because the history database didn't answer. */
export const degradedNotice = (historyMinutes: number) =>
  `History database unreachable: showing the last ${historyMinutes} minutes`;

class History {
  /** Null until loaded, or when it couldn't be read: then the charts stay on the in-memory window. */
  status = $state<HistoryStatusRead | null>(null);

  /** Fetched once after sign-in. */
  async load(): Promise<void> {
    const { data } = await api.GET("/api/history/status");
    this.status = data ?? null;
  }

  /** The longest range charts offer: the 1-minute data's retention while a store is up, otherwise the in-memory window. */
  maxRangeMinutes(historyMinutes: number): number {
    const status = this.status;
    if (!status?.persistent || status.state !== "ok") return historyMinutes;
    return Math.max(historyMinutes, (status.retention_days.minute ?? 0) * 1440);
  }

  get persistent(): boolean {
    return this.status?.persistent === true;
  }
}

export const history = new History();

/**
 * Whether the panels show more than the in-memory window holds, so their readings come from the store.
 * - Live: the range picked is longer than the window.
 * - Paused or zoomed: the span starts before the window does.
 */
export function reachesBack(dashboard: Dashboard): boolean {
  const span = dashboard.span;
  if (span === null) return dashboard.range > dashboard.historyMinutes;
  return span.from < Date.now() - dashboard.historyMinutes * 60_000;
}

/** A state change's marker label: "Ready → Crashed: message". */
export function markerLabel(change: StateChangeRead): string {
  const word = (state: string | null, none: string) =>
    state === null ? none : (INSTANCE_WORDS[state as keyof typeof INSTANCE_WORDS] ?? state);
  const label = `${word(change.from_state, "New")} → ${word(change.to_state, "Removed")}`;
  return change.message ? `${label}: ${change.message}` : label;
}

/** Times for a query string: ISO 8601, in UTC. */
export const isoTime = (ms: number) => new Date(ms).toISOString();

const DAY_MS = 86_400_000;

/** How far back the audit and vservx log pages read. A null `ms` is everything the store keeps. */
export const SINCE_OPTIONS = [
  { value: "day", label: "Last 24 hours", ms: DAY_MS },
  { value: "week", label: "Last 7 days", ms: 7 * DAY_MS },
  { value: "month", label: "Last 30 days", ms: 30 * DAY_MS },
  { value: "all", label: "Everything kept", ms: null },
] as const;
export type Since = (typeof SINCE_OPTIONS)[number]["value"];

/** The `from` to ask for, or null for everything kept. */
export function sinceFrom(since: Since, now = Date.now()): string | null {
  const ms = SINCE_OPTIONS.find((option) => option.value === since)?.ms ?? null;
  return ms === null ? null : isoTime(now - ms);
}
