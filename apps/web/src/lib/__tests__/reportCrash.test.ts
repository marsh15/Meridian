import { describe, expect, it, vi } from "vitest";
import { crashReport, reportCrash } from "../reportCrash";

describe("crash reports", () => {
  it("say what kind of page broke, never which one", () => {
    const secret = new TypeError("Sam's position in will-x-happen is undefined");
    expect(crashReport("/market/will-x-happen", secret)).toEqual({ page: "market", error: "TypeError" });
    expect(crashReport("/u/Sam", secret)).toEqual({ page: "u", error: "TypeError" });
    expect(crashReport("/", secret).page).toBe("home");
    expect(crashReport("/how-it-works", secret).page).toBe("other");
  });

  it("replace a name that could carry data", () => {
    const e = new Error("x");
    e.name = "Error: sam@example.com";
    expect(crashReport("/", e).error).toBe("Error");
  });

  it("never throw", () => {
    vi.stubGlobal("fetch", () => { throw new Error("blocked"); });
    expect(() => reportCrash(new Error("x"))).not.toThrow();
    vi.unstubAllGlobals();
  });
});
