<script lang="ts">
  import { untrack } from "svelte";
  import { api, errorMessage, type AppLogEntryRead } from "$lib/api/client";
  import StoreRequired from "$lib/components/StoreRequired.svelte";
  import { Button } from "$lib/components/ui/button/index.js";
  import { Input } from "$lib/components/ui/input/index.js";
  import * as Select from "$lib/components/ui/select/index.js";
  import { SINCE_OPTIONS, sinceFrom, type Since } from "$lib/history.svelte";
  import { levelTone, LOG_LEVELS, type LogLevel } from "$lib/logs";

  // vservx's own log, newest first: its warnings and errors, and its own notes. Filtered on the server by
  // lowest level, logger (with the loggers below it) and text; "Load older" adds the page after.
  const ALL = "all";
  const TYPING_WAIT_MS = 300;
  const STAMP = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });

  let entries = $state.raw<AppLogEntryRead[]>([]);
  let nextBefore = $state<string | null>(null);
  let loading = $state(false);
  let failure = $state<string | null>(null);
  let missing = $state(false);
  let level = $state<LogLevel | null>(null);
  let since = $state<Since>("all");
  let typedLogger = $state("");
  let logger = $state("");
  let typed = $state("");
  let text = $state("");
  // Only the newest request is applied: an older answer arriving late is dropped.
  let asked = 0;

  // Typed filters are sent once typing pauses.
  $effect(() => {
    const value = typed.trim();
    const timer = setTimeout(() => (text = value), TYPING_WAIT_MS);
    return () => clearTimeout(timer);
  });

  $effect(() => {
    const value = typedLogger.trim();
    const timer = setTimeout(() => (logger = value), TYPING_WAIT_MS);
    return () => clearTimeout(timer);
  });

  // Asking for something else starts again from the newest page.
  $effect(() => {
    void level;
    void since;
    void logger;
    void text;
    untrack(() => {
      entries = [];
      nextBefore = null;
      void load(null);
    });
  });

  async function load(before: string | null) {
    const mine = ++asked;
    const from = sinceFrom(since);
    loading = true;
    const { data, error, response } = await api.GET("/api/admin/logs", {
      params: {
        query: {
          ...(from ? { from } : {}),
          ...(level ? { level } : {}),
          ...(logger ? { logger } : {}),
          ...(text ? { q: text } : {}),
          ...(before ? { before } : {}),
        },
      },
    });
    if (mine !== asked) return;
    loading = false;
    missing = response.status === 409;
    if (missing) return;
    if (error || !data) {
      failure = errorMessage(error, "Unable to read vservx's log");
      return;
    }
    failure = null;
    nextBefore = data.next_before;
    entries = before ? [...entries, ...data.entries] : data.entries;
  }
</script>

<div class="flex-1 overflow-y-auto p-4 md:p-6">
  <div class="mx-auto max-w-6xl space-y-6">
    <header class="space-y-1.5">
      <h1 class="text-xl font-semibold tracking-tight">Logs</h1>
      <p class="text-sm text-muted-foreground">
        vservx's own log: all warnings and errors, and informational messages. Model output is on each instance's Logs tab.
      </p>
    </header>

    {#if missing}
      <StoreRequired what="vservx's log" />
    {:else}
      <div class="flex flex-wrap items-center gap-2">
        <Select.Root type="single" bind:value={() => level ?? ALL, (value) => (level = value === ALL ? null : (value as LogLevel))}>
          <Select.Trigger class="w-36" aria-label="Lowest level shown">{level ? `${level} and above` : "All levels"}</Select.Trigger>
          <Select.Content>
            <Select.Item value={ALL} label="All levels" />
            {#each LOG_LEVELS as each (each)}
              <Select.Item value={each} label={`${each} and above`} />
            {/each}
          </Select.Content>
        </Select.Root>
        <Select.Root type="single" bind:value={() => since, (value) => (since = value as Since)}>
          <Select.Trigger class="w-44" aria-label="Time range">
            {SINCE_OPTIONS.find((option) => option.value === since)?.label}
          </Select.Trigger>
          <Select.Content>
            {#each SINCE_OPTIONS as option (option.value)}
              <Select.Item value={option.value} label={option.label} />
            {/each}
          </Select.Content>
        </Select.Root>
        <Input class="w-48 max-w-full font-mono" placeholder="Logger, e.g. api.watch" aria-label="Logger"
               bind:value={typedLogger} />
        <Input class="w-56 max-w-full" type="search" placeholder="Search" aria-label="Search the log" bind:value={typed} />
        <span class="ml-auto text-xs text-muted-foreground" aria-live="polite">{loading ? "Loading…" : ""}</span>
      </div>

      {#if failure}
        <p role="alert" class="rounded-lg border px-3 py-2 text-sm">{failure}</p>
      {/if}

      {#if entries.length === 0}
        <p class="rounded-xl border px-5 py-8 text-center text-sm text-muted-foreground">
          {loading ? "Loading…" : "No entries match these filters"}
        </p>
      {:else}
        <ol class="divide-y rounded-xl border font-mono text-xs leading-5">
          {#each entries as entry, index (index)}
            <li class="space-y-1 px-4 py-2">
              <div class="flex flex-wrap gap-x-3">
                <span class="text-muted-foreground tabular-nums">{STAMP.format(new Date(entry.at))}</span>
                <span class={levelTone(entry.level)}>{entry.level}</span>
                <span class="text-muted-foreground">{entry.logger}</span>
              </div>
              <p class="break-all whitespace-pre-wrap">{entry.message}</p>
              {#if entry.exception}
                <details>
                  <summary class="cursor-pointer font-sans text-muted-foreground">Traceback</summary>
                  <pre class="mt-1 overflow-x-auto">{entry.exception}</pre>
                </details>
              {/if}
            </li>
          {/each}
        </ol>
        {#if nextBefore}
          <Button variant="outline" size="sm" disabled={loading} onclick={() => nextBefore && load(nextBefore)}>
            Load older
          </Button>
        {/if}
      {/if}
    {/if}
  </div>
</div>
