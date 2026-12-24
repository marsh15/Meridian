import {
  BriefPageSchema,
  CandlesSchema,
  CategoriesSchema,
  CreateMarketResponseSchema,
  ExplanationPageSchema,
  HistoryPageSchema,
  IntelStatusSchema,
  LeaderboardEntrySchema,
  MarketsPageSchema,
  MarketDetailSchema,
  OrderResponseSchema,
  PortfolioSchema,
  ProfilePositionsPageSchema,
  ResolveResponseSchema,
  TradesPageSchema,
  UserProfilePageSchema,
  UserSchema,
  type Brief,
  type CreateMarketResponse,
  type Explanation,
  type OrderResponse,
  type ResolveResponse,
  type User,
} from "@meridian/contracts";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

/* The request never got an answer: offline, or the server is unreachable. */
export const isNetworkError = (err: unknown): boolean =>
  err instanceof ApiError && err.status === 0;

export const isNotFound = (err: unknown): boolean =>
  err instanceof ApiError && err.status === 404;

/* A free-tier host sleeps when idle and takes up to a minute to wake, so
   queries ride out network errors and 5xx (~1+2+4+8+8 s). Asking again
   can't change a 4xx or an answer that failed to parse. */
export const shouldRetry = (failures: number, err: unknown): boolean =>
  failures < 5 && (isNetworkError(err) || (err instanceof ApiError && err.status >= 500));

/* A signed-in call came back 401: the session ended server-side. AuthContext
   listens, so every screen reacts the same way. */
export const SESSION_EXPIRED_EVENT = "meridian:session-expired";

function fallbackMessage(status: number): string {
  if (status === 429) return "Too many requests. Wait a moment and try again.";
  if (status >= 500) return "The exchange had a problem answering. Try again in a moment.";
  return "That request didn't go through. Try again.";
}

async function req<T>(
  path: string,
  parse: (raw: unknown) => T,
  opts: RequestInit = {},
): Promise<T> {
  const { headers, ...rest } = opts;
  let res: Response;
  try {
    res = await fetch(path, {
      credentials: "same-origin",
      ...rest,
      headers: { "Content-Type": "application/json", ...headers },
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, "Can't reach the exchange. Check your connection and try again.");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    // a wrong password is not an expired session
    if (res.status === 401 && !path.startsWith("/api/auth/") && typeof window !== "undefined") {
      window.dispatchEvent(new Event(SESSION_EXPIRED_EVENT));
    }
    throw new ApiError(
      res.status,
      (data as { error?: string }).error || fallbackMessage(res.status),
    );
  }
  return parse(data);
}

const me = (raw: unknown): { user: User | null } => {
  const parsed = UserSchema.nullable().safeParse((raw as { user: unknown }).user);
  return { user: parsed.success ? parsed.data : null };
};

export const api = {
  me: () => req("/api/auth/me", me),
  signup: (body: object) =>
    req("/api/auth/signup", (raw) => me(raw), { method: "POST", body: JSON.stringify(body) }),
  login: (body: object) =>
    req("/api/auth/login", (raw) => me(raw), { method: "POST", body: JSON.stringify(body) }),
  logout: () => req("/api/auth/logout", () => ({ ok: true }), { method: "POST" }),
  resetAccount: () =>
    req("/api/account/reset", (raw) => me(raw), { method: "POST" }),

  /* the newest page of markets — what the tape, palette and grid start from */
  markets: () => req("/api/markets", (raw) => MarketsPageSchema.parse(raw)),
  searchMarkets: (f: { category?: string; q?: string; cursor?: string }) => {
    const params = new URLSearchParams(
      Object.entries(f).filter((e): e is [string, string] => !!e[1]),
    );
    return req(`/api/markets?${params}`, (raw) => MarketsPageSchema.parse(raw));
  },
  categories: () => req("/api/categories", (raw) => CategoriesSchema.parse(raw)),
  market: (slug: string) =>
    req(`/api/markets/${slug}`, (raw) => ({
      market: MarketDetailSchema.parse((raw as { market: unknown }).market),
    })),
  marketTrades: (slug: string, beforeId?: number) =>
    req(
      `/api/markets/${slug}/trades${beforeId != null ? `?before_id=${beforeId}` : ""}`,
      (raw) => TradesPageSchema.parse(raw),
    ),
  marketHistory: (slug: string, beforeId?: number) =>
    req(
      `/api/markets/${slug}/history${beforeId != null ? `?before_id=${beforeId}` : ""}`,
      (raw) => HistoryPageSchema.parse(raw),
    ),
  marketCandles: (slug: string, range: string) =>
    req(`/api/markets/${slug}/candles?range=${range}`, (raw) => CandlesSchema.parse(raw)),
  marketBrief: async (slug: string): Promise<Brief | null> => {
    // 404 just means "nothing generated yet" — not an error state
    try {
      return (await req(`/api/markets/${slug}/brief`, (raw) => BriefPageSchema.parse(raw)))
        .brief;
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return null;
      throw err;
    }
  },
  generateBrief: (slug: string) =>
    req(`/api/markets/${slug}/brief`, (raw) => BriefPageSchema.parse(raw), {
      method: "POST",
    }),
  intelStatus: () =>
    req("/api/intel/status", (raw) => IntelStatusSchema.parse(raw)),
  // POST: generating costs model quota, so it must be a deliberate action
  // (a cached result comes back without charging)
  explainMove: (slug: string, range: string) =>
    req(
      `/api/markets/${slug}/explain?range=${encodeURIComponent(range)}`,
      (raw) => ExplanationPageSchema.parse(raw),
      { method: "POST" },
    ),
  leaderboard: (limit = 20) =>
    req(`/api/leaderboard?limit=${limit}`, (raw) => ({
      leaderboard: LeaderboardEntrySchema.array().parse(
        (raw as { leaderboard: unknown[] }).leaderboard,
      ),
    })),
  portfolio: () => req("/api/portfolio", (raw) => PortfolioSchema.parse(raw)),
  userProfileById: (id: string) =>
    req(`/api/users/id/${encodeURIComponent(id)}`, (raw) => UserProfilePageSchema.parse(raw)),
  userPositions: (id: number, cursor: string) =>
    req(`/api/users/id/${id}/positions?cursor=${encodeURIComponent(cursor)}`, (raw) =>
      ProfilePositionsPageSchema.parse(raw),
    ),
  userProfile: (name: string) =>
    req(`/api/users/${encodeURIComponent(name)}`, (raw) => UserProfilePageSchema.parse(raw)),
  createMarket: (body: object): Promise<CreateMarketResponse> =>
    req("/api/markets", (raw) => CreateMarketResponseSchema.parse(raw), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  order: (slug: string, body: object, idempotencyKey?: string): Promise<OrderResponse> =>
    req(`/api/markets/${slug}/orders`, (raw) => OrderResponseSchema.parse(raw), {
      method: "POST",
      body: JSON.stringify(body),
      headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined,
    }),
  resolve: (slug: string, outcome: string): Promise<ResolveResponse> =>
    req(`/api/markets/${slug}/resolve`, (raw) => ResolveResponseSchema.parse(raw), {
      method: "POST",
      body: JSON.stringify({ outcome }),
    }),
  reportMarket: (slug: string, body: object) =>
    req(`/api/markets/${slug}/report`, () => ({ ok: true }), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  cancel: (slug: string): Promise<ResolveResponse> =>
    req(`/api/markets/${slug}/cancel`, (raw) => ResolveResponseSchema.parse(raw), {
      method: "POST",
    }),
};
