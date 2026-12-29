<script lang="ts">
  import { api } from "$lib/api/client";
  import { WORKSPACE_ACTIONS, type AuditFilter } from "$lib/audit";
  import AuditTrail from "$lib/components/AuditTrail.svelte";
  import type { Workspace } from "$lib/workspaces.svelte";

  // The workspace's own audit, for its owner.
  let { workspace }: { workspace: Workspace } = $props();

  const read = (query: AuditFilter) =>
    api.GET("/api/workspaces/{workspace_id}/audit", { params: { path: { workspace_id: workspace.id }, query } });
</script>

<div class="flex-1 overflow-y-auto p-4 md:p-6">
  <div class="mx-auto max-w-5xl space-y-6">
    <header class="space-y-1.5">
      <h1 class="text-xl font-semibold tracking-tight">Activity</h1>
      <p class="text-sm text-muted-foreground">
        Who changed what in {workspace.name}: members, servers, saved keys and thresholds.
      </p>
    </header>
    <AuditTrail {read} actions={WORKSPACE_ACTIONS} showWorkspace={false} />
  </div>
</div>
