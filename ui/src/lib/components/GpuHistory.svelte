<script lang="ts">
  import { untrack } from "svelte";
  import { api, type GpuPointRead, type GpuRead, type GpuSeriesRead } from "$lib/api/client";
  import { missedReadings, type SeriesColor, type SeriesSpec } from "$lib/chart";
  import { Dashboard } from "$lib/charts/dashboard.svelte";
  import PanelGrid from "$lib/components/charts/PanelGrid.svelte";
  import PanelToolbar from "$lib/components/charts/PanelToolbar.svelte";
  import TimeSeriesPanel from "$lib/components/charts/TimeSeriesPanel.svelte";
  import CollapsibleSection from "$lib/components/CollapsibleSection.svelte";
  import { degradedNotice, history, isoTime, LONG_RANGE_POLL_MS, reachesBack } from "$lib/history.svelte";
  import { every } from "$lib/poll";
  import { formatNumber } from "$lib/watch";

  // The server's GPUs over time: utilization, memory used and temperature, one line per GPU.
  // - Within the in-memory window, the panels draw `rows`, kept current by each poll's GPU reading.
  // - A range reaching back further is fetched from the history store into `longRows`: again when the
  //   range or span changes, and every minute while live. Served from memory instead, it says so.
  // - Mount it once per server (a {#key}), so each server starts with its own range and readings.
  let {
    workspaceId,
    serverId,
    gpus,
    readAt,
    historyMinutes,
  }: {
    workspaceId: number;
    serverId: number;
    /** The newest reading of each GPU, from the poll. */
    gpus: GpuRead[];
    readAt: string | null;
    historyMinutes: number;
  } = $props();

  /** Every GPU's reading at one moment, by GPU index. */
  type Row = { at: string; gpus: Record<number, GpuPointRead> };

  const dashboard = new Dashboard();
  let rows = $state.raw<Row[]>([]);
  let longRows = $state.raw<Row[]>([]);
  let longEnd = $state(0);
  let degraded = $state(false);
  // How many readings the in-memory window holds, and how often the backend takes one.
  let cap = 360;
  let intervalSeconds = 5;
  // Only the newest long-range request is applied: an older answer arriving late is dropped.
  let longAsked = 0;

  const long = $derived(reachesBack(dashboard));
  const shown = $derived(long ? longRows : rows);

  // Five colours: a sixth GPU shares the first's.
  const perGpu = (value: (point: GpuPointRead) => number | null) =>
    gpus.map(
      (gpu, i): SeriesSpec<Row> => ({
        key: `gpu-${gpu.index}`,
        label: `GPU ${gpu.index}`,
        color: ((i % 5) + 1) as SeriesColor,
        value: (row) => {
          const point = row.gpus[gpu.index];
          return point ? value(point) : null;
        },
      }),
    );
  const UTILIZATION = $derived(perGpu((point) => point.utilization_percent));
  const MEMORY = $derived(perGpu((point) => (point.memory_used_mib === null ? null : point.memory_used_mib / 1024)));
  const TEMPERATURE = $derived(perGpu((point) => point.temperature_c));

  const whole = (value: number) => formatNumber(value);
  const percent = (value: number) => `${formatNumber(value)}%`;
  const gigabytes = (value: number) => `${formatNumber(value, 1)} GB`;
  const degrees = (value: number) => `${formatNumber(value)}°C`;

  /** One row per moment, from each GPU's own list of readings. */
  function toRows(series: GpuSeriesRead[]): Row[] {
    const byAt = new Map<string, Row>();
    for (const gpu of series) {
      for (const point of gpu.points) {
        const row = byAt.get(point.at) ?? { at: point.at, gpus: {} };
        row.gpus[gpu.index] = point;
        byAt.set(point.at, row);
      }
    }
    return [...byAt.values()].sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  }

  void loadHistory();

  // The ranges offered reach as far back as the history store keeps.
  $effect(() => {
    dashboard.historyMinutes = historyMinutes;
    dashboard.maxMinutes = history.maxRangeMinutes(historyMinutes);
  });

  // Each poll's GPU reading keeps the in-memory window current.
  // - A reading well after the last one means the page missed some, as polls stop while the tab is
  //   hidden: the history is fetched again for them.
  $effect(() => {
    const at = readAt;
    const current = gpus;
    if (!at || current.length === 0) return;
    untrack(() => {
      const last = rows.at(-1);
      if (last && Date.parse(at) <= Date.parse(last.at)) return;
      const row: Row = { at, gpus: {} };
      for (const gpu of current) {
        row.gpus[gpu.index] = {
          at,
          utilization_percent: gpu.utilization_percent,
          memory_used_mib: gpu.memory_used_mib,
          memory_total_mib: gpu.memory_total_mib,
          temperature_c: gpu.temperature_c,
        };
      }
      rows = [...rows, row].slice(-cap);
      if (last && missedReadings(last.at, at, intervalSeconds)) void loadHistory();
    });
  });

  // The panels' live window ends at the newest reading, or where the long range was fetched up to.
  $effect(() => {
    if (long && dashboard.span === null) {
      dashboard.end = longEnd || Date.now();
      return;
    }
    const last = rows.at(-1);
    dashboard.end = last ? Date.parse(last.at) : Date.now();
  });

  // A range reaching back past the in-memory window comes from the store.
  $effect(() => {
    if (!long) return;
    const span = dashboard.span;
    const range = dashboard.range;
    return untrack(() => {
      if (span) {
        void loadLong(span.from, span.to);
        return;
      }
      return every(LONG_RANGE_POLL_MS, () => {
        const to = Date.now();
        return loadLong(to - range * 60_000, to);
      });
    });
  });

  async function loadHistory() {
    const { data } = await api.GET("/api/workspaces/{workspace_id}/servers/{server_id}/gpus/history", {
      params: { path: { workspace_id: workspaceId, server_id: serverId } },
    });
    if (!data) return;
    intervalSeconds = data.interval_seconds;
    cap = Math.max(1, Math.round((historyMinutes * 60) / intervalSeconds));
    const loaded = toRows(data.gpus);
    // Readings that arrived while the history was on its way are newer: keep them after it.
    const after = Date.parse(loaded.at(-1)?.at ?? "1970-01-01T00:00:00Z");
    rows = [...loaded, ...rows.filter((row) => Date.parse(row.at) > after)].slice(-cap);
  }

  async function loadLong(from: number, to: number) {
    const asked = ++longAsked;
    const { data } = await api.GET("/api/workspaces/{workspace_id}/servers/{server_id}/gpus/history", {
      params: { path: { workspace_id: workspaceId, server_id: serverId }, query: { from: isoTime(from), to: isoTime(to) } },
    });
    if (!data || asked !== longAsked) return;
    longRows = toRows(data.gpus);
    longEnd = to;
    degraded = data.degraded;
  }
</script>

<CollapsibleSection id="gpu-history" title="GPU history">
  {#snippet aside()}<PanelToolbar {dashboard} />{/snippet}
  <div class="space-y-3">
    {#if long && degraded}
      <p class="flex items-center gap-2 rounded-md border border-warn-border bg-warn-bg px-3 py-1.5 text-xs">
        <span class="size-2 shrink-0 rounded-full bg-status-warn" aria-hidden="true"></span>
        {degradedNotice(historyMinutes)}
      </p>
    {/if}
    <PanelGrid>
      <TimeSeriesPanel title="Utilization" unit="%" points={shown} series={UTILIZATION} format={percent} max={100} {dashboard} />
      <TimeSeriesPanel title="Memory used" unit="GB" points={shown} series={MEMORY} format={gigabytes} {dashboard} />
      <TimeSeriesPanel title="Temperature" unit="°C" points={shown} series={TEMPERATURE} format={degrees} tick={whole} {dashboard} />
    </PanelGrid>
  </div>
</CollapsibleSection>
