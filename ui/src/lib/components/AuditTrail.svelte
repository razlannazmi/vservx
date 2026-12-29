<script lang="ts">
  import { untrack } from "svelte";
  import { errorMessage, type AccountSummary, type AuditEntryRead, type AuditPageRead } from "$lib/api/client";
  import { actionLabel, detailText, type AuditFilter } from "$lib/audit";
  import AccountSearch from "$lib/components/AccountSearch.svelte";
  import StoreRequired from "$lib/components/StoreRequired.svelte";
  import { Button } from "$lib/components/ui/button/index.js";
  import * as Select from "$lib/components/ui/select/index.js";
  import { localDateTime } from "$lib/format";
  import { SINCE_OPTIONS, sinceFrom, type Since } from "$lib/history.svelte";

  // Audit entries, newest first, filtered by action, account and how far back. "Load older" adds the
  // page after. The admin page reads every entry; a workspace's Activity page reads its own.
  let {
    read,
    actions,
    showWorkspace,
  }: {
    read: (query: AuditFilter) => Promise<{ data?: AuditPageRead; error?: unknown; response: Response }>;
    actions: string[];
    showWorkspace: boolean;
  } = $props();

  const ALL = "all";

  let entries = $state.raw<AuditEntryRead[]>([]);
  let nextBefore = $state<string | null>(null);
  let loading = $state(false);
  let failure = $state<string | null>(null);
  let missing = $state(false);
  let action = $state<string | null>(null);
  let since = $state<Since>("all");
  let account = $state<AccountSummary | null>(null);
  // Only the newest request is applied: an older answer arriving late is dropped.
  let asked = 0;

  // Asking for something else starts again from the newest page.
  $effect(() => {
    void action;
    void since;
    void account;
    untrack(() => {
      entries = [];
      nextBefore = null;
      void load(null);
    });
  });

  async function load(before: string | null) {
    const mine = ++asked;
    const from = sinceFrom(since);
    loading = true;
    const { data, error, response } = await read({
      ...(from ? { from } : {}),
      ...(action ? { action } : {}),
      ...(account ? { user: account.id } : {}),
      ...(before ? { before } : {}),
    });
    if (mine !== asked) return;
    loading = false;
    missing = response.status === 409;
    if (missing) return;
    if (error || !data) {
      failure = errorMessage(error, "Couldn't read the audit trail");
      return;
    }
    failure = null;
    nextBefore = data.next_before;
    entries = before ? [...entries, ...data.entries] : data.entries;
  }

  const RESULTS: Record<string, { label: string; tone: string }> = {
    ok: { label: "OK", tone: "text-muted-foreground" },
    failed: { label: "Failed", tone: "text-status-bad" },
    blocked: { label: "Blocked", tone: "text-status-warn" },
  };

  const result = (value: string) => RESULTS[value] ?? { label: value, tone: "text-muted-foreground" };

  function workspaceName(entry: AuditEntryRead): string {
    if (entry.workspace_name) return entry.workspace_name;
    return entry.workspace_uid ? "Deleted workspace" : "—";
  }
</script>

{#if missing}
  <StoreRequired what="an audit trail" />
{:else}
  <div class="space-y-4">
    <div class="flex flex-wrap items-start gap-2">
      <Select.Root type="single" bind:value={() => action ?? ALL, (value) => (action = value === ALL ? null : value)}>
        <Select.Trigger class="w-64" aria-label="Action">{action ? actionLabel(action) : "All actions"}</Select.Trigger>
        <Select.Content>
          <Select.Item value={ALL} label="All actions" />
          {#each actions as each (each)}
            <Select.Item value={each} label={actionLabel(each)} />
          {/each}
        </Select.Content>
      </Select.Root>
      <Select.Root type="single" bind:value={() => since, (value) => (since = value as Since)}>
        <Select.Trigger class="w-44" aria-label="How far back">
          {SINCE_OPTIONS.find((option) => option.value === since)?.label}
        </Select.Trigger>
        <Select.Content>
          {#each SINCE_OPTIONS as option (option.value)}
            <Select.Item value={option.value} label={option.label} />
          {/each}
        </Select.Content>
      </Select.Root>
      <div class="w-72 max-w-full space-y-1">
        <label for="audit-account" class="sr-only">Done by</label>
        <AccountSearch id="audit-account" bind:chosen={account} />
      </div>
      <span class="ml-auto self-center text-xs text-muted-foreground" aria-live="polite">{loading ? "Loading…" : ""}</span>
    </div>

    {#if failure}
      <p role="alert" class="rounded-lg border px-3 py-2 text-sm">{failure}</p>
    {/if}

    {#if entries.length === 0}
      <p class="rounded-xl border px-5 py-8 text-center text-sm text-muted-foreground">
        {loading ? "Loading…" : "Nothing recorded for these filters"}
      </p>
    {:else}
      <div class="overflow-x-auto rounded-xl border">
        <table class="w-full text-left text-sm">
          <thead class="border-b text-xs text-muted-foreground">
            <tr>
              <th class="px-4 py-2 font-medium">When</th>
              <th class="px-4 py-2 font-medium">Who</th>
              <th class="px-4 py-2 font-medium">What</th>
              <th class="px-4 py-2 font-medium">Result</th>
              {#if showWorkspace}<th class="px-4 py-2 font-medium">Workspace</th>{/if}
              <th class="px-4 py-2 font-medium">From</th>
            </tr>
          </thead>
          <tbody>
            {#each entries as entry, index (index)}
              {@const detail = detailText(entry.detail)}
              <tr class="border-b align-top last:border-b-0">
                <td class="px-4 py-2 whitespace-nowrap tabular-nums">{localDateTime(entry.at)}</td>
                <td class="px-4 py-2">
                  {#if entry.user_name}
                    <p>{entry.user_name}</p>
                    <p class="font-mono text-xs text-muted-foreground">{entry.user_email}</p>
                  {:else}
                    <span class="text-muted-foreground">{entry.target === "unknown account" ? "Unknown account" : "—"}</span>
                  {/if}
                </td>
                <td class="px-4 py-2">
                  <p>{actionLabel(entry.action)}</p>
                  {#if entry.target && entry.target !== "unknown account"}
                    <p class="font-medium break-all">
                      {entry.target}{#if entry.server_name && entry.server_name !== entry.target}
                        <span class="font-normal text-muted-foreground"> on {entry.server_name}</span>{/if}
                    </p>
                  {/if}
                  {#if detail}<p class="text-xs break-all text-muted-foreground">{detail}</p>{/if}
                </td>
                <td class="px-4 py-2 {result(entry.result).tone}">{result(entry.result).label}</td>
                {#if showWorkspace}<td class="px-4 py-2">{workspaceName(entry)}</td>{/if}
                <td class="px-4 py-2 font-mono text-xs text-muted-foreground">{entry.client_ip ?? ""}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
      {#if nextBefore}
        <Button variant="outline" size="sm" disabled={loading} onclick={() => nextBefore && load(nextBefore)}>
          Load older
        </Button>
      {/if}
    {/if}
  </div>
{/if}
