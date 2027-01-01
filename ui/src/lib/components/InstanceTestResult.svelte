<script lang="ts">
  import type { InstanceTestRead } from "$lib/api/client";
  import { clockTime } from "$lib/format";
  import { testLine } from "$lib/instance-test";
  import { TONE_DOT } from "$lib/servers";

  // Whether an instance's model answered the test, how fast, and what it said or why not.
  let { read }: { read: InstanceTestRead } = $props();

  const line = $derived(testLine(read));
</script>

<div role="status">
  <p class="flex flex-wrap items-center gap-x-1.5 text-sm">
    <span class="size-2 shrink-0 rounded-full {TONE_DOT[line.tone]}" aria-hidden="true"></span>
    <span class="font-medium">{line.title}</span>
    <span class="text-muted-foreground tabular-nums">
      {#if line.times}· {line.times}{/if} · {clockTime(read.at)}
    </span>
  </p>
  {#if line.detail}
    <p class="pl-3.5 text-xs wrap-anywhere text-muted-foreground">{line.detail}</p>
  {/if}
</div>
