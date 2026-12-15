import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { throttleTrailing } from "@/lib/throttle";

describe("throttleTrailing", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("runs the first call immediately", () => {
    const fn = vi.fn();
    throttleTrailing(fn, 1000)();
    expect(fn).toHaveBeenCalledTimes(1);
  });

  it("collapses a burst into one trailing run instead of dropping it", () => {
    const fn = vi.fn();
    const t = throttleTrailing(fn, 1000);
    t(); // leading
    vi.advanceTimersByTime(200);
    t();
    t();
    expect(fn).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(799);
    expect(fn).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1);
    expect(fn).toHaveBeenCalledTimes(2); // the burst's last event lands
    vi.advanceTimersByTime(5000);
    expect(fn).toHaveBeenCalledTimes(2);
  });

  it("runs again immediately once the window has passed", () => {
    const fn = vi.fn();
    const t = throttleTrailing(fn, 1000);
    t();
    vi.advanceTimersByTime(1500);
    t();
    expect(fn).toHaveBeenCalledTimes(2);
  });

  it("cancel drops a pending trailing run", () => {
    const fn = vi.fn();
    const t = throttleTrailing(fn, 1000);
    t();
    t();
    t.cancel();
    vi.advanceTimersByTime(2000);
    expect(fn).toHaveBeenCalledTimes(1);
  });
});
