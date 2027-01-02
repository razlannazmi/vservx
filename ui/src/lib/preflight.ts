/** The checks before an instance starts: loading them, and what they mean for the button that starts it. */

import { ACTION_LABELS } from "$lib/actions";
import {
  api,
  errorMessage,
  type PreflightCheckRead,
  type PreflightKind,
  type PreflightResult,
} from "$lib/api/client";
import type { InstanceRef } from "$lib/watch";

/** The actions that start an instance. */
export type CheckedAction = "start" | "restart" | "redeploy";

/**
 * What came of asking for the checks:
 * - `refusal`: the action isn't possible now, in the server's words.
 * - `failed`: no check could be made.
 */
export type Preflight = { checks: PreflightCheckRead[] } | { refusal: string } | { failed: true };

export const CHECK_NAMES: Record<PreflightKind, string> = { port: "Port", gpu_memory: "GPU memory", model: "Model" };

export const RESULT_WORDS: Record<PreflightResult, string> = {
  passed: "Passed",
  warning: "Warning",
  not_checked: "Not checked",
};

export async function loadPreflight(
  workspaceId: number,
  serverId: number,
  instance: InstanceRef,
  action: CheckedAction,
): Promise<Preflight> {
  try {
    const { data, error, response } = await api.GET(
      "/api/workspaces/{workspace_id}/servers/{server_id}/instances/{name}/preflight",
      {
        params: {
          path: { workspace_id: workspaceId, server_id: serverId, name: instance.name },
          query: { source: instance.source, action },
        },
      },
    );
    if (data) return { checks: data };
    if (response.status === 404 || response.status === 409) {
      return { refusal: errorMessage(error, `Unable to ${ACTION_LABELS[action].toLowerCase()} the instance`) };
    }
  } catch {
    // No answer from vservx.
  }
  return { failed: true };
}

function warns(found: Preflight | null): boolean {
  return found !== null && "checks" in found && found.checks.some((check) => check.result === "warning");
}

/** "Restart", or "Restart anyway" once a check warns. */
export function confirmLabel(action: CheckedAction, found: Preflight | null): string {
  return warns(found) ? `${ACTION_LABELS[action]} anyway` : ACTION_LABELS[action];
}

/** What pressing Start does next: start at once, ask first, or show why it's refused. */
export function startVerdict(found: Preflight): "start" | "ask" | "refuse" {
  if ("refusal" in found) return "refuse";
  return "failed" in found || warns(found) ? "ask" : "start";
}
