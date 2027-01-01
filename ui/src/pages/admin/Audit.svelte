<script lang="ts">
  import { api } from "$lib/api/client";
  import { AUDIT_ACTIONS, type AuditFilter } from "$lib/audit";
  import AuditTrail from "$lib/components/AuditTrail.svelte";

  const read = (query: AuditFilter) => api.GET("/api/admin/audit", { params: { query } });
</script>

<div class="flex-1 overflow-y-auto p-4 md:p-6">
  <div class="mx-auto max-w-6xl space-y-6">
    <header class="space-y-1.5">
      <h1 class="text-xl font-semibold tracking-tight">Audit</h1>
      <p class="text-sm text-muted-foreground">
        Actions taken across vservx: sign-ins, accounts, workspaces, servers, saved keys and thresholds.
      </p>
    </header>
    <AuditTrail {read} actions={Object.keys(AUDIT_ACTIONS)} showWorkspace />
  </div>
</div>
