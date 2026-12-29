<script lang="ts" module>
  let panels = 0;
  // The panel under the pointer or the last tap: only it shows a tooltip, while the others mark the moment.
  let active: string | null = null;
</script>

<script lang="ts" generics="P extends { at: string }">
  import EllipsisIcon from "@lucide/svelte/icons/ellipsis";
  import Maximize2Icon from "@lucide/svelte/icons/maximize-2";
  import Minimize2Icon from "@lucide/svelte/icons/minimize-2";
  import XIcon from "@lucide/svelte/icons/x";
  import { mode } from "mode-watcher";
  import { untrack } from "svelte";
  import { innerHeight } from "svelte/reactivity/window";
  import uPlot from "uplot";
  import "uplot/dist/uPlot.min.css";
  import type { ThresholdRead } from "$lib/api/client";
  import {
    niceMax,
    seriesStats,
    textWidth,
    timeLabel,
    toColumns,
    type Marker,
    type SeriesColor,
    type SeriesSpec,
  } from "$lib/chart";
  import { alpha, cssColor, seriesColor } from "$lib/charts/colors";
  import type { Dashboard } from "$lib/charts/dashboard.svelte";
  import TimeSeriesPanel from "$lib/components/charts/TimeSeriesPanel.svelte";
  import { Button, buttonVariants } from "$lib/components/ui/button/index.js";
  import * as Dialog from "$lib/components/ui/dialog/index.js";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu/index.js";
  import { phone } from "$lib/layout.svelte";

  // One metric over the dashboard's window, drawn by uPlot, with a stats legend under it.
  // - The canvas is hidden from assistive technology; the legend table carries the numbers.
  // - Every panel with the same dashboard shares a crosshair and a zoom.
  // - Colours are read from the theme each time the chart draws, so a theme switch only needs a redraw.
  // - `threshold` draws amber and red bands for the series whose metric it names; `onthresholds`, given
  //   only to those who may change them, adds "Set thresholds" to the menu.
  // - Full screen, the panel is the dialog's whole content: no frame of its own, and its close button
  //   sits in the header's icon row where ⤢ is in the grid.
  // - `markers` are dashed vertical lines over the series; the tooltip names those under the pointer.
  //   With `onmarker`, a click on one (not the end of a zoom drag) passes its time.
  let {
    title,
    unit,
    format,
    tick,
    points,
    series,
    markers = [],
    max,
    threshold = null,
    dashboard,
    height = 150,
    fullscreen = false,
    onthresholds,
    onclose,
    onmarker,
  }: {
    title: string;
    unit: string;
    format: (value: number) => string;
    tick?: (value: number) => string;
    points: P[];
    series: SeriesSpec<P>[];
    markers?: Marker[];
    max?: number;
    threshold?: ThresholdRead | null;
    dashboard: Dashboard;
    height?: number;
    fullscreen?: boolean;
    onthresholds?: () => void;
    onclose?: () => void;
    onmarker?: (at: number) => void;
  } = $props();

  type Publishing = uPlot & { setCursor(opts: { left: number; top: number }, fire: boolean, publish: boolean): void };

  const FONT = "11px 'Geist Variable', system-ui, sans-serif";
  const id = `panel-${++panels}`;

  let container: HTMLDivElement;
  let chart = $state.raw<uPlot | null>(null);
  let expanded = $state(false);
  let viewing = $state(false);
  let hidden = $state<string[]>([]);
  let tip = $state<{
    left: number;
    flip: boolean;
    time: string;
    marks: string[];
    rows: { label: string; color: SeriesColor; value: string }[];
  } | null>(null);

  const chartHeight = $derived(expanded && !phone.current ? 260 : height);
  const columns = $derived(toColumns(points, series, dashboard.window.from, dashboard.window.to));
  const stats = $derived(series.map((_, i) => seriesStats(columns[i + 1])));
  const keys = $derived(series.map((each) => each.key).join(","));
  // What the x-axis spans; uPlot reads it each time it ranges the scale.
  let shown = untrack(() => dashboard.window);

  const show = (value: number | null | undefined) => (value === null || value === undefined ? "—" : format(value));

  // A chart per set of series; a phone gets one without drag-to-zoom.
  $effect(() => {
    void keys;
    const touch = phone.current;
    const made = untrack(() => new uPlot(options(touch), columns, container));
    chart = made;
    const resize = new ResizeObserver(() => made.setSize({ width: container.clientWidth, height: untrack(() => chartHeight) }));
    resize.observe(container);
    const unbind = listen(made);
    return () => {
      unbind();
      resize.disconnect();
      made.destroy();
      chart = null;
      tip = null;
    };
  });

  // uPlot ranges the x scale only when there's data, so an empty window is set by hand to keep its axis.
  $effect(() => {
    const data = columns;
    const window = dashboard.window;
    if (!chart) return;
    shown = window;
    chart.setData(data);
    if (data[0].length === 0) chart.setScale("x", { min: window.from / 1000, max: window.to / 1000 });
  });

  $effect(() => {
    const next = chartHeight;
    chart?.setSize({ width: container.clientWidth, height: next });
  });

  $effect(() => {
    const off = hidden;
    const made = chart;
    if (!made) return;
    series.forEach((each, i) => made.setSeries(i + 1, { show: !off.includes(each.key) }, false));
  });

  $effect(() => {
    void threshold;
    void markers;
    chart?.redraw(false, false);
  });

  // mode-watcher switches the page's class first; the redraw waits a frame so it reads the new colours.
  $effect(() => {
    void mode.current;
    const made = chart;
    if (!made) return;
    requestAnimationFrame(() => {
      if (chart === made) made.redraw(true, true);
    });
  });

  function options(touch: boolean): uPlot.Options {
    const single = series.length === 1;
    const axis = {
      stroke: () => cssColor("--muted-foreground"),
      font: FONT,
      grid: { stroke: () => cssColor("--border"), width: 1 },
      ticks: { show: false },
    };
    return {
      width: container.clientWidth,
      height: chartHeight,
      legend: { show: false },
      padding: [8, 8, 0, 0],
      scales: {
        x: { time: true, range: () => [shown.from / 1000, shown.to / 1000] },
        y: { range: (_self, _min, dataMax) => [0, max ?? niceMax(Number.isFinite(dataMax) ? dataMax : 0)] },
      },
      axes: [
        {
          ...axis,
          size: 24,
          gap: 4,
          space: touch ? 80 : 60,
          values: (_self, splits, _axis, _space, step) => splits.map((each) => timeLabel(each, step)),
        },
        { ...axis, size: labelWidth, gap: 6, space: 28, values: (_self, splits) => splits.map((value) => (tick ?? format)(value)) },
      ],
      series: [
        {},
        ...series.map((each) => ({
          label: each.label,
          stroke: () => seriesColor(each.color),
          width: 1.5,
          spanGaps: false,
          fill: single ? () => alpha(seriesColor(each.color), 0.12) : undefined,
          points: { show: false },
        })),
      ],
      cursor: {
        sync: { key: dashboard.syncKey, setSeries: false },
        drag: touch ? { x: false, y: false, setScale: false } : { x: true, y: false, setScale: false, dist: 5 },
        points: { size: 7, width: 2, fill: () => cssColor("--card") },
        bind: {
          dblclick: () => () => {
            dashboard.live();
            return null;
          },
        },
      },
      hooks: {
        setSelect: [
          (self) => {
            if (self.select.width <= 0) return;
            const from = self.posToVal(self.select.left, "x") * 1000;
            const to = self.posToVal(self.select.left + self.select.width, "x") * 1000;
            self.setSelect({ left: 0, top: 0, width: 0, height: 0 }, false);
            dashboard.zoom(from, to);
          },
        ],
        setCursor: [(self) => showTip(self)],
        drawClear: [(self) => drawThresholds(self)],
        draw: [(self) => drawMarkers(self)],
      },
    };
  }

  // Bands and dashed lines for the thresholds, under the grid and the series.
  // - Amber from warning up to critical (or the top), red above critical.
  // - They never change the y scale: a line above the visible top isn't drawn.
  function drawThresholds(self: uPlot) {
    const limits = threshold;
    if (!limits || !series.some((each) => each.metric === limits.metric)) return;
    const top = self.scales.y.max ?? 0;
    const { left, top: plotTop, width, height: plotHeight } = self.bbox;
    const y = (value: number) => self.valToPos(value, "y", true);
    const warn = cssColor("--status-warn");
    const bad = cssColor("--status-bad");
    const ctx = self.ctx;
    ctx.save();
    ctx.beginPath();
    ctx.rect(left, plotTop, width, plotHeight);
    ctx.clip();
    if (limits.warning !== null && limits.warning < top) {
      const upper = limits.critical !== null ? Math.min(limits.critical, top) : top;
      ctx.fillStyle = alpha(warn, 0.1);
      ctx.fillRect(left, y(upper), width, y(limits.warning) - y(upper));
    }
    if (limits.critical !== null && limits.critical < top) {
      ctx.fillStyle = alpha(bad, 0.12);
      ctx.fillRect(left, plotTop, width, y(limits.critical) - plotTop);
    }
    ctx.lineWidth = uPlot.pxRatio;
    ctx.setLineDash([4 * uPlot.pxRatio, 3 * uPlot.pxRatio]);
    for (const [value, color] of [[limits.warning, warn], [limits.critical, bad]] as const) {
      if (value === null || value >= top) continue;
      const at = Math.round(y(value)) + 0.5;
      ctx.strokeStyle = color;
      ctx.beginPath();
      ctx.moveTo(left, at);
      ctx.lineTo(left + width, at);
      ctx.stroke();
    }
    ctx.restore();
  }

  // A dashed vertical line at each marker inside the plot, over the series.
  function drawMarkers(self: uPlot) {
    if (markers.length === 0) return;
    const { left, top, width, height: plotHeight } = self.bbox;
    const ctx = self.ctx;
    ctx.save();
    ctx.strokeStyle = cssColor("--muted-foreground");
    ctx.lineWidth = uPlot.pxRatio;
    ctx.setLineDash([3 * uPlot.pxRatio, 3 * uPlot.pxRatio]);
    for (const marker of markers) {
      const x = Math.round(self.valToPos(marker.at / 1000, "x", true)) + 0.5;
      if (x < left || x > left + width) continue;
      ctx.beginPath();
      ctx.moveTo(x, top);
      ctx.lineTo(x, top + plotHeight);
      ctx.stroke();
    }
    ctx.restore();
  }

  // The markers within a few pixels of the pointer, `left` pixels into the plot.
  function marksNear(made: uPlot, left: number): Marker[] {
    return markers.filter((marker) => Math.abs(made.valToPos(marker.at / 1000, "x") - left) <= 6);
  }

  // The y-axis is as wide as its longest label, since labels carry units ("1.2k tok/s").
  function labelWidth(self: uPlot, values: string[] | null): number {
    if (!values || values.length === 0) return 40;
    return Math.ceil(textWidth(self.ctx, FONT, values)) + 14;
  }

  // A mouse makes this panel active while over it. A finger makes it active on touch, and a sideways
  // drag moves the crosshair while an up-down one still scrolls the page (touch-action: pan-y).
  function listen(made: uPlot): () => void {
    const over = made.over;
    over.style.touchAction = "pan-y";
    const enter = (event: PointerEvent) => {
      if (event.pointerType === "mouse") active = id;
    };
    const leave = (event: PointerEvent) => {
      if (event.pointerType === "mouse" && active === id) {
        active = null;
        tip = null;
      }
    };
    const follow = (event: PointerEvent) => {
      if (event.pointerType === "mouse") return;
      active = id;
      const box = over.getBoundingClientRect();
      // Fired and published, so the other panels mark the same moment and drop their tooltips.
      // - uPlot's setCursor takes a third "publish to the sync group" argument its types leave out.
      (made as Publishing).setCursor({ left: event.clientX - box.left, top: event.clientY - box.top }, true, true);
    };
    // A click on a marker, but not the end of a drag that zooms.
    let pressedAt = 0;
    const press = (event: PointerEvent) => (pressedAt = event.clientX);
    const click = (event: MouseEvent) => {
      if (!onmarker || Math.abs(event.clientX - pressedAt) > 4) return;
      const near = marksNear(made, event.clientX - over.getBoundingClientRect().left)[0];
      if (near) onmarker(near.at);
    };
    over.addEventListener("pointerenter", enter);
    over.addEventListener("pointerleave", leave);
    over.addEventListener("pointerdown", follow);
    over.addEventListener("pointerdown", press);
    over.addEventListener("pointermove", follow);
    over.addEventListener("click", click);
    return () => {
      over.removeEventListener("pointerenter", enter);
      over.removeEventListener("pointerleave", leave);
      over.removeEventListener("pointerdown", follow);
      over.removeEventListener("pointerdown", press);
      over.removeEventListener("pointermove", follow);
      over.removeEventListener("click", click);
    };
  }

  function showTip(made: uPlot) {
    const idx = made.cursor.idx;
    const left = made.cursor.left ?? -1;
    const reading = idx !== null && idx !== undefined;
    const marks = left < 0 ? [] : marksNear(made, left).map((marker) => marker.label);
    made.over.style.cursor = onmarker && marks.length > 0 ? "pointer" : "";
    if (active !== id || left < 0 || (!reading && marks.length === 0)) {
      tip = null;
      return;
    }
    const offset = made.over.getBoundingClientRect().left - container.getBoundingClientRect().left;
    tip = {
      left: offset + left,
      flip: left > made.over.clientWidth * 0.6,
      time: timeLabel(reading ? made.data[0][idx] : made.posToVal(left, "x"), 1),
      marks,
      rows: reading
        ? series.flatMap((each, i) =>
            hidden.includes(each.key) ? [] : [{ label: each.label, color: each.color, value: show(made.data[i + 1][idx]) }],
          )
        : [],
    };
  }

  // A click hides or shows a series. Ctrl or ⌘ shows only that one, and the same again shows them all.
  function toggle(event: MouseEvent, key: string) {
    if (event.ctrlKey || event.metaKey) {
      const others = series.map((each) => each.key).filter((each) => each !== key);
      const alone = others.every((each) => hidden.includes(each)) && !hidden.includes(key);
      hidden = alone ? [] : others;
    } else {
      hidden = hidden.includes(key) ? hidden.filter((each) => each !== key) : [...hidden, key];
    }
  }
</script>

<!-- Positioned, so the legend's screen-reader-only header (absolutely placed) is held inside the panel:
     otherwise its containing block is the page, and it stretches the page below the scrolled details pane. -->
<div
  class="relative flex min-w-0 flex-col
         {fullscreen ? '' : 'rounded-lg border bg-card px-3 py-2'} {expanded && !fullscreen ? '@min-[40rem]:col-span-2' : ''}"
  role="group"
  aria-labelledby={id}
>
  <div class="flex items-center justify-between gap-2">
    <h4 {id} class="truncate text-xs font-semibold">
      {title}<span class="ml-1.5 font-normal text-muted-foreground">{unit}</span>
    </h4>
    <div class="-mr-1.5 flex shrink-0 items-center text-muted-foreground">
      {#if !fullscreen && !phone.current}
        <Button
          variant="ghost"
          size="icon-xs"
          aria-label={expanded ? `Shrink ${title}` : `Expand ${title}`}
          aria-pressed={expanded}
          onclick={() => (expanded = !expanded)}
        >
          {#if expanded}<Minimize2Icon />{:else}<Maximize2Icon />{/if}
        </Button>
      {/if}
      <DropdownMenu.Root>
        <DropdownMenu.Trigger class={buttonVariants({ variant: "ghost", size: "icon-xs" })} aria-label="{title} options">
          <EllipsisIcon />
        </DropdownMenu.Trigger>
        <DropdownMenu.Content align="end">
          {#if !fullscreen}
            <DropdownMenu.Item onSelect={() => (viewing = true)}>View full screen</DropdownMenu.Item>
          {/if}
          <DropdownMenu.Item disabled={dashboard.span === null} onSelect={() => dashboard.live()}>Reset zoom</DropdownMenu.Item>
          {#if onthresholds}
            <DropdownMenu.Item onSelect={onthresholds}>Set thresholds</DropdownMenu.Item>
          {/if}
        </DropdownMenu.Content>
      </DropdownMenu.Root>
      {#if onclose}
        <Button variant="ghost" size="icon-xs" aria-label="Close full screen" onclick={onclose}>
          <XIcon />
        </Button>
      {/if}
    </div>
  </div>

  <div class="relative mt-1">
    <div bind:this={container} class="min-w-0" style:height="{chartHeight}px" aria-hidden="true"></div>
    {#if tip}
      <div
        class="pointer-events-none absolute top-1 z-10 rounded-md border bg-popover px-2 py-1 text-[11px] whitespace-nowrap text-popover-foreground tabular-nums shadow-sm"
        style:left="{tip.left}px"
        style:transform={tip.flip ? "translateX(calc(-100% - 8px))" : "translateX(8px)"}
        aria-hidden="true"
      >
        <div class="text-muted-foreground">{tip.time}</div>
        {#each tip.marks as mark, index (index)}
          <div class="font-medium">{mark}</div>
        {/each}
        {#if onmarker && tip.marks.length > 0}
          <div class="text-muted-foreground">Click for logs</div>
        {/if}
        {#each tip.rows as row (row.label)}
          <div class="flex justify-between gap-3">
            <span class="inline-flex items-center gap-1.5">
              <i class="inline-block h-[3px] w-2.5 rounded-full" style:background="var(--series-{row.color})"></i>{row.label}
            </span>
            <span class="font-medium">{row.value}</span>
          </div>
        {/each}
      </div>
    {/if}
  </div>

  <table class="mt-1.5 w-full text-[11px] tabular-nums">
    <thead>
      <tr class="text-muted-foreground">
        <th scope="col" class="text-left font-normal"><span class="sr-only">Series</span></th>
        {#each ["last", "min", "max", "mean"] as heading (heading)}
          <th scope="col" class="px-1.5 text-right font-normal">{heading}</th>
        {/each}
      </tr>
    </thead>
    <tbody>
      {#each series as each, i (each.key)}
        {@const off = hidden.includes(each.key)}
        <tr class="transition-opacity {off ? 'opacity-40' : ''}">
          <th scope="row" class="text-left font-normal">
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-sm outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring"
              aria-pressed={!off}
              title="Click to hide or show. Ctrl or ⌘ click to show only this."
              onclick={(event) => toggle(event, each.key)}
            >
              <i class="inline-block h-[3px] w-2.5 rounded-full" style:background="var(--series-{each.color})"></i>{each.label}
            </button>
          </th>
          <td class="px-1.5 text-right">{show(stats[i].last)}</td>
          <td class="px-1.5 text-right">{show(stats[i].min)}</td>
          <td class="px-1.5 text-right">{show(stats[i].max)}</td>
          <td class="px-1.5 text-right">{show(stats[i].mean)}</td>
        </tr>
      {/each}
    </tbody>
  </table>
</div>

{#if !fullscreen}
  <Dialog.Root bind:open={viewing}>
    <!-- Never taller than the screen, so its close button stays reachable on a landscape phone. -->
    <Dialog.Content
      showCloseButton={false}
      class="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-[min(72rem,calc(100vw-2rem))]"
    >
      <Dialog.Title class="sr-only">{title}</Dialog.Title>
      {#if viewing}
        <TimeSeriesPanel
          {title}
          {unit}
          {format}
          {tick}
          {points}
          {series}
          {markers}
          {max}
          {threshold}
          {dashboard}
          onmarker={onmarker &&
            ((at: number) => {
              viewing = false;
              onmarker(at);
            })}
          fullscreen
          onclose={() => (viewing = false)}
          height={Math.max(160, (innerHeight.current ?? 600) - 200)}
        />
      {/if}
    </Dialog.Content>
  </Dialog.Root>
{/if}
