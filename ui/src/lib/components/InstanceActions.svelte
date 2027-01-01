<script lang="ts">
  import EllipsisIcon from "@lucide/svelte/icons/ellipsis";
  import { untrack } from "svelte";
  import { toast } from "svelte-sonner";
  import { ACTION_LABELS, confirmation } from "$lib/actions";
  import { api, errorMessage, type InstanceAction, type WatchedInstanceRead } from "$lib/api/client";
  import ConfirmDialog from "$lib/components/ConfirmDialog.svelte";
  import RedeployDialog from "$lib/components/RedeployDialog.svelte";
  import { Button, buttonVariants } from "$lib/components/ui/button/index.js";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu/index.js";

  // The buttons of one instance: what it offers now, for operators.
  // - Every action but Start asks first, naming the instance and what's cut off.
  // - A container that can't be redeployed says why in the menu.
  // - While one runs the instance offers none: the buttons it had stay, switched off.
  // - `onacted` reads the watch again, which shows the action running.
  let {
    workspaceId,
    serverId,
    serverName,
    instance,
    running,
    onacted,
  }: {
    workspaceId: number;
    serverId: number;
    serverName: string;
    instance: WatchedInstanceRead;
    running: boolean;
    onacted: () => Promise<void>;
  } = $props();

  // Asked about as it was on screen when the button was pressed, whatever the polls bring meanwhile.
  type Asking = { action: InstanceAction; container: string; title: string; message: string; confirmLabel: string };

  const BUTTONS: InstanceAction[] = ["start", "restart", "stop"];
  const MENU: InstanceAction[] = ["kill", "redeploy"];

  let shown = $state.raw<InstanceAction[]>([]);
  let asking = $state.raw<Asking | null>(null);
  let confirming = $state(false);
  let sending = $state(false);

  $effect(() => {
    const offered = instance.actions;
    if (running && offered.length === 0) return;
    untrack(() => (shown = offered));
  });

  const buttons = $derived(BUTTONS.filter((action) => shown.includes(action)));
  const menu = $derived(MENU.filter((action) => shown.includes(action)));
  const noRedeploy = $derived(shown.includes("redeploy") ? null : instance.redeploy_message);
  const off = $derived(running || sending);

  function press(action: InstanceAction) {
    if (action === "start") {
      void send(action, instance.container_id);
      return;
    }
    asking = { action, container: instance.container_id, ...confirmation(action, instance, serverName) };
    confirming = true;
  }

  // A refusal is shown and the question closes: it was about an instance that has changed since.
  async function send(action: InstanceAction, container: string) {
    const refusal = await post(action, container);
    if (refusal) toast.error(refusal);
  }

  // Redeploy's own dialog stays open with the refusal.
  async function redeploy(container: string, fingerprint: string | null) {
    const refusal = await post("redeploy", container, fingerprint);
    if (refusal) throw new Error(refusal);
  }

  /** Start the action. Returns why it was refused; null once it's running. */
  async function post(
    action: InstanceAction,
    container: string,
    fingerprint: string | null = null,
  ): Promise<string | null> {
    sending = true;
    try {
      const { error } = await api.POST(
        "/api/workspaces/{workspace_id}/servers/{server_id}/instances/{name}/{action}",
        {
          params: {
            path: { workspace_id: workspaceId, server_id: serverId, name: instance.name, action },
            query: { source: instance.source },
          },
          body: { container_id: container, fingerprint },
        },
      );
      await onacted();
      return error ? errorMessage(error, `Unable to ${ACTION_LABELS[action].toLowerCase()} the instance`) : null;
    } catch {
      // No answer: the request may have arrived all the same.
      return "Unable to reach vservx. Check the instance's state before trying again.";
    } finally {
      sending = false;
    }
  }
</script>

{#if shown.length > 0}
  <div class="flex shrink-0 gap-2" role="group" aria-label="Actions">
    {#each buttons as action (action)}
      <Button size="sm" variant="outline" disabled={off} onclick={() => press(action)}>{ACTION_LABELS[action]}</Button>
    {/each}
    {#if menu.length > 0 || noRedeploy}
      <DropdownMenu.Root>
        <DropdownMenu.Trigger
          class={buttonVariants({ variant: "outline", size: "icon-sm" })}
          disabled={off}
          aria-label="More actions"
        >
          <EllipsisIcon />
        </DropdownMenu.Trigger>
        <DropdownMenu.Content align="end">
          {#each menu as action (action)}
            <DropdownMenu.Item onSelect={() => press(action)}>{ACTION_LABELS[action]}…</DropdownMenu.Item>
          {/each}
          {#if noRedeploy}
            <DropdownMenu.Item
              disabled
              class="max-w-64 flex-col items-start gap-0 text-muted-foreground data-disabled:opacity-100"
            >
              {ACTION_LABELS.redeploy}
              <span class="text-xs">{noRedeploy}</span>
            </DropdownMenu.Item>
          {/if}
        </DropdownMenu.Content>
      </DropdownMenu.Root>
    {/if}
  </div>
{/if}

{#if asking}
  {@const question = asking}
  {#if question.action === "redeploy"}
    <RedeployDialog
      bind:open={confirming}
      {workspaceId}
      {serverId}
      {instance}
      title={question.title}
      message={question.message}
      onConfirm={(fingerprint) => redeploy(question.container, fingerprint)}
    />
  {:else}
    <ConfirmDialog
      bind:open={confirming}
      title={question.title}
      message={question.message}
      confirmLabel={question.confirmLabel}
      onConfirm={() => send(question.action, question.container)}
    />
  {/if}
{/if}
