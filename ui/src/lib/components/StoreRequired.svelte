<script lang="ts">
  import { session } from "$lib/session.svelte";

  // What a page that needs a history store shows without one. Only admins can set it, so only they see how.
  let { what }: { what: string } = $props();
</script>

<div class="space-y-1 rounded-xl border p-5 text-sm">
  <p>Connect a history database to keep {what}.</p>
  {#if session.user?.role === "admin"}
    <p class="text-muted-foreground">Set <span class="font-mono">VSERVX_HISTORY_URL</span> to a PostgreSQL database.</p>
  {/if}
</div>
