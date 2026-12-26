<script lang="ts">
  import { tick, untrack } from "svelte";
  import { api, errorMessage, type LogLineRead, type WatchedInstanceRead } from "$lib/api/client";
  import type { Dashboard } from "$lib/charts/dashboard.svelte";
  import { Button } from "$lib/components/ui/button/index.js";
  import { Input } from "$lib/components/ui/input/index.js";
  import * as Select from "$lib/components/ui/select/index.js";
  import { history, isoTime } from "$lib/history.svelte";
  import { atLeast, FOLLOW_MS, LOG_LEVELS, type LogLevel } from "$lib/logs";
  import { every } from "$lib/poll";
  import { instanceKey } from "$lib/watch";

  // An instance's output, oldest at the top.
  // - With a history store: the dashboard's window, filtered by level and text on the server.
  // - While that window is live, the newest page is read again every few seconds.
  // - "Load older" reads the page before. Following stops while older lines are shown, so no lines go
  //   missing between pages; "Back to newest" starts it again.
  // - Without a store: the newest lines, read when it opens and on Refresh, and filtered here.
  let {
    workspaceId,
    serverId,
    instance,
    dashboard,
  }: {
    workspaceId: number;
    serverId: number;
    instance: WatchedInstanceRead;
    dashboard: Dashboard;
  } = $props();

  const ALL = "all";
  const SEARCH_WAIT_MS = 300;
  // How close to the bottom still counts as reading the newest lines, in pixels.
  const PINNED_PX = 24;

  let lines = $state.raw<LogLineRead[]>([]);
  let nextBefore = $state<string | null>(null);
  let older = $state(false);
  let stored = $state(true);
  let loading = $state(false);
  let failure = $state<string | null>(null);
  let level = $state<LogLevel | null>(null);
  let typed = $state("");
  let text = $state("");
  let box = $state<HTMLDivElement | null>(null);
  // Only the newest request is applied: an older answer arriving late is dropped.
  let asked = 0;

  const key = $derived(instanceKey(instance));
  const persistent = $derived(history.persistent);
  const follows = $derived(persistent && dashboard.span === null && !older);
  const shown = $derived(
    persistent
      ? lines
      : lines.filter((line) => atLeast(line.level, level) && (!text || line.text.toLowerCase().includes(text.toLowerCase()))),
  );

  // The search is sent once typing pauses.
  $effect(() => {
    const value = typed.trim();
    const timer = setTimeout(() => (text = value), SEARCH_WAIT_MS);
    return () => clearTimeout(timer);
  });

  // Asking for something else starts again from the newest page.
  $effect(() => {
    void key;
    void dashboard.span;
    void dashboard.range;
    if (persistent) {
      void level;
      void text;
    }
    untrack(() => {
      older = false;
      lines = [];
      nextBefore = null;
    });
  });

  // While live, the newest page every few seconds; otherwise once.
  $effect(() => {
    void key;
    void dashboard.span;
    void dashboard.range;
    if (persistent) {
      void level;
      void text;
    }
    const following = follows;
    return untrack(() => {
      if (following) return every(FOLLOW_MS, () => load(null));
      if (!older) void load(null);
    });
  });

  function wanted(): { from: number; to: number } {
    const to = Date.now();
    return dashboard.span ?? { from: to - dashboard.range * 60_000, to };
  }

  async function load(before: string | null) {
    const mine = ++asked;
    const selected = key;
    const span = wanted();
    loading = true;
    const { data, error } = await api.GET("/api/workspaces/{workspace_id}/servers/{server_id}/instances/{name}/logs", {
      params: {
        path: { workspace_id: workspaceId, server_id: serverId, name: instance.name },
        query: {
          source: instance.source,
          from: isoTime(span.from),
          to: isoTime(span.to),
          ...(persistent && level ? { level } : {}),
          ...(persistent && text ? { q: text } : {}),
          ...(before ? { before } : {}),
        },
      },
    });
    if (mine !== asked || selected !== key) return;
    loading = false;
    if (error || !data) {
      failure = errorMessage(error, "Couldn't read the logs");
      return;
    }
    failure = null;
    stored = data.stored;
    nextBefore = data.next_before;
    const page = [...data.lines].reverse();
    if (before) {
      // An older page goes above, where the reader is: keep their place.
      const height = box?.scrollHeight ?? 0;
      lines = [...page, ...lines];
      await tick();
      if (box) box.scrollTop += box.scrollHeight - height;
      return;
    }
    const pinned = !box || box.scrollHeight - box.scrollTop - box.clientHeight < PINNED_PX;
    lines = page;
    await tick();
    if (box && pinned) box.scrollTop = box.scrollHeight;
  }

  function loadOlder() {
    if (!nextBefore) return;
    older = true;
    void load(nextBefore);
  }

  const TIME = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  const DAY = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });

  // Days are shown only when the lines span more than one.
  const manyDays = $derived(new Set(shown.map((line) => new Date(line.at).toDateString())).size > 1);

  function stamp(at: string): string {
    const date = new Date(at);
    return manyDays ? `${DAY.format(date)} ${TIME.format(date)}` : TIME.format(date);
  }

  function levelClass(value: string | null): string {
    if (value === "ERROR" || value === "CRITICAL") return "text-status-bad";
    if (value === "WARNING") return "text-status-warn";
    return "text-muted-foreground";
  }
</script>

<div class="space-y-2">
  {#if instance.log_message}
    <p class="flex items-center gap-2 rounded-md border border-warn-border bg-warn-bg px-3 py-1.5 text-xs">
      <span class="size-2 shrink-0 rounded-full bg-status-warn" aria-hidden="true"></span>
      {instance.log_message}
    </p>
  {/if}
  {#if !stored}
    <p class="text-xs text-muted-foreground">Connect a history database to keep logs. These are the newest lines, read now.</p>
  {/if}

  <div class="flex flex-wrap items-center gap-2">
    <Select.Root type="single" bind:value={() => level ?? ALL, (value) => (level = value === ALL ? null : (value as LogLevel))}>
      <Select.Trigger class="w-36" aria-label="Lowest level shown">{level ? `${level} and up` : "All levels"}</Select.Trigger>
      <Select.Content>
        <Select.Item value={ALL} label="All levels" />
        {#each LOG_LEVELS as each (each)}
          <Select.Item value={each} label={`${each} and up`} />
        {/each}
      </Select.Content>
    </Select.Root>
    <Input class="w-56 max-w-full" type="search" placeholder="Search" aria-label="Search the logs" bind:value={typed} />
    {#if !persistent}
      <Button size="sm" variant="outline" disabled={loading} onclick={() => load(null)}>Refresh</Button>
    {:else if older}
      <Button size="sm" variant="outline" onclick={() => (older = false)}>Back to newest</Button>
    {/if}
    <span class="ml-auto text-xs text-muted-foreground" aria-live="polite">
      {#if follows}Following{:else if loading}Loading…{/if}
    </span>
  </div>

  {#if failure}
    <p role="alert" class="rounded-lg border px-3 py-2 text-sm">{failure}</p>
  {/if}

  <div bind:this={box} class="max-h-[32rem] overflow-y-auto rounded-lg border bg-muted/30 font-mono text-xs leading-5">
    {#if nextBefore}
      <div class="border-b px-3 py-1">
        <Button size="sm" variant="ghost" disabled={loading} onclick={loadOlder}>Load older</Button>
      </div>
    {/if}
    {#if shown.length === 0}
      <p class="px-3 py-6 text-center font-sans text-sm text-muted-foreground">
        {loading ? "Loading…" : "No lines in this window"}
      </p>
    {:else}
      <ol class="px-3 py-1.5">
        {#each shown as line, index (index)}
          <li class="flex gap-3 break-all whitespace-pre-wrap">
            <span class="shrink-0 text-muted-foreground tabular-nums">{stamp(line.at)}</span>
            <span class="w-16 shrink-0 {levelClass(line.level)}">{line.level ?? ""}</span>
            <span class="min-w-0">{line.text}</span>
          </li>
        {/each}
      </ol>
    {/if}
  </div>
</div>
