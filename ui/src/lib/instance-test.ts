/** Words for testing an instance: one tiny request, and what its answer says about the model. */

import type { InstanceTestRead, WatchedInstanceRead } from "$lib/api/client";
import type { Tone } from "$lib/servers";
import { formatNumber, formatSeconds, instanceKey, requestCounts } from "$lib/watch";

type TestLine = { tone: Tone; title: string; times: string | null; detail: string | null };

/**
 * The run a test belongs to: another container, or a later start, is another run.
 * A result shows only while the instance on screen is still in the run it was asked for.
 */
export function testRun(instance: WatchedInstanceRead): string {
  return [instanceKey(instance), instance.container_id, instance.started_at].join("|");
}

/** "first token 0.21 s · finished in 0.48 s". Through curl, only the end is known. */
function times(read: InstanceTestRead, end: string): string {
  const first = read.first_token_seconds === null ? [] : [`first token ${formatSeconds(read.first_token_seconds)}`];
  return [...first, end].join(" · ");
}

function answered(read: InstanceTestRead): string {
  if (read.kind === "embedding") return "This is an embedding model.";
  const text = read.text.trim();
  const wrote = !text ? "The answer was empty." : read.thinking ? `Thinking: "${text}"` : `Answered "${text}".`;
  return read.kind === "completion"
    ? `${wrote} The model accepts completions, not chat messages: ${read.message}`
    : wrote;
}

/** What the page says about a test: a coloured title, its times, and a line below. */
export function testLine(read: InstanceTestRead): TestLine {
  const waited = `${formatNumber(read.seconds)} s`;
  const counts = requestCounts(read);
  // vLLM counts a request some time after it arrives.
  const load = counts ? ` Current load: ${counts}, which may include this test.` : "";
  const nothing = (tone: Tone, cause: string | null) => ({
    tone,
    title: `No answer within ${waited}`,
    times: null,
    detail: [read.message, cause].filter(Boolean).join(" ") || null,
  });
  const failed = (tone: Tone, title: string) => ({
    tone,
    title: read.problem ? `${title}: ${read.problem}` : title,
    times: null,
    detail: read.message,
  });
  switch (read.result) {
    case "working":
      return { tone: "ok", title: "Working", times: times(read, `finished in ${formatSeconds(read.seconds)}`), detail: answered(read) };
    case "slow":
      return {
        tone: "warn",
        title: "Slow",
        times: times(read, `not finished after ${waited}`),
        detail: `${read.thinking ? "Thinking" : "So far"}: "${read.text.trim()}"`,
      };
    case "busy":
      // Every token of a long answer counts as activity, so long answers read as busy.
      return nothing("warn", `The instance is busy with other requests, such as long answers.${load}`);
    case "stuck":
      // A prompt counts only once it's read to the end, so a very long one reads as nothing produced.
      return nothing(
        "bad",
        "The instance produced no output during the test. It may be stuck, or still processing a very long or " +
          `complex prompt.${load} Test again in one minute to confirm.`,
      );
    case "no_answer":
      return nothing("warn", null);
    case "not_working":
      return failed("bad", "Not working");
    case "not_tested":
      return failed("none", "Unable to test");
  }
}
