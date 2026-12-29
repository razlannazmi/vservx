<script lang="ts">
  import { onMount } from "svelte";
  import { toast } from "svelte-sonner";
  import { api, errorMessage, type DatabaseRead, type StoreState } from "$lib/api/client";
  import { Button } from "$lib/components/ui/button/index.js";
  import { localDateTime } from "$lib/format";
  import { history } from "$lib/history.svelte";

  // SQLite's version and upgrades, then the history store's: whether it's set and answering, its
  // version, and its upgrade with the pg_dump note, since vservx doesn't back the store up.
  let info = $state<DatabaseRead | null>(null);
  let upgrading = $state(false);

  const STATE_WORDS: Record<DatabaseRead["state"], string> = {
    new: "New",
    current: "Up to date",
    upgrade_required: "Upgrade waiting",
    newer_than_app: "From a newer vservx",
  };

  const STORE_WORDS: Record<StoreState, string> = {
    off: "Not set",
    ok: "Connected",
    unreachable: "Unreachable",
    upgrade_required: "Upgrade waiting",
    newer_than_app: "From a newer vservx",
  };

  const store = $derived(history.status);
  const schema = $derived(info?.history ?? null);

  // "3 usage, 1 model logs", or "none".
  function droppedText(dropped: Record<string, number> | null | undefined): string {
    const kinds = Object.entries(dropped ?? {}).filter(([, count]) => count > 0);
    return kinds.length === 0 ? "none" : kinds.map(([kind, count]) => `${count} ${kind.replace("_", " ")}`).join(", ");
  }

  onMount(() => {
    void load();
  });

  async function load() {
    const [{ data }] = await Promise.all([api.GET("/api/database"), history.load()]);
    info = data ?? null;
  }

  async function upgradeStore() {
    upgrading = true;
    const { error } = await api.POST("/api/database/upgrade");
    upgrading = false;
    if (error) toast.error(errorMessage(error, "The upgrade failed"));
    else toast.success("History store upgraded");
    await load();
  }
</script>

<div class="flex-1 overflow-y-auto p-4 md:p-6">
  <div class="mx-auto max-w-3xl space-y-6">
    <header class="space-y-1.5">
      <h1 class="text-xl font-semibold tracking-tight">Database</h1>
      <p class="text-sm text-muted-foreground">Which version of the tables this vservx runs on, and its upgrades.</p>
    </header>

    {#if info}
      <dl class="grid grid-cols-[9rem_minmax(0,1fr)] gap-x-4 gap-y-3 rounded-xl border bg-card p-5 text-sm">
        <dt class="text-muted-foreground">Status</dt>
        <dd>{STATE_WORDS[info.state]}</dd>
        <dt class="text-muted-foreground">Current revision</dt>
        <dd class="font-mono">{info.current_revision ?? "none"}</dd>
        <dt class="text-muted-foreground">Latest available</dt>
        <dd class="font-mono">{info.head_revision}</dd>
        <dt class="text-muted-foreground">Last upgrade</dt>
        <dd>
          {#if info.last_upgrade}
            {localDateTime(info.last_upgrade.upgraded_at)} by {info.last_upgrade.by}
            <span class="font-mono text-muted-foreground">· {info.last_upgrade.from_revision} → {info.last_upgrade.to_revision}</span>
          {:else}
            <span class="text-muted-foreground">none yet</span>
          {/if}
        </dd>
        <dt class="text-muted-foreground">Newest backup</dt>
        <dd>
          {#if info.latest_backup}
            <span class="font-mono break-all">{info.latest_backup.name}</span>
            <span class="text-muted-foreground">· {localDateTime(info.latest_backup.created_at)}</span>
          {:else}
            <span class="text-muted-foreground">none yet</span>
          {/if}
        </dd>
      </dl>
      <p class="text-sm text-muted-foreground">
        A backup is made before every upgrade and kept in the <span class="font-mono">backups</span> folder next to the
        database. vservx never deletes them.
      </p>
    {/if}

    {#if store}
      <section class="space-y-3" aria-labelledby="history-store">
        <h2 id="history-store" class="text-base font-semibold tracking-tight">History store</h2>
        {#if !store.persistent}
          <p class="text-sm text-muted-foreground">
            Set <span class="font-mono">VSERVX_HISTORY_URL</span> to a PostgreSQL database.
          </p>
        {:else}
          <dl class="grid grid-cols-[9rem_minmax(0,1fr)] gap-x-4 gap-y-3 rounded-xl border bg-card p-5 text-sm">
            <dt class="text-muted-foreground">Status</dt>
            <dd>{STORE_WORDS[store.state]}</dd>
            <dt class="text-muted-foreground">Current revision</dt>
            <dd class="font-mono">{schema?.current_revision ?? "none"}</dd>
            <dt class="text-muted-foreground">Latest available</dt>
            <dd class="font-mono">{schema?.head_revision ?? "—"}</dd>
            <dt class="text-muted-foreground">Kept</dt>
            <dd>
              {store.retention_days.raw} days in full, {store.retention_days.minute} days by the minute,
              {store.retention_days.hour} days by the hour
            </dd>
            <dt class="text-muted-foreground">Waiting to write</dt>
            <dd>{store.queued ?? 0} records</dd>
            <dt class="text-muted-foreground">Dropped</dt>
            <dd>{droppedText(store.dropped)}</dd>
            <dt class="text-muted-foreground">Last write</dt>
            <dd>{store.last_write_at ? localDateTime(store.last_write_at) : "none yet"}</dd>
            <dt class="text-muted-foreground">Last error</dt>
            <dd class={store.last_error ? "font-mono text-xs break-all" : "text-muted-foreground"}>{store.last_error ?? "none"}</dd>
          </dl>
          {#if schema?.state === "upgrade_required"}
            <div class="space-y-3 rounded-xl border p-5 text-sm">
              <p>History isn't kept until the store is upgraded. This upgrade:</p>
              <ul class="list-disc space-y-1 pl-5">
                {#each schema.pending as change, index (index)}
                  <li>{change}</li>
                {/each}
              </ul>
              <p class="text-muted-foreground">
                vservx doesn't back up the history store. Back it up with <span class="font-mono">pg_dump</span> before
                upgrading, for example:
                <span class="font-mono break-all">pg_dump -Fc -f vservx-history.dump "$VSERVX_HISTORY_URL"</span>
              </p>
              <Button onclick={upgradeStore} disabled={upgrading}>{upgrading ? "Upgrading…" : "Upgrade history store"}</Button>
            </div>
          {/if}
        {/if}
      </section>
    {/if}
  </div>
</div>
