import createClient, { type Middleware } from "openapi-fetch";
import type { components, paths } from "./schema";

/** Something every screen needs to react to, whatever request it came from. */
export type ApiSignal = "signed-out" | "database_upgrade_required" | "database_newer_than_app";

type Schemas = components["schemas"];
export type UserRead = Schemas["UserRead"];
export type WorkspaceRead = Schemas["WorkspaceRead"];
export type WorkspaceRole = Schemas["WorkspaceRole"];
export type ServerKind = Schemas["ServerKind"];
export type ServerRead = Schemas["ServerRead"];
export type ServerCreate = Schemas["ServerCreate"];
export type ServerUpdate = Schemas["ServerUpdate"];
export type SavedKeyRead = Schemas["SavedKeyRead"];
export type LastTestRead = Schemas["LastTestRead"];
export type ConnectionTestResult = Schemas["ConnectionTestResult"];
export type HopResult = Schemas["HopResult"];
export type MemberRead = Schemas["MemberRead"];
export type AccountSummary = Schemas["AccountSummary"];
export type AccountRead = Schemas["AccountRead"];
export type AccountUpdate = Schemas["AccountUpdate"];
export type AdminWorkspaceRead = Schemas["AdminWorkspaceRead"];
export type DatabaseRead = Schemas["DatabaseRead"];
export type WatchSummaryRead = Schemas["WatchSummaryRead"];
export type ServerWatchRead = Schemas["ServerWatchRead"];
export type WatchedInstanceRead = Schemas["WatchedInstanceRead"];
export type GpuRead = Schemas["GpuRead"];
export type UsagePointRead = Schemas["UsagePointRead"];
export type InstanceHistoryRead = Schemas["InstanceHistoryRead"];
export type ThresholdMetric = Schemas["ThresholdMetric"];
export type ThresholdRead = Schemas["ThresholdRead"];
export type InstanceThresholdsRead = Schemas["InstanceThresholdsRead"];
export type InstanceState = Schemas["InstanceState"];
export type InstanceSource = Schemas["InstanceSource"];
export type ThisMachineRead = Schemas["ThisMachineRead"];
export type SystemdStatus = Schemas["SystemdStatus"];
export type WatchState = Schemas["WatchState"];
export type DockerStatus = Schemas["DockerStatus"];
export type WorkspaceOverviewRead = Schemas["WorkspaceOverviewRead"];
export type RemovedInstanceRead = Schemas["RemovedInstanceRead"];
export type SnapshotKind = Schemas["SnapshotKind"];
export type DifferenceRead = Schemas["DifferenceRead"];
export type SnapshotEntryRead = Schemas["SnapshotEntryRead"];
export type SnapshotPageRead = Schemas["SnapshotPageRead"];
export type SnapshotDetailRead = Schemas["SnapshotDetailRead"];
export type SnapshotCompareRead = Schemas["SnapshotCompareRead"];
export type CheckKeyRead = Schemas["CheckKeyRead"];
export type HistoryStatusRead = Schemas["HistoryStatusRead"];
export type HistoryDatabaseRead = Schemas["HistoryDatabaseRead"];
export type StoreState = Schemas["StoreState"];
export type GpuHistoryRead = Schemas["GpuHistoryRead"];
export type GpuSeriesRead = Schemas["GpuSeriesRead"];
export type GpuPointRead = Schemas["GpuPointRead"];
export type StateChangeRead = Schemas["StateChangeRead"];
export type LogPageRead = Schemas["LogPageRead"];
export type LogLineRead = Schemas["LogLineRead"];
export type AuditEntryRead = Schemas["AuditEntryRead"];
export type AuditPageRead = Schemas["AuditPageRead"];
export type AppLogEntryRead = Schemas["AppLogEntryRead"];
export type AppLogPageRead = Schemas["AppLogPageRead"];
export type ActionRead = Schemas["ActionRead"];
export type ActionsOff = Schemas["ActionsOff"];
export type InstanceAction = Schemas["InstanceAction"];
export type RedeployCheckRead = Schemas["RedeployCheckRead"];
export type PreflightCheckRead = Schemas["PreflightCheckRead"];
export type PreflightKind = Schemas["PreflightKind"];
export type PreflightResult = Schemas["PreflightResult"];
export type InstanceTestRead = Schemas["InstanceTestRead"];

const listeners = new Set<(signal: ApiSignal) => void>();

export function onApiSignal(listener: (signal: ApiSignal) => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

// On these a 401 answers the form ("wrong password"); it doesn't mean the session ended.
const FORM_401_PATHS = new Set(["/api/auth/login", "/api/auth/me/password"]);
const DATABASE_CODES = new Set<string>(["database_upgrade_required", "database_newer_than_app"]);

/** What a response means for the app as a whole, beyond the request that got it. */
export async function classifyResponse(response: Response, url: string = response.url): Promise<ApiSignal | null> {
  if (response.status === 401) {
    return FORM_401_PATHS.has(new URL(url, "http://localhost").pathname) ? null : "signed-out";
  }
  if (response.status === 503) {
    try {
      // A clone, so the caller can still read the body.
      const body: unknown = await response.clone().json();
      const code = (body as { code?: unknown } | null)?.code;
      if (typeof code === "string" && DATABASE_CODES.has(code)) return code as ApiSignal;
    } catch {
      // Not JSON: some other 503.
    }
  }
  return null;
}

const signals: Middleware = {
  onRequest({ request }) {
    // The backend refuses cookie-authenticated writes without it (cross-site request forgery).
    request.headers.set("X-Vservx", "1");
    return request;
  },
  async onResponse({ request, response }) {
    const signal = await classifyResponse(response, request.url);
    if (signal) for (const listener of listeners) listener(signal);
    return response;
  },
};

/** The typed API client. Same origin: the session cookie goes along by itself. */
export const api = createClient<paths>({ baseUrl: "" });
api.use(signals);

/** The words to show for a failed request: FastAPI's detail, or the first validation message. */
export function errorMessage(error: unknown, fallback = "An unexpected error occurred"): string {
  const detail = (error as { detail?: unknown } | null | undefined)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && typeof detail[0]?.msg === "string") return detail[0].msg;
  return fallback;
}
