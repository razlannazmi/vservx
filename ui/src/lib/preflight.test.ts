import { expect, test, vi } from "vitest";
import { api, type PreflightCheckRead } from "$lib/api/client";
import { confirmLabel, loadPreflight, startVerdict } from "$lib/preflight";

const check = (result: string) => ({ kind: "port", result, text: "", details: [] }) as PreflightCheckRead;
const passed = [check("passed"), check("not_checked")];
const warned = [check("passed"), check("warning")];

test("only a warning changes what the button says", () => {
  expect(confirmLabel("restart", null)).toBe("Restart");
  expect(confirmLabel("restart", { checks: passed })).toBe("Restart");
  expect(confirmLabel("redeploy", { checks: warned })).toBe("Redeploy anyway");
  expect(confirmLabel("restart", { failed: true })).toBe("Restart");
});

test("a start goes ahead unless a check warns or none could be made", () => {
  expect(startVerdict({ checks: passed })).toBe("start");
  expect(startVerdict({ checks: warned })).toBe("ask");
  expect(startVerdict({ failed: true })).toBe("ask");
  expect(startVerdict({ refusal: "No." })).toBe("refuse");
});

test("a refusal keeps the server's words, anything else is a failed check", async () => {
  const get = vi.spyOn(api, "GET");
  const answer = (status: number, body: object) =>
    get.mockResolvedValueOnce({ response: new Response(null, { status }), ...body } as never);
  const load = () => loadPreflight(1, 2, { source: "docker", name: "v" }, "start");

  answer(200, { data: passed });
  expect(await load()).toEqual({ checks: passed });
  answer(409, { error: { detail: "Actions are disabled for this server." } });
  expect(await load()).toEqual({ refusal: "Actions are disabled for this server." });
  answer(503, { error: { detail: "vservx was unable to check the server." } });
  expect(await load()).toEqual({ failed: true });
  get.mockRejectedValueOnce(new TypeError("fetch failed"));
  expect(await load()).toEqual({ failed: true });
});
