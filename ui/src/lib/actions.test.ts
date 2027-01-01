import { expect, test } from "vitest";
import { actionLine, confirmation, offNotice, redeployNotes, unsetWarning } from "$lib/actions";
import type { ActionRead, RedeployCheckRead, WatchedInstanceRead } from "$lib/api/client";
import { clockTime } from "$lib/format";

const at = (minutes: number) => new Date(Date.UTC(2026, 11, 30, 14, minutes)).toISOString();
const now = new Date(at(10));
const stop = {
  source: "docker",
  name: "v",
  action: "stop",
  by: "Razlan",
  started_at: at(9),
  ended_at: null,
  result: "running",
  message: null,
} as ActionRead;
const ready = {
  name: "v",
  source: "docker",
  state: "ready",
  model: "org/M",
  started_at: at(0),
  usage: { running: 12, waiting: 3 },
} as WatchedInstanceRead;

test("actionLine says what's running, what ended it, and what failed", () => {
  expect(actionLine(stop, ready, now)?.text).toBe("Stopping… · started by Razlan 1 min ago");
  const ok = { ...stop, result: "ok", ended_at: at(9) } as ActionRead;
  expect(actionLine(ok, { ...ready, state: "stopped" }, now)?.text).toBe(`Stopped by Razlan at ${clockTime(at(9))}`);
  expect(actionLine(ok, ready, now)).toBeNull();
  // Started and stopped again since, by someone else.
  expect(actionLine(ok, { ...ready, state: "stopped", started_at: at(10) }, now)).toBeNull();
  const failed = { ...ok, result: "failed" } as ActionRead;
  expect(actionLine(failed, ready, now)?.text).toBe(`Stop failed at ${clockTime(at(9))} (Razlan)`);
  // Started since, so the failure is old news; with the container gone, it stays.
  expect(actionLine(failed, { ...ready, started_at: at(10) }, now)).toBeNull();
  expect(actionLine(failed, null, now)).not.toBeNull();
});

test("confirmation names the instance, model, server and what's interrupted", () => {
  expect(confirmation("restart", ready, "gpu-7")).toEqual({
    title: "Restart v?",
    message: "org/M on gpu-7. 12 requests running and 3 waiting will be interrupted.",
    confirmLabel: "Restart",
  });
  expect(confirmation("restart", { ...ready, usage: null }, "gpu-7").message).toBe("org/M on gpu-7.");
  expect(confirmation("stop", { ...ready, usage: null }, "gpu-7").message).toBe(
    "org/M on gpu-7. It remains stopped until it is started again.",
  );
});

test("offNotice says who can turn actions on", () => {
  expect(offNotice("not_allowed", { kind: "ssh" }, true)).toBe("Actions are disabled for this server.");
  expect(offNotice("not_allowed", { kind: "ssh" }, false)).toBe(
    "Actions are disabled for this server. The workspace's owner can enable them.",
  );
  expect(offNotice("not_allowed", { kind: "this_machine" }, false)).toBe(
    "Actions are disabled for this server. An app admin can enable them.",
  );
  expect(offNotice("not_connected", { kind: "ssh" }, true)).toBeNull();
  expect(offNotice(null, { kind: "ssh" }, true)).toBeNull();
});

test("redeployNotes says whether the unit file changed, and what else is read again", () => {
  const check = (unit_changed: boolean | null) => ({ unit_changed }) as RedeployCheckRead;
  expect(redeployNotes("systemd", check(true), true)[0]).toBe("Its unit file changed since systemd loaded it.");
  expect(redeployNotes("systemd", check(false), true)[0]).toContain("has not changed");
  expect(redeployNotes("systemd", check(null), true)[0]).toContain("does not report");
  expect(redeployNotes("systemd", check(true), true)[1]).toContain("every unit file on the server");
  expect(redeployNotes("systemd-user", check(true), true)[1]).toContain("every user unit file");
});

test("redeployNotes says what else a compose redeploy replaces, and when its logs go", () => {
  const check = { others: ["llm-web-2", "llm-web-3"], unset: ["HF_TOKEN"] } as RedeployCheckRead;
  const others = "Also replaced or removed, as part of the same service: llm-web-2, llm-web-3.";
  expect(redeployNotes("docker", check, true)).toEqual([others]);
  expect(redeployNotes("docker", check, false)).toEqual([others, "Its current logs will be deleted."]);
  expect(redeployNotes("docker", { ...check, others: [] }, true)).toEqual([]);
  expect(unsetWarning(check)).toContain("empty in the new container: HF_TOKEN.");
  expect(unsetWarning({ ...check, unset: [] })).toBeNull();
});
