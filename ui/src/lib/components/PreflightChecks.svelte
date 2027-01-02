<script lang="ts">
  import CircleCheckIcon from "@lucide/svelte/icons/circle-check";
  import CircleQuestionMarkIcon from "@lucide/svelte/icons/circle-question-mark";
  import TriangleAlertIcon from "@lucide/svelte/icons/triangle-alert";
  import type { PreflightResult } from "$lib/api/client";
  import { CHECK_NAMES, RESULT_WORDS, type Preflight } from "$lib/preflight";

  // The checks before a start, as far as they've arrived: null while they're being made.
  // A refusal shows nothing: pressing the button says it.
  let { found }: { found: Preflight | null } = $props();

  const ICONS: Record<PreflightResult, { icon: typeof CircleCheckIcon; tone: string }> = {
    passed: { icon: CircleCheckIcon, tone: "text-status-ok" },
    warning: { icon: TriangleAlertIcon, tone: "text-status-warn" },
    not_checked: { icon: CircleQuestionMarkIcon, tone: "text-muted-foreground" },
  };
</script>

<div class="min-w-0 text-sm" aria-live="polite">
  {#if found === null}
    <p class="text-muted-foreground">Checking the server…</p>
  {:else if "failed" in found}
    <p class="text-destructive">vservx was unable to check the server.</p>
  {:else if "checks" in found}
    <ul class="space-y-2">
      {#each found.checks as check (check.kind)}
        {@const { icon: Icon, tone } = ICONS[check.result]}
        <li class="grid grid-cols-[auto_1fr] gap-x-2 sm:grid-cols-[auto_6.5rem_1fr]">
          <Icon class="mt-0.5 size-4 {tone}" role="img" aria-label={RESULT_WORDS[check.result]} />
          <span class="font-medium">{CHECK_NAMES[check.kind]}</span>
          <div class="col-start-2 min-w-0 wrap-anywhere sm:col-start-3">
            <p class={check.result === "not_checked" ? "text-muted-foreground" : ""}>
              {#if check.result === "not_checked"}{RESULT_WORDS.not_checked}.{/if}
              {check.text}
            </p>
            {#each check.details as detail (detail)}
              <p class="text-xs text-muted-foreground">{detail}</p>
            {/each}
          </div>
        </li>
      {/each}
    </ul>
  {/if}
</div>
