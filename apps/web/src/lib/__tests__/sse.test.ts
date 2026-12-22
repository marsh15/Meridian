import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { subscribeStream } from "@/lib/sse";
import { matchesQuery } from "@/lib/markets";

class FakeEventSource {
  static CLOSED = 2;
  static all: FakeEventSource[] = [];
  readyState = 1;
  private listeners = new Map<string, ((e: unknown) => void)[]>();
  constructor(public url: string) {
    FakeEventSource.all.push(this);
  }
  addEventListener(type: string, fn: (e: unknown) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn]);
  }
  emit(type: string, e: unknown = {}) {
    for (const fn of this.listeners.get(type) ?? []) fn(e);
  }
  tick(slug: string, seq: number) {
    this.emit("tick", { data: JSON.stringify({ slug, seq }) });
  }
  fail(readyState: number) {
    this.readyState = readyState;
    this.emit("error");
  }
  close() {
    this.readyState = 2;
  }
}

describe("subscribeStream", () => {
  let stop: () => void = () => {};
  beforeEach(() => {
    vi.useFakeTimers();
    FakeEventSource.all = [];
    vi.stubGlobal("EventSource", FakeEventSource);
  });
  afterEach(() => {
    stop();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  function open(url: string) {
    const seen: string[] = [];
    const onStatus = vi.fn();
    const onResync = vi.fn();
    stop = subscribeStream(
      url,
      (e) => {
        const t = JSON.parse(e.data);
        seen.push(`${t.slug}:${t.seq}`);
      },
      { onStatus, onResync },
    );
    FakeEventSource.all[0].emit("open");
    return { seen, onStatus, onResync, es: FakeEventSource.all[0] };
  }

  it("drops ticks older than the last one for that market", () => {
    const { seen, es } = open("/order");
    es.tick("a", 5);
    es.tick("a", 4); // late trade after the resolution tick
    es.tick("b", 1); // sequences are per market
    es.tick("a", 5); // a reconnect snapshot repeats the current one
    es.tick("a", 6);
    expect(seen).toEqual(["a:5", "b:1", "a:5", "a:6"]);
  });

  it("tells a late subscriber the stream is down, not live", () => {
    const { es } = open("/late");
    es.fail(FakeEventSource.CLOSED);
    const status = vi.fn();
    const leave = subscribeStream("/late", () => {}, { onStatus: status });
    expect(status.mock.calls).toEqual([[false]]);
    vi.advanceTimersByTime(1_000);
    FakeEventSource.all[1].emit("open");
    expect(status).toHaveBeenLastCalledWith(true);
    leave();
  });

  it("resyncs after a dropped connection, not on the first open", () => {
    const { onResync, es, seen } = open("/resync");
    expect(onResync).not.toHaveBeenCalled();
    es.tick("a", 9);
    es.fail(0);
    es.emit("open");
    expect(onResync).toHaveBeenCalledTimes(1);
    es.tick("a", 2); // the server's state is the new baseline
    expect(seen).toEqual(["a:9", "a:2"]);
  });

  it("reports stale prices only when the browser's own retry takes too long", () => {
    const { onStatus, es } = open("/status");
    onStatus.mockClear();
    es.fail(0);
    vi.advanceTimersByTime(1_000);
    es.emit("open");
    vi.advanceTimersByTime(10_000);
    expect(onStatus).not.toHaveBeenCalledWith(false);
    es.fail(0);
    vi.advanceTimersByTime(3_000);
    expect(onStatus).toHaveBeenLastCalledWith(false);
  });

  it("replaces a stream that goes silent, but not a quiet one", () => {
    const { onStatus, onResync, es } = open("/silent");
    for (let i = 0; i < 6; i++) {
      vi.advanceTimersByTime(15_000);
      es.emit("ping");
    }
    expect(FakeEventSource.all).toHaveLength(1);
    vi.advanceTimersByTime(40_000); // no error event: a proxy kept it open
    expect(onStatus).toHaveBeenLastCalledWith(false);
    expect(es.readyState).toBe(2);
    expect(FakeEventSource.all).toHaveLength(2);
    FakeEventSource.all[1].emit("open");
    expect(onStatus).toHaveBeenLastCalledWith(true);
    expect(onResync).toHaveBeenCalledTimes(1);
  });

  it("recreates a refused connection with backoff and resyncs once it opens", () => {
    const { onStatus, onResync, es } = open("/refused");
    es.fail(2);
    expect(onStatus).toHaveBeenLastCalledWith(false);
    vi.advanceTimersByTime(1_000);
    expect(FakeEventSource.all).toHaveLength(2);
    FakeEventSource.all[1].emit("open");
    expect(onStatus).toHaveBeenLastCalledWith(true);
    expect(onResync).toHaveBeenCalledTimes(1);
  });
});

describe("matchesQuery", () => {
  const m = { question: "Will the Fed cut rates?", ticker: "ECON.X1", category: "Economics" };
  it("needs every word, in any order, across question, ticker and category", () => {
    expect(matchesQuery(m, "rates FED")).toBe(true);
    expect(matchesQuery(m, "econ.x1 cut")).toBe(true);
    expect(matchesQuery(m, "fed bitcoin")).toBe(false);
    expect(matchesQuery(m, "  ")).toBe(true);
  });
});
