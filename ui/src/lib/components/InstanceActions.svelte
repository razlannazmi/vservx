<script lang="ts">
  import EllipsisIcon from "@lucide/svelte/icons/ellipsis";
  import { onDestroy, untrack } from "svelte";
  import { toast } from "svelte-sonner";
  import { ACTION_LABELS, confirmation } from "$lib/actions";
  import { api, errorMessage, type InstanceAction, type WatchedInstanceRead } from "$lib/api/client";
  import ConfirmDialog from "$lib/components/ConfirmDialog.svelte";
  import PreflightChecks from "$lib/components/PreflightChecks.svelte";
  import RedeployDialog from "$lib/components/RedeployDialog.svelte";
  import { Button, buttonVariants } from "$lib/components/ui/button/index.js";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu/index.js";
  import { confirmLabel, loadPreflight, startVerdict, type Preflight } from "$lib/preflight";
  import { instanceKey } from "$lib/watch";

  // The buttons of one instance: what it offers now, for operators.
  // - Every action but Start asks first, naming the instance and what's cut off.
  // - Start is checked first, and asks only when a check warns or none could be made.
  // - Restart shows its checks in its question, and doesn't wait for them.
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

  // The instance and its server as they were on screen when a button was pressed. Props follow the page, which may
  // show another server before the checks answer, with an instance of the same name.
  type Target = { workspaceId: number; serverId: number; serverName: string; instance: WatchedInstanceRead };

  type Asking = Target & {
    action: InstanceAction;
    title: string;
    message: string;
    confirmLabel: string;
  };

  const BUTTONS: InstanceAction[] = ["start", "restart", "stop"];
  const MENU: InstanceAction[] = ["kill", "redeploy"];

  let shown = $state.raw<InstanceAction[]>([]);
  let asking = $state.raw<Asking | null>(null);
  let confirming = $state(false);
  let sending = $state(false);
  let checking = $state(false);
  let found = $state.raw<Preflight | null>(null);
  // Counts the questions: checks made for an earlier one are dropped.
  let question = 0;
  let left = false;
  onDestroy(() => (left = true));

  $effect(() => {
    const offered = instance.actions;
    if (running && offered.length === 0) return;
    untrack(() => (shown = offered));
  });

  const buttons = $derived(BUTTONS.filter((action) => shown.includes(action)));
  const menu = $derived(MENU.filter((action) => shown.includes(action)));
  const noRedeploy = $derived(shown.includes("redeploy") ? null : instance.redeploy_message);
  const off = $derived(running || sending || checking);

  function press(action: InstanceAction) {
    const target = { workspaceId, serverId, serverName, instance };
    if (action === "start") {
      void start(target);
      return;
    }
    ask(action, target);
    if (action === "restart") void check(target);
  }

  function ask(action: InstanceAction, target: Target) {
    question += 1;
    found = null;
    asking = { ...target, action, ...confirmation(action, target.instance, target.serverName) };
    confirming = true;
  }

  async function check(target: Target) {
    const mine = question;
    const checks = await loadPreflight(target.workspaceId, target.serverId, target.instance, "restart");
    if (mine === question) found = checks;
  }

  async function start(target: Target) {
    checking = true;
    const checks = await loadPreflight(target.workspaceId, target.serverId, target.instance, "start");
    checking = false;
    const verdict = startVerdict(checks);
    if (verdict === "start") {
      await send("start", target);
    } else if ("refusal" in checks) {
      toast.error(checks.refusal);
    } else if (left || serverId !== target.serverId || instanceKey(instance) !== instanceKey(target.instance)) {
      // Whoever pressed it is looking at something else by now.
      const reason = "failed" in checks ? "vservx was unable to check the server." : "Its checks found a problem.";
      toast.error(`${target.instance.name} was not started. ${reason}`);
    } else {
      ask("start", target);
      found = checks;
    }
  }

  // A refusal is shown and the question closes: it was about an instance that has changed since.
  async function send(action: InstanceAction, target: Target) {
    const refusal = await post(action, target);
    if (refusal) toast.error(refusal);
  }

  // Redeploy's own dialog stays open with the refusal.
  async function redeploy(target: Target, fingerprint: string | null) {
    const refusal = await post("redeploy", target, fingerprint);
    if (refusal) throw new Error(refusal);
  }

  /** Start the action. Returns why it was refused; null once it's running. */
  async function post(
    action: InstanceAction,
    target: Target,
    fingerprint: string | null = null,
  ): Promise<string | null> {
    sending = true;
    try {
      const { error } = await api.POST(
        "/api/workspaces/{workspace_id}/servers/{server_id}/instances/{name}/{action}",
        {
          params: {
            path: {
              workspace_id: target.workspaceId,
              server_id: target.serverId,
              name: target.instance.name,
              action,
            },
            query: { source: target.instance.source },
          },
          body: { container_id: target.instance.container_id, fingerprint },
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
      <Button size="sm" variant="outline" disabled={off} onclick={() => press(action)}>
        {action === "start" && checking ? "Checking…" : ACTION_LABELS[action]}
      </Button>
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
  {@const asked = asking}
  {#if asked.action === "redeploy"}
    <RedeployDialog
      bind:open={confirming}
      workspaceId={asked.workspaceId}
      serverId={asked.serverId}
      instance={asked.instance}
      title={asked.title}
      message={asked.message}
      onConfirm={(fingerprint) => redeploy(asked, fingerprint)}
    />
  {:else if asked.action === "start" || asked.action === "restart"}
    <ConfirmDialog
      bind:open={confirming}
      title={asked.title}
      message={asked.message}
      confirmLabel={asked.action === "start" ? "Start anyway" : confirmLabel("restart", found)}
      onConfirm={() => send(asked.action, asked)}
    >
      <PreflightChecks {found} />
    </ConfirmDialog>
  {:else}
    <ConfirmDialog
      bind:open={confirming}
      title={asked.title}
      message={asked.message}
      confirmLabel={asked.confirmLabel}
      onConfirm={() => send(asked.action, asked)}
    />
  {/if}
{/if}
