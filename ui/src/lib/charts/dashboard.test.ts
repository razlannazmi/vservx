import { expect, test } from "vitest";
import { Dashboard } from "$lib/charts/dashboard.svelte";

test("an unpicked range is the in-memory window, even when a store offers more", () => {
  const dashboard = new Dashboard();
  dashboard.historyMinutes = 45;
  dashboard.maxMinutes = 129600;
  expect(dashboard.range).toBe(45);
  expect(dashboard.options).toEqual([5, 15, 30, 45, 60, 180, 360, 720, 1440, 10080, 43200, 129600]);
  dashboard.pick(10080);
  expect(dashboard.range).toBe(10080);
});
