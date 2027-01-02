<script lang="ts">
  import { untrack } from "svelte";
  import { redeployNotes, unsetWarning } from "$lib/actions";
  import { api, errorMessage, type RedeployCheckRead } from "$lib/api/client";
  import PreflightChecks from "$lib/components/PreflightChecks.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog/index.js";
  import { Button } from "$lib/components/ui/button/index.js";
  import { localDateTime, relativeTime } from "$lib/format";
  import { history } from "$lib/history.svelte";
  import { confirmLabel, loadPreflight, type Preflight } from "$lib/preflight";
  import type { InstanceRef } from "$lib/watch";

  // Asks before a redeploy, with what it would do now: read from the server each time the dialog opens.
  // - Redeploy stays off until that has arrived, and when it says why it can't be done.
  // - The checks before a start fill in below it, and Redeploy doesn't wait for them.
  // - onConfirm gets the fingerprint of the compose files that were shown; null for a systemd service.
  // - onConfirm throws with the words to show when it's refused, and the dialog stays open.
  let {
    open = $bindable(false),
    workspaceId,
    serverId,
    instance,
    title,
    message,
    onConfirm,
  }: {
    open?: boolean;
    workspaceId: number;
    serverId: number;
    instance: InstanceRef;
    title: string;
    message: string;
    onConfirm: (fingerprint: string | null) => Promise<void>;
  } = $props();

  let check = $state.raw<RedeployCheckRead | null>(null);
  let preflight = $state.raw<Preflight | null>(null);
  let problem = $state<string | null>(null);
  let busy = $state(false);
  // Counts the openings: an answer meant for an earlier one is dropped.
  let opening = 0;

  $effect(() => {
    if (open) untrack(() => void load());
  });

  async function load() {
    const mine = ++opening;
    check = null;
    preflight = null;
    problem = null;
    void loadPreflight(workspaceId, serverId, instance, "redeploy").then((checks) => {
      if (mine === opening) preflight = checks;
    });
    let found: RedeployCheckRead | null = null;
    let failed: string | null = null;
    try {
      const { data, error } = await api.GET(
        "/api/workspaces/{workspace_id}/servers/{server_id}/instances/{name}/redeploy",
        {
          params: {
            path: { workspace_id: workspaceId, server_id: serverId, name: instance.name },
            query: { source: instance.source },
          },
        },
      );
      if (data) found = data;
      else failed = errorMessage(error, "Unable to check the server");
    } catch {
      failed = "Unable to reach vservx.";
    }
    if (mine === opening) [check, problem] = [found, failed];
  }

  async function confirm() {
    if (!check) return;
    busy = true;
    problem = null;
    try {
      await onConfirm(check.fingerprint);
      open = false;
    } catch (error) {
      problem = (error as Error).message;
    } finally {
      busy = false;
    }
  }
</script>

<AlertDialog.Root bind:open>
  <AlertDialog.Content class="max-h-[calc(100dvh-2rem)] overflow-y-auto data-[size=default]:sm:max-w-lg">
    <AlertDialog.Header>
      <AlertDialog.Title>{title}</AlertDialog.Title>
      <AlertDialog.Description>{message}</AlertDialog.Description>
    </AlertDialog.Header>
    <div class="min-w-0 space-y-2 text-sm" aria-live="polite">
      {#if check?.problem}
        <p>This instance cannot be redeployed now:</p>
        <pre class="max-h-60 overflow-auto font-mono text-xs break-words whitespace-pre-wrap text-destructive">{check.problem}</pre>
      {:else if check}
        {@const warning = unsetWarning(check)}
        {#if check.service}
          <p>Runs docker compose for the service <span class="font-mono">{check.service}</span>, from:</p>
          <ul class="space-y-1.5">
            {#each check.files as file (file.path)}
              <li>
                <span class="font-mono text-xs break-all">{file.path}</span>
                <span class="block text-xs text-muted-foreground" title={localDateTime(file.changed_at)}>
                  {file.owner} · changed {relativeTime(file.changed_at)}
                </span>
                {#if file.writable_by.length > 0}
                  <span class="block text-xs break-words">{file.writable_by.join(", ")} can change it</span>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
        {#each redeployNotes(instance.source, check, history.persistent) as note (note)}
          <p>{note}</p>
        {/each}
        {#if warning}
          <p class="rounded-lg border border-warn-border bg-warn-bg px-3 py-2">{warning}</p>
        {/if}
      {:else if !problem}
        <p class="text-muted-foreground">Checking the server…</p>
      {/if}
      {#if problem}
        <p class="text-destructive">{problem}</p>
      {/if}
    </div>
    {#if check && !check.problem && !(preflight && "refusal" in preflight)}
      <section class="min-w-0 space-y-2 border-t pt-3">
        <h3 class="text-sm font-medium">Before it starts</h3>
        <PreflightChecks found={preflight} />
      </section>
    {/if}
    <AlertDialog.Footer>
      <AlertDialog.Cancel>Cancel</AlertDialog.Cancel>
      <Button onclick={confirm} disabled={busy || !check || check.problem !== null}>
        {confirmLabel("redeploy", preflight)}
      </Button>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
