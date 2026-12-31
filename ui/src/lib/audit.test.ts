import { expect, test } from "vitest";
import { detailText } from "./audit";

test("detailText names fields and settings, never ids", () => {
  expect(detailText({ fields: ["host", "password"] })).toBe("host, password");
  expect(detailText({ account_uid: "u-1", role: "operator" })).toBe("role operator");
  expect(detailText({ keep: false })).toBe("off");
  expect(detailText({ allow: true })).toBe("on");
  expect(detailText({ reason: "account_pending" })).toBe("waiting for approval");
  expect(detailText({ source: "docker", metric: "kv_cache", warning: 80, critical: null })).toBe(
    "kv_cache: warning 80, critical none",
  );
  expect(detailText({ source: "docker", metric: "kv_cache" })).toBe("kv_cache");
  expect(detailText({ sqlite: false, history_store: true })).toBe("history store");
});
