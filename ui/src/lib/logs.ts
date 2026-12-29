// vLLM output levels, lowest first, as the backend's LOG_LEVELS.
export const LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] as const;
export type LogLevel = (typeof LOG_LEVELS)[number];

// How far either side of a chart marker the Logs view opens.
export const MARKER_WINDOW_MS = 5 * 60_000;
// How often the Logs view reads again while it follows a live window.
export const FOLLOW_MS = 5_000;

function rank(level: string | null): number {
  const found = LOG_LEVELS.indexOf((level ?? "INFO") as LogLevel);
  return found < 0 ? LOG_LEVELS.indexOf("INFO") : found;
}

// Whether a line at `level` is shown with `minimum` picked:
// - a null minimum keeps everything
// - a line without a level counts as INFO
export function atLeast(level: string | null, minimum: string | null): boolean {
  return minimum === null || rank(level) >= rank(minimum);
}

// The colour a level is shown in: errors and warnings stand out, everything else stays quiet.
export function levelTone(level: string | null): string {
  if (level === "ERROR" || level === "CRITICAL") return "text-status-bad";
  if (level === "WARNING") return "text-status-warn";
  return "text-muted-foreground";
}
