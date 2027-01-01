/** Words for the audit trail: what each action means, and what its detail says. */

// Every action the backend records, as the backend names it (api/history/audit.py's callers).
export const AUDIT_ACTIONS: Record<string, string> = {
  "account.sign_in": "Signed in",
  "account.sign_up": "Signed up",
  "account.password_change": "Changed their password",
  "account.sign_out_everywhere": "Signed out everywhere",
  "admin.approve": "Approved an account",
  "admin.reject": "Rejected a sign-up",
  "admin.role": "Changed an account's role",
  "admin.disable": "Disabled an account",
  "admin.enable": "Enabled an account",
  "admin.set_password": "Set an account's password",
  "admin.signup_switch": "Changed the sign-up setting",
  "admin.workspace_owner": "Changed a workspace's owner",
  "database.upgrade": "Upgraded the database",
  "workspace.create": "Created the workspace",
  "workspace.rename": "Changed the workspace's name or icon",
  "workspace.hand_over": "Transferred the workspace",
  "workspace.delete": "Deleted the workspace",
  "member.add": "Added a member",
  "member.remove": "Removed a member",
  "member.role": "Changed a member's role",
  "server.create": "Added a server",
  "server.edit": "Edited a server",
  "server.delete": "Deleted a server",
  "server.accept_host_key": "Accepted a host key",
  "server.request_lines": "Changed the request lines setting",
  "server.allow_actions": "Changed the actions setting",
  "instance.start": "Started an instance",
  "instance.stop": "Stopped an instance",
  "instance.restart": "Restarted an instance",
  "instance.kill": "Force killed an instance",
  "instance.redeploy": "Redeployed an instance",
  "key.create": "Saved a key",
  "key.replace": "Changed a saved key",
  "key.delete": "Deleted a saved key",
  "threshold.set": "Set a threshold",
  "threshold.clear": "Cleared a threshold",
};

// The actions done inside a workspace: what its owner's Activity page can filter by.
export const WORKSPACE_ACTIONS = Object.keys(AUDIT_ACTIONS).filter((action) =>
  ["workspace.", "member.", "server.", "instance.", "key.", "threshold."].some((area) => action.startsWith(area)),
);

const REASONS: Record<string, string> = {
  account_disabled: "account disabled",
  account_pending: "waiting for approval",
  database_upgrade: "database upgrade pending",
};

export const actionLabel = (action: string) => AUDIT_ACTIONS[action] ?? action;

const onOff = (value: boolean) => (value ? "on" : "off");
const limit = (value: unknown) => (typeof value === "number" ? String(value) : "none");

/** An entry's detail in a few words. Ids are left out: the target already names what was acted on. */
export function detailText(detail: Record<string, unknown>): string {
  const parts: string[] = [];
  if (Array.isArray(detail.fields)) parts.push(detail.fields.join(", "));
  if (typeof detail.role === "string") parts.push(`role ${detail.role}`);
  if (typeof detail.keep === "boolean") parts.push(onOff(detail.keep));
  if (typeof detail.allow === "boolean") parts.push(onOff(detail.allow));
  if (typeof detail.signup_open === "boolean") parts.push(onOff(detail.signup_open));
  if (typeof detail.reason === "string") parts.push(REASONS[detail.reason] ?? detail.reason);
  if (typeof detail.fingerprint === "string") parts.push(detail.fingerprint);
  if (typeof detail.metric === "string") {
    const values = "warning" in detail ? `: warning ${limit(detail.warning)}, critical ${limit(detail.critical)}` : "";
    parts.push(`${detail.metric}${values}`);
  }
  const upgraded = [detail.sqlite === true && "SQLite", detail.history_store === true && "history store"].filter(Boolean);
  if (upgraded.length > 0) parts.push(upgraded.join(" and "));
  return parts.join(" · ");
}

/** What the audit pages ask for: the query of GET /admin/audit and /workspaces/{w}/audit. */
export type AuditFilter = { from?: string; action?: string; user?: number; before?: string };
