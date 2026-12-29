import { describe, expect, it } from "vitest";
import { atLeast } from "./logs";

describe("logs", () => {
  it("keeps lines at the minimum level or above", () => {
    expect(atLeast("ERROR", "WARNING")).toBe(true);
    expect(atLeast("INFO", "WARNING")).toBe(false);
    expect(atLeast(null, "INFO")).toBe(true);
    expect(atLeast("DEBUG", null)).toBe(true);
  });
});
