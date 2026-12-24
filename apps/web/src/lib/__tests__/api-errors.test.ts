import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, isNetworkError, isNotFound, SESSION_EXPIRED_EVENT } from "@/lib/api";

const answer = (status: number, body: string) =>
  vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status })));
const failure = (p: Promise<unknown>) => p.then(() => null, (e: ApiError) => e);

afterEach(() => vi.unstubAllGlobals());

describe("API errors", () => {
  it("tells an unreachable server apart from an answer", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch"); }));
    const err = await failure(api.leaderboard());
    expect(isNetworkError(err)).toBe(true);
    expect(isNotFound(err)).toBe(false);
    expect(err!.message).toContain("connection");
  });

  it("never shows a proxy's error page or a bare status", async () => {
    answer(502, "<html>Bad gateway</html>");
    expect((await failure(api.leaderboard()))!.message).toContain("Try again");
    answer(429, "");
    expect((await failure(api.leaderboard()))!.message).toContain("Too many requests");
  });

  it("keeps the API's own message", async () => {
    answer(404, JSON.stringify({ error: "Market not found." }));
    const err = await failure(api.market("nope"));
    expect(isNotFound(err)).toBe(true);
    expect(err!.message).toBe("Market not found.");
  });

  it("announces an expired session, but not a wrong password", async () => {
    const bus = new EventTarget();
    vi.stubGlobal("window", bus);
    const heard = vi.fn();
    bus.addEventListener(SESSION_EXPIRED_EVENT, heard);
    answer(401, JSON.stringify({ error: "Invalid email or password." }));
    await failure(api.login({}));
    expect(heard).not.toHaveBeenCalled();
    await failure(api.portfolio());
    expect(heard).toHaveBeenCalledTimes(1);
  });
});
