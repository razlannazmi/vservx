<script lang="ts">
  import { untrack } from "svelte";
  import { fly } from "svelte/transition";
  import { toast } from "svelte-sonner";
  import {
    api,
    errorMessage,
    type ActionRead,
    type InstanceTestRead,
    type ThresholdMetric,
    type ThresholdRead,
    type UsagePointRead,
    type WatchedInstanceRead,
  } from "$lib/api/client";
  import { missedReadings, shortNumber, thresholdState, type Marker, type SeriesColor, type SeriesSpec } from "$lib/chart";
  import type { Dashboard } from "$lib/charts/dashboard.svelte";
  import ActionNotice from "$lib/components/ActionNotice.svelte";
  import PanelGrid from "$lib/components/charts/PanelGrid.svelte";
  import InstanceActions from "$lib/components/InstanceActions.svelte";
  import InstanceLogs from "$lib/components/InstanceLogs.svelte";
  import InstanceTestResult from "$lib/components/InstanceTestResult.svelte";
  import StatPanel from "$lib/components/charts/StatPanel.svelte";
  import ThresholdDialog from "$lib/components/charts/ThresholdDialog.svelte";
  import TimeSeriesPanel from "$lib/components/charts/TimeSeriesPanel.svelte";
  import { Button } from "$lib/components/ui/button/index.js";
  import { degradedNotice, history, isoTime, LONG_RANGE_POLL_MS, markerLabel, reachesBack } from "$lib/history.svelte";
  import { testRun } from "$lib/instance-test";
  import { MARKER_WINDOW_MS } from "$lib/logs";
  import { every } from "$lib/poll";
  import { loadThresholds } from "$lib/thresholds";
  import { duration, easeOut } from "$lib/motion";
  import { instanceOrigin, TONE_DOT } from "$lib/servers";
  import {
    formatNumber,
    formatSeconds,
    INSTANCE_TONE,
    INSTANCE_WORDS,
    instanceKey,
    instanceReason,
    instanceSince,
  } from "$lib/watch";

  // The selected instance: what it runs, how long it's been in its state, and its usage as a stat row
  // and four panels over the dashboard's range, with its thresholds.
  // - Operators and the owner can set thresholds from a panel's menu; everyone sees them.
  // - Within the in-memory window, the panels draw `points`, kept current by each poll.
  // - A range reaching back further is fetched from the history store into `longPoints`: again when the
  //   range or span changes, and every minute while live. Served from memory instead, it says so.
  // - With a history store, the instance's state changes are markers on the panels. Clicking one opens
  //   Logs, with the window around it.
  // - `view` picks Charts or Logs; Logs is there whatever the instance's state, a crash's lines most of all.
  // - `action` is its running or latest action. Operators get the buttons, or `offNotice` where there are none;
  //   `onallow`, given to whoever may turn actions on, opens the server's settings.
  // - Everyone can test a ready instance. The result shows until the next test, and only while the instance
  //   stays ready and in the run that was tested.
  let {
    workspaceId,
    serverId,
    serverName,
    instance,
    operator,
    dashboard,
    action,
    offNotice,
    onallow,
    onacted,
    view = $bindable("charts"),
  }: {
    workspaceId: number;
    serverId: number;
    serverName: string;
    instance: WatchedInstanceRead;
    operator: boolean;
    dashboard: Dashboard;
    action: ActionRead | null;
    offNotice: string | null;
    onallow?: () => void;
    onacted: () => Promise<void>;
    view?: "charts" | "logs";
  } = $props();

  const VIEWS = [
    { value: "charts", label: "Charts" },
    { value: "logs", label: "Logs" },
  ] as const;

  let points = $state.raw<UsagePointRead[]>([]);
  let longPoints = $state.raw<UsagePointRead[]>([]);
  // When the long range was fetched up to, in ms since epoch, and whether memory answered instead.
  let longEnd = $state(0);
  let degraded = $state(false);
  let markers = $state.raw<Marker[]>([]);
  // Only the newest request of each kind is applied: an older answer arriving late is dropped.
  let longAsked = 0;
  let eventsAsked = 0;
  // Empty until they load, or when they can't be read: then nothing is drawn and no tile changes colour.
  let thresholds = $state.raw<ThresholdRead[]>([]);
  let editing = $state<ThresholdMetric | null>(null);
  let dialogOpen = $state(false);
  // How many readings the history window holds, and how often the backend takes one, from the history response.
  let cap = 360;
  let intervalSeconds = 5;

  const whole = (value: number) => formatNumber(value);
  const percent = (value: number) => `${formatNumber(value)}%`;
  // Splits between whole requests get no label: half a request means nothing.
  const requestTick = (value: number) => (Number.isInteger(value) ? `${formatNumber(value)} req` : "");

  const REQUESTS: SeriesSpec[] = [
    { key: "running", label: "running", color: 1, value: (point) => point.running },
    { key: "waiting", label: "waiting", color: 3, value: (point) => point.waiting, metric: "waiting" },
  ];
  const KV_CACHE: SeriesSpec[] = [
    { key: "kv", label: "used", color: 4, value: (point) => point.kv_cache_percent, metric: "kv_cache_percent" },
  ];
  const TOKENS: SeriesSpec[] = [
    { key: "out", label: "out", color: 2, value: (point) => point.tokens_out_per_s },
    { key: "in", label: "in", color: 1, value: (point) => point.tokens_in_per_s },
  ];
  const TTFT: SeriesSpec[] = [
    { key: "ttft", label: "mean", color: 3, value: (point) => point.ttft_seconds, metric: "ttft_seconds" },
  ];

  const limits = (metric: ThresholdMetric) => thresholds.find((each) => each.metric === metric) ?? null;
  // Only those who may change thresholds get the menu item, and only once there are values to start from.
  const editor = (metric: ThresholdMetric) =>
    operator && limits(metric)
      ? () => {
          editing = metric;
          dialogOpen = true;
        }
      : undefined;
  const editingRead = $derived(editing ? limits(editing) : null);

  // Each poll brings a new `instance` object; only a different source or name means a different selection.
  const key = $derived(instanceKey(instance));
  const long = $derived(reachesBack(dashboard));
  const shown = $derived(long ? longPoints : points);

  // The tiles' trends cover the range up to the newest reading, whatever span the panels are fixed on.
  const recent = $derived.by(() => {
    const last = points.at(-1);
    if (!last) return [];
    const from = Date.parse(last.at) - dashboard.range * 60_000;
    return points.filter((point) => Date.parse(point.at) >= from);
  });
  const tiles = $derived.by(() => {
    const usage = instance.usage;
    const tile = (
      label: string,
      pick: (point: UsagePointRead) => number | null,
      unit: string,
      format: (value: number) => string,
      color: SeriesColor,
      metric?: ThresholdMetric,
    ) => {
      const value = usage ? pick(usage) : null;
      const limit = metric ? limits(metric) : null;
      const state = limit ? thresholdState(value, limit.warning, limit.critical) : "ok";
      return { label, value, unit, format, color, state, trend: recent.map(pick) };
    };
    return [
      tile("Running", (point) => point.running, "", whole, 1),
      tile("Waiting", (point) => point.waiting, "", whole, 3, "waiting"),
      tile("KV cache", (point) => point.kv_cache_percent, "%", whole, 4, "kv_cache_percent"),
      tile("Tokens out", (point) => point.tokens_out_per_s, "tok/s", whole, 2),
      tile("TTFT", (point) => point.ttft_seconds, "s", (value) => value.toFixed(2), 3, "ttft_seconds"),
    ];
  });

  const run = $derived(testRun(instance));
  const acting = $derived(action?.result === "running");
  // The run being tested, and the latest result with the run it's about.
  let testing = $state<string | null>(null);
  let tested = $state.raw<{ run: string; read: InstanceTestRead } | null>(null);

  // An old result never stands next to a new state.
  $effect(() => {
    if (instance.state !== "ready" || acting) tested = null;
  });

  // The selection whose thresholds are loaded or on their way; null means ask again.
  let limitsFor: string | null = null;

  // A new selection starts from its history and drops the last one's thresholds...
  $effect(() => {
    const selected = key;
    untrack(() => {
      points = [];
      longPoints = [];
      markers = [];
      degraded = false;
      tested = null;
      void loadHistory(selected);
      thresholds = [];
      limitsFor = null;
    });
  });

  // ...and each poll asks for thresholds until they arrive: an instance vservx hasn't recorded yet has none.
  $effect(() => {
    void instance;
    untrack(() => {
      if (limitsFor !== key) void loadLimits(key);
    });
  });

  // ...and each poll's newest reading keeps it current.
  // - A reading well after the last one means the page missed some, as polls stop while the tab is
  //   hidden: the history is fetched again for them, so the line doesn't jump straight across the gap.
  $effect(() => {
    const latest = instance.usage;
    if (!latest) return;
    untrack(() => {
      const last = points.at(-1);
      if (last && Date.parse(latest.at) <= Date.parse(last.at)) return;
      points = [...points, latest].slice(-cap);
      if (last && missedReadings(last.at, latest.at, intervalSeconds)) void loadHistory(key);
    });
  });

  // The panels' live window ends at the newest reading, or where the long range was fetched up to.
  $effect(() => {
    if (long && dashboard.span === null) {
      dashboard.end = longEnd || Date.now();
      return;
    }
    const last = points.at(-1);
    dashboard.end = last ? Date.parse(last.at) : Date.now();
  });

  // The ranges offered reach as far back as the history store keeps.
  $effect(() => {
    dashboard.maxMinutes = history.maxRangeMinutes(dashboard.historyMinutes);
  });

  // A range reaching back past the in-memory window comes from the store.
  $effect(() => {
    if (!long) return;
    const span = dashboard.span;
    const range = dashboard.range;
    const selected = key;
    return untrack(() => {
      if (span) {
        void loadLong(selected, span.from, span.to);
        return;
      }
      return every(LONG_RANGE_POLL_MS, () => {
        const to = Date.now();
        return loadLong(selected, to - range * 60_000, to);
      });
    });
  });

  // State changes in what's shown, while there's a store to keep them.
  $effect(() => {
    if (!history.persistent) return;
    const span = dashboard.span;
    const range = dashboard.range;
    const selected = key;
    return untrack(() => {
      if (span) {
        void loadEvents(selected, span.from, span.to);
        return;
      }
      return every(LONG_RANGE_POLL_MS, () => {
        const to = Date.now();
        return loadEvents(selected, to - range * 60_000, to);
      });
    });
  });

  async function loadHistory(selected: string) {
    const { data } = await api.GET("/api/workspaces/{workspace_id}/servers/{server_id}/instances/{name}/history", {
      params: { path: { workspace_id: workspaceId, server_id: serverId, name: instance.name }, query: { source: instance.source } },
    });
    if (!data || selected !== key) return;
    cap = Math.max(1, Math.round((data.history_minutes * 60) / data.interval_seconds));
    intervalSeconds = data.interval_seconds;
    dashboard.historyMinutes = data.history_minutes;
    // Readings that arrived while the history was on its way are newer: keep them after it.
    const after = Date.parse(data.points.at(-1)?.at ?? "1970-01-01T00:00:00Z");
    points = [...data.points, ...points.filter((each) => Date.parse(each.at) > after)].slice(-cap);
  }

  async function loadLong(selected: string, from: number, to: number) {
    const asked = ++longAsked;
    const { data } = await api.GET("/api/workspaces/{workspace_id}/servers/{server_id}/instances/{name}/history", {
      params: {
        path: { workspace_id: workspaceId, server_id: serverId, name: instance.name },
        query: { source: instance.source, from: isoTime(from), to: isoTime(to) },
      },
    });
    if (!data || selected !== key || asked !== longAsked) return;
    longPoints = data.points;
    longEnd = to;
    degraded = data.degraded;
  }

  async function loadEvents(selected: string, from: number, to: number) {
    const asked = ++eventsAsked;
    const { data } = await api.GET("/api/workspaces/{workspace_id}/servers/{server_id}/events", {
      params: {
        path: { workspace_id: workspaceId, server_id: serverId },
        query: { from: isoTime(from), to: isoTime(to), source: instance.source, name: instance.name },
      },
    });
    if (selected !== key || asked !== eventsAsked) return;
    // No markers while the store can't answer.
    markers = (data ?? []).map((change) => ({ at: Date.parse(change.at), label: markerLabel(change) }));
  }

  async function loadLimits(selected: string) {
    limitsFor = selected;
    const loaded = await loadThresholds(workspaceId, serverId, instance.source, instance.name);
    if (selected !== key) return;
    if (loaded) thresholds = loaded;
    else limitsFor = null;
  }

  async function runTest() {
    const asked = run;
    testing = asked;
    tested = null;
    // The instance may have restarted, or another may be on screen, by the time the answer is here.
    const current = () => asked === run && instance.state === "ready" && !acting;
    try {
      const { data, error } = await api.POST(
        "/api/workspaces/{workspace_id}/servers/{server_id}/instances/{name}/test",
        {
          params: {
            path: { workspace_id: workspaceId, server_id: serverId, name: instance.name },
            query: { source: instance.source },
          },
        },
      );
      if (!current()) return;
      if (data) tested = { run: asked, read: data };
      else toast.error(errorMessage(error, "Unable to test"));
    } catch {
      if (current()) toast.error("Unable to reach vservx.");
    } finally {
      if (testing === asked) testing = null;
    }
  }

  // A marker's moment, in Logs.
  function openLogs(at: number) {
    dashboard.span = { from: at - MARKER_WINDOW_MS, to: at + MARKER_WINDOW_MS, by: "zoom" };
    view = "logs";
  }

  function saved(read: ThresholdRead) {
    thresholds = thresholds.map((each) => (each.metric === read.metric ? read : each));
  }
</script>

{#key key}
  <div class="space-y-3" in:fly={{ y: 8, duration: duration(200), easing: easeOut }}>
    <div class="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
      <p class="flex items-center gap-1.5 text-sm">
        <span
          class="size-2 shrink-0 rounded-full {TONE_DOT[INSTANCE_TONE[instance.state]]}
                 {instance.state === 'starting' ? 'motion-safe:animate-pulse' : ''}"
          aria-hidden="true"
        ></span>
        <span class="font-medium">{INSTANCE_WORDS[instance.state]}</span>
        <span class="text-muted-foreground">· {instanceSince(instance)}</span>
      </p>
      <div class="flex flex-wrap items-center gap-2">
        {#if instance.state === "ready"}
          <Button size="sm" variant="outline" disabled={testing === run || acting} onclick={runTest}>
            {testing === run ? "Testing…" : "Test"}
          </Button>
        {/if}
        {#if operator}
          <InstanceActions {workspaceId} {serverId} {serverName} {instance} running={acting} {onacted} />
        {/if}
      </div>
    </div>
    {#if action}
      <ActionNotice {action} {instance} />
    {/if}
    {#if tested?.run === run}
      <InstanceTestResult read={tested.read} />
    {/if}
    {#if operator && offNotice}
      <p class="flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
        {offNotice}
        {#if onallow}
          <Button size="xs" variant="outline" onclick={onallow}>Enable actions</Button>
        {/if}
      </p>
    {/if}
    <p class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
      <span class="font-mono font-medium break-all text-foreground">{instance.model ?? "—"}</span>
      {#if instance.source === "docker"}
        <span>image <span class="font-mono break-all">{instance.image}</span></span>
      {:else}
        <span class="font-mono break-all">{instanceOrigin(instance)}</span>
      {/if}
      <span>context <span class="font-mono tabular-nums">{formatNumber(instance.max_model_len)}</span></span>
      <span>{instance.framework === "vllm" ? "vLLM" : instance.framework} <span class="font-mono">{instance.version ?? "—"}</span></span>
    </p>

    <div role="group" aria-label="View" class="inline-flex rounded-md border text-xs">
      {#each VIEWS as each (each.value)}
        {@const checked = view === each.value}
        <button
          type="button"
          aria-pressed={checked}
          class="px-2.5 py-1 outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset
                 {checked ? 'bg-muted font-medium text-foreground' : 'text-muted-foreground hover:text-foreground'}"
          onclick={() => (view = each.value)}
        >
          {each.label}
        </button>
      {/each}
    </div>

    {#if view === "logs"}
      <InstanceLogs {workspaceId} {serverId} {instance} {dashboard} />
    {:else if instance.state === "ready"}
      <!-- Five across once there's room, otherwise three then two. -->
      <div class="@container">
        <div class="grid grid-cols-3 gap-1.5 @min-[36rem]:grid-cols-5 @min-[36rem]:gap-2">
          {#each tiles as tile (tile.label)}
            <StatPanel {...tile} />
          {/each}
        </div>
      </div>
      {#if long && degraded}
        <p class="flex items-center gap-2 rounded-md border border-warn-border bg-warn-bg px-3 py-1.5 text-xs">
          <span class="size-2 shrink-0 rounded-full bg-status-warn" aria-hidden="true"></span>
          {degradedNotice(dashboard.historyMinutes)}
        </p>
      {/if}
      <PanelGrid>
        <TimeSeriesPanel
          title="Requests"
          unit="req"
          points={shown}
          {markers}
          onmarker={openLogs}
          series={REQUESTS}
          format={whole}
          tick={requestTick}
          threshold={limits("waiting")}
          onthresholds={editor("waiting")}
          {dashboard}
        />
        <TimeSeriesPanel
          title="KV cache used"
          unit="%"
          points={shown}
          {markers}
          onmarker={openLogs}
          series={KV_CACHE}
          format={percent}
          max={100}
          threshold={limits("kv_cache_percent")}
          onthresholds={editor("kv_cache_percent")}
          {dashboard}
        />
        <TimeSeriesPanel
          title="Tokens per second"
          unit="tok/s"
          points={shown}
          {markers}
          onmarker={openLogs}
          series={TOKENS}
          format={whole}
          tick={(value) => `${shortNumber(value)} tok/s`}
          {dashboard}
        />
        <TimeSeriesPanel
          title="Time to first token"
          unit="s"
          points={shown}
          {markers}
          onmarker={openLogs}
          series={TTFT}
          format={formatSeconds}
          threshold={limits("ttft_seconds")}
          onthresholds={editor("ttft_seconds")}
          {dashboard}
        />
      </PanelGrid>
    {:else}
      <div class="space-y-3 rounded-lg border px-4 py-3 text-sm">
        <p>{instanceReason(instance) ?? INSTANCE_WORDS[instance.state]}</p>
        {#if instance.cause}
          <div class="space-y-1">
            {#if instance.state === "starting"}
              <p class="text-muted-foreground">The previous run failed:</p>
            {/if}
            {#if instance.cause.text}
              <p class="font-medium break-words">{instance.cause.text}</p>
            {/if}
            <p class="font-mono text-xs break-words text-muted-foreground">{instance.cause.line}</p>
          </div>
          <Button size="xs" variant="outline" onclick={() => (view = "logs")}>View logs</Button>
        {/if}
      </div>
    {/if}
    <!-- Outside the ready check: an instance that stops answering mid-edit keeps the dialog and what was typed. -->
    {#if editingRead}
      <ThresholdDialog
        bind:open={dialogOpen}
        {workspaceId}
        {serverId}
        {serverName}
        source={instance.source}
        name={instance.name}
        current={editingRead}
        onsaved={saved}
      />
    {/if}
  </div>
{/key}
