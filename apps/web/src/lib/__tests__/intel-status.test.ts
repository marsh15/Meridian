import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";

describe("AI availability", () => {
  afterEach(() => vi.unstubAllGlobals());

  it.each([true, false])("reads the API configuration status (%s)", async (configured) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ llmConfigured: configured }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    )));

    await expect(api.intelStatus()).resolves.toEqual({ llmConfigured: configured });
  });
});
