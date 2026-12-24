/* Shared SSE connections, ref-counted per URL: the first subscriber
   connects, the last one out closes. Without this the home page and the
   ticker tape each opened their own /api/stream — doubled connections,
   doubled tick processing, doubled server fan-out.

   Reconnect: EventSource retries network drops itself, but a non-200 from
   the server or proxy (502 during a deploy, 503) closes it permanently.
   A closed connection is re-created with backoff, and status listeners
   let surfaces show that prices are reconnecting instead of silently
   stale.

   Dead streams: a proxy can hold our side open after the server behind it is
   gone, and then EventSource reports nothing at all. The server pings every
   15 s, so a longer silence means the stream is dead: reconnect.

   Missed updates: ticks sent while disconnected are never replayed. When a
   dropped connection opens again, resync listeners refetch what they show.

   Ordering: each tick carries the market's sequence number. One older than
   the last seen for that market is dropped, so a late trade can never
   repaint a resolved price. */

type MessageHandler = (e: MessageEvent) => void;
type StatusHandler = (live: boolean) => void;
type ResyncHandler = () => void;

/* a drop the browser repairs within this window isn't worth announcing */
const DROP_GRACE_MS = 3_000;
/* two missed server pings (15 s apart), plus slack */
const SILENCE_MS = 40_000;

interface SharedStream {
  es: EventSource | null;
  handlers: Set<MessageHandler>;
  statusHandlers: Set<StatusHandler>;
  resyncHandlers: Set<ResyncHandler>;
  lastSeq: Map<string, number>;
  dropped: boolean;
  live: boolean; // what the status listeners were last told
  dropTimer: ReturnType<typeof setTimeout> | null;
  silenceTimer: ReturnType<typeof setTimeout> | null;
  refCount: number;
  attempts: number;
  timer: ReturnType<typeof setTimeout> | null;
}

const streams = new Map<string, SharedStream>();

function notifyStatus(s: SharedStream, live: boolean) {
  s.live = live;
  for (const h of s.statusHandlers) h(live);
}

function isStale(s: SharedStream, e: MessageEvent): boolean {
  let tick: { slug?: unknown; seq?: unknown };
  try {
    tick = JSON.parse(e.data);
  } catch {
    return true; // unreadable: nothing downstream could use it either
  }
  if (typeof tick.slug !== "string" || typeof tick.seq !== "number") return false;
  if (tick.seq < (s.lastSeq.get(tick.slug) ?? -Infinity)) return true;
  s.lastSeq.set(tick.slug, tick.seq);
  return false;
}

function clearDropTimer(s: SharedStream) {
  if (s.dropTimer) clearTimeout(s.dropTimer);
  s.dropTimer = null;
}

function clearSilenceTimer(s: SharedStream) {
  if (s.silenceTimer) clearTimeout(s.silenceTimer);
  s.silenceTimer = null;
}

/* called on every sign of life from the server */
function heard(url: string, s: SharedStream) {
  clearSilenceTimer(s);
  s.silenceTimer = setTimeout(() => {
    s.es?.close();
    s.dropped = true;
    notifyStatus(s, false);
    connect(url, s);
  }, SILENCE_MS);
}

function connect(url: string, s: SharedStream) {
  const es = new EventSource(url);
  s.es = es;
  es.addEventListener("open", () => {
    s.attempts = 0;
    clearDropTimer(s);
    heard(url, s);
    notifyStatus(s, true);
    if (s.dropped) {
      s.dropped = false;
      s.lastSeq.clear(); // the server's current state is the new baseline
      for (const h of s.resyncHandlers) h();
    }
  });
  es.addEventListener("ping", () => heard(url, s));
  es.addEventListener("tick", (e) => {
    heard(url, s);
    if (isStale(s, e as MessageEvent)) return;
    for (const h of s.handlers) h(e as MessageEvent);
  });
  es.addEventListener("error", () => {
    s.dropped = true;
    clearSilenceTimer(s); // the reconnect logic below owns it from here
    // CONNECTING = browser is retrying a dropped connection — fine, unless
    // it goes on: then prices are stale and the page should say so.
    // CLOSED = the server refused us (non-200); EventSource will not
    // retry on its own, so recreate it with backoff.
    if (es.readyState !== EventSource.CLOSED) {
      s.dropTimer ??= setTimeout(() => notifyStatus(s, false), DROP_GRACE_MS);
    } else {
      clearDropTimer(s);
      notifyStatus(s, false);
      es.close();
      s.es = null;
      if (s.refCount === 0) return;
      const delay = Math.min(1000 * 2 ** s.attempts, 15_000);
      s.attempts += 1;
      s.timer = setTimeout(() => {
        if (s.refCount > 0) connect(url, s);
      }, delay);
    }
  });
}

export function subscribeStream(
  url: string,
  onMessage: MessageHandler,
  { onStatus, onResync }: { onStatus?: StatusHandler; onResync?: ResyncHandler } = {},
): () => void {
  let s = streams.get(url);
  if (!s) {
    s = {
      es: null,
      handlers: new Set(),
      statusHandlers: new Set(),
      resyncHandlers: new Set(),
      lastSeq: new Map(),
      dropped: false,
      live: true, // a first connect in progress isn't worth announcing
      dropTimer: null,
      silenceTimer: null,
      refCount: 0,
      attempts: 0,
      timer: null,
    };
    streams.set(url, s);
  }
  const hadRefs = s.refCount > 0;
  s.refCount += 1;
  s.handlers.add(onMessage);
  if (onStatus) {
    s.statusHandlers.add(onStatus);
    // joining a stream already in use: hear its current state at once
    if (hadRefs) onStatus(s.live);
  }
  if (onResync) s.resyncHandlers.add(onResync);
  if (!hadRefs) connect(url, s);

  return () => {
    s.handlers.delete(onMessage);
    if (onStatus) s.statusHandlers.delete(onStatus);
    if (onResync) s.resyncHandlers.delete(onResync);
    s.refCount -= 1;
    if (s.refCount === 0) {
      if (s.timer) clearTimeout(s.timer);
      clearDropTimer(s);
      clearSilenceTimer(s);
      s.es?.close();
      streams.delete(url);
    }
  };
}
