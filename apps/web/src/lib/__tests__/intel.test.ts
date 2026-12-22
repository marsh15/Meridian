import { describe, expect, it } from "vitest";
import { ApiError } from "@/lib/api";
import { canRetry, intelErrorMessage, splitCitations } from "@/lib/intel";

describe("splitCitations", () => {
  const known = new Set([1, 2]);
  it("turns known numbers into citations and drops the rest", () => {
    expect(splitCitations("Fell [1, 2]. Then rose [9].", known)).toEqual([
      "Fell", 1, 2, ". Then rose", ".",
    ]);
  });
  it("leaves ordinary text alone", () => {
    expect(splitCitations("See [note], up 5%", known)).toEqual(["See [note], up 5%"]);
  });
});

describe("AI errors", () => {
  it("offers a retry only when asking again can help", () => {
    for (const s of [500, 502, 503, 504]) expect(canRetry(new ApiError(s, "x"))).toBe(true);
    for (const s of [401, 409, 429]) expect(canRetry(new ApiError(s, "x"))).toBe(false);
    expect(canRetry(new TypeError("fetch failed"))).toBe(true);
  });
  it("never shows configuration names or bare proxy failures", () => {
    const off = "Intelligence layer not configured — set LLM_BASE_URL.";
    expect(intelErrorMessage(new ApiError(503, off))).not.toContain("LLM_BASE_URL");
    expect(intelErrorMessage(new ApiError(500, "Request failed"))).toContain("Try again");
    expect(intelErrorMessage(new ApiError(504, "The AI took too long to answer. Try again."))).toBe(
      "The AI took too long to answer. Try again.",
    );
  });
});
