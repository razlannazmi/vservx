import { expect, test } from "vitest";
import type { InstanceTestRead, WatchedInstanceRead } from "$lib/api/client";
import { testLine, testRun } from "$lib/instance-test";

const at = (minutes: number) => new Date(Date.UTC(2027, 0, 1, 14, minutes)).toISOString();
const ready = {
  name: "v",
  source: "docker",
  state: "ready",
  container_id: "4ab1",
  started_at: at(0),
  usage: { running: 12, waiting: 3 },
} as WatchedInstanceRead;

function read(fields: Partial<InstanceTestRead>): InstanceTestRead {
  return {
    result: "working",
    at: at(1),
    kind: "chat",
    first_token_seconds: 0.21,
    seconds: 0.48,
    text: "OK",
    thinking: false,
    problem: null,
    message: null,
    running: null,
    waiting: null,
    ...fields,
  };
}

test("testLine says what a working model answered", () => {
  expect(testLine(read({}))).toEqual({
    tone: "ok",
    title: "Working",
    times: "first token 0.21 s · finished in 0.48 s",
    detail: 'Answered "OK".',
  });
  expect(testLine(read({ text: " " })).detail).toBe("The answer was empty.");
  expect(testLine(read({ text: "Okay, the", thinking: true })).detail).toBe('Thinking: "Okay, the"');
  expect(testLine(read({ kind: "completion", text: " Paris", message: "no chat template" })).detail).toBe(
    'Answered "Paris". The model accepts completions, not chat messages: no chat template',
  );
  expect(testLine(read({ kind: "embedding", text: "", first_token_seconds: null }))).toMatchObject({
    times: "finished in 0.48 s",
    detail: "This is an embedding model.",
  });
});

test("testLine tells slow, busy and stuck apart", () => {
  expect(testLine(read({ result: "slow", first_token_seconds: 12, seconds: 30, text: "O" }))).toEqual({
    tone: "warn",
    title: "Slow",
    times: "first token 12.00 s · not finished after 30 s",
    detail: 'So far: "O"',
  });
  const nothing = { first_token_seconds: null, seconds: 29.96, text: "", message: "Accepted." };
  expect(testLine(read({ ...nothing, result: "busy", running: 8, waiting: 3 }))).toEqual({
    tone: "warn",
    title: "No answer within 30 s",
    times: null,
    detail:
      "Accepted. The instance is busy with other requests, such as long answers. " +
      "Current load: 8 requests running and 3 waiting, which may include this test.",
  });
  expect(testLine(read({ ...nothing, result: "stuck", running: 1, waiting: 0 }))).toMatchObject({
    tone: "bad",
    detail:
      "Accepted. The instance produced no output during the test. It may be stuck, or still processing a very long " +
      "or complex prompt. Current load: 1 request running, which may include this test. " +
      "Test again in one minute to confirm.",
  });
  // The metrics hold no counts.
  expect(testLine(read({ ...nothing, message: null, result: "busy" })).detail).toBe(
    "The instance is busy with other requests, such as long answers.",
  );
  expect(testLine(read({ ...nothing, message: null, result: "stuck" })).detail).toBe(
    "The instance produced no output during the test. It may be stuck, or still processing a very long or complex " +
      "prompt. Test again in one minute to confirm.",
  );
  expect(testLine(read({ ...nothing, result: "no_answer" }))).toMatchObject({ tone: "warn", detail: "Accepted." });
  expect(testLine(read({ ...nothing, message: null, result: "no_answer" })).detail).toBeNull();
});

test("testLine says why a model isn't working, or wasn't tested", () => {
  const problem = "HTTP 503 Service Unavailable";
  expect(testLine(read({ result: "not_working", problem, message: "engine died" }))).toEqual({
    tone: "bad",
    title: "Not working: HTTP 503 Service Unavailable",
    times: null,
    detail: "engine died",
  });
  expect(testLine(read({ result: "not_tested", problem: "connection dropped", message: "why" }))).toEqual({
    tone: "none",
    title: "Unable to test: connection dropped",
    times: null,
    detail: "why",
  });
});

test("testRun changes when the instance restarts or is replaced", () => {
  expect(testRun(ready)).toBe(testRun({ ...ready, usage: null }));
  expect(testRun(ready)).not.toBe(testRun({ ...ready, started_at: at(5) }));
  expect(testRun(ready)).not.toBe(testRun({ ...ready, container_id: "other" }));
  expect(testRun(ready)).not.toBe(testRun({ ...ready, name: "other" }));
});
