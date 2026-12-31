<script lang="ts">
  import { untrack } from "svelte";
  import { redeployNotes } from "$lib/actions";
  import { api, errorMessage, type RedeployCheckRead } from "$lib/api/client";
  import * as AlertDialog from "$lib/components/ui/alert-dialog/index.js";
  import { Button } from "$lib/components/ui/button/index.js";
  import type { InstanceRef } from "$lib/watch";

  // Asks before a redeploy, with what it would do now: read from the server each time the dialog opens.
  // - Redeploy stays off until that has arrived.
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
    onConfirm: () => Promise<void>;
  } = $props();

  let check = $state.raw<RedeployCheckRead | null>(null);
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
    problem = null;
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
      else failed = errorMessage(error, "Couldn't check the server");
    } catch {
      failed = "Couldn't reach vservx.";
    }
    if (mine === opening) [check, problem] = [found, failed];
  }

  async function confirm() {
    busy = true;
    problem = null;
    try {
      await onConfirm();
      open = false;
    } catch (error) {
      problem = (error as Error).message;
    } finally {
      busy = false;
    }
  }
</script>

<AlertDialog.Root bind:open>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>{title}</AlertDialog.Title>
      <AlertDialog.Description>{message}</AlertDialog.Description>
    </AlertDialog.Header>
    <div class="space-y-2 text-sm" aria-live="polite">
      {#if check}
        {#each redeployNotes(instance.source, check) as note (note)}
          <p>{note}</p>
        {/each}
      {:else if !problem}
        <p class="text-muted-foreground">Checking the server…</p>
      {/if}
      {#if problem}
        <p class="text-destructive">{problem}</p>
      {/if}
    </div>
    <AlertDialog.Footer>
      <AlertDialog.Cancel>Cancel</AlertDialog.Cancel>
      <Button onclick={confirm} disabled={busy || !check}>Redeploy</Button>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
