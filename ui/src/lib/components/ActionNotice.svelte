<script lang="ts">
  import { actionLine } from "$lib/actions";
  import type { ActionRead, WatchedInstanceRead } from "$lib/api/client";
  import { TONE_DOT } from "$lib/servers";

  // An instance's running action, who stopped it, or why its last action failed.
  // - `instance` is null when its container is gone.
  // - The API sends a failure's output to operators and owners only.
  let { action, instance }: { action: ActionRead; instance: WatchedInstanceRead | null } = $props();

  const line = $derived(actionLine(action, instance));
  const failed = $derived(action.result === "failed");
</script>

{#if line}
  <div role="status" class={failed ? "space-y-1.5 rounded-lg border px-3 py-2" : ""}>
    <p class="flex items-center gap-1.5 text-sm">
      <span
        class="size-2 shrink-0 rounded-full {TONE_DOT[line.tone]}
               {action.result === 'running' ? 'motion-safe:animate-pulse' : ''}"
        aria-hidden="true"
      ></span>
      {line.text}
    </p>
    {#if failed && action.message}
      <pre class="max-h-60 overflow-auto font-mono text-xs break-words whitespace-pre-wrap text-muted-foreground">{action.message}</pre>
    {/if}
  </div>
{/if}
