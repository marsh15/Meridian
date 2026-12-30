import { z } from "zod";

/* API contract — the single source of truth for what the FastAPI service
   returns. Types are inferred; parsing happens at the client boundary.
   Consumed as a workspace package (@meridian/contracts) so any future JS
   surface (admin console, bots) shares the exact same shapes. */

export const UserSchema = z.object({
  id: z.number(),
  email: z.string(),
  displayName: z.string(),
  balanceCents: z.number(),
});

export const MarketSummarySchema = z.object({
  id: z.string(),
  slug: z.string(),
  ticker: z.string(),
  question: z.string(),
  category: z.string(),
  description: z.string(),
  resolution: z.string(),
  closesAt: z.string(),
  createdAt: z.string(),
  price: z.number(),
  change24h: z.number(),
  status: z.string(),
  outcome: z.string().nullable(),
  volumeCents: z.number(),
  traders: z.number(),
  creatorName: z.string().nullable(),
  creatorId: z.number().nullable().optional(),
  /* open/closed markets: when the lifecycle sweep cancels and refunds the
     market if it is still unresolved (docs/market-lifecycle.md) */
  autoCancelAt: z.string().nullable().optional(),
});

/* list shape: the long texts load with the market page, not with every card */
export const MarketCardSchema = MarketSummarySchema.omit({
  description: true,
  resolution: true,
}).extend({
  history: z.array(z.number()), // flat price list — sparkline fuel
});

export const MarketsPageSchema = z.object({
  markets: z.array(MarketCardSchema),
  nextCursor: z.string().nullable(),
});

export const CategorySummarySchema = z.object({
  name: z.string(),
  count: z.number(),
  volumeCents: z.number(),
  traders: z.number(),
  top: z.array(MarketCardSchema), // biggest markets by volume
});

export const CategoriesSchema = z.object({
  categories: z.array(CategorySummarySchema),
});

export const TradeSchema = z.object({
  id: z.number(),
  trader: z.string(),
  traderId: z.number().optional(), // profile link
  side: z.string(),
  action: z.string(),
  shares: z.number(),
  priceCents: z.number(),
  amountCents: z.number(),
  at: z.string(),
});

export const HolderSchema = z.object({
  trader: z.string(),
  traderId: z.number().optional(),
  side: z.string(),
  shares: z.number(),
});

export const PositionSideSchema = z.object({
  shares: z.number(),
  costCents: z.number(),
});

export const MarketDetailSchema = MarketSummarySchema.extend({
  history: z.array(z.object({ price: z.number(), at: z.string() })),
  trades: z.array(TradeSchema),
  tradesNextBeforeId: z.number().nullable(),
  historyNextBeforeId: z.number().nullable(),
  holders: z.array(HolderSchema),
  yourPosition: z
    .object({ yes: PositionSideSchema, no: PositionSideSchema })
    .nullable(),
  isCreator: z.boolean(),
  q: z.object({ yes: z.number(), no: z.number() }),
  depth: z.number(),
});

export const HistoryPointSchema = z.object({ price: z.number(), at: z.string() });

export const TradesPageSchema = z.object({
  trades: z.array(TradeSchema),
  nextBeforeId: z.number().nullable(),
});

export const HistoryPageSchema = z.object({
  history: z.array(HistoryPointSchema),
  nextBeforeId: z.number().nullable(),
});

export const CandleSchema = z.object({
  t: z.number(), // epoch seconds — chart time
  o: z.number(),
  h: z.number(),
  l: z.number(),
  c: z.number(),
  v: z.number(),
});

// lifecycle markers plus the phase-6 event timeline: outsized trades and
// sharp candle-to-candle moves
export const MarkerSchema = z.object({
  t: z.number(),
  kind: z.enum(["open", "close", "resolved", "cancelled", "trade-large", "move"]),
  dir: z.enum(["up", "down"]).optional(),
});

export const CandlesSchema = z.object({
  range: z.string(),
  bucket: z.string(),
  candles: z.array(CandleSchema),
  markers: z.array(MarkerSchema),
});

// ------------------------- intelligence layer (6) ---------------------------

export const IntelSourceSchema = z.object({
  idx: z.number(),
  title: z.string(),
  url: z.string(),
  publisher: z.string(),
  publishedAt: z.string().nullable().optional(),
  quality: z.enum(["high", "medium", "low"]).nullable().default(null), // the model's opinion
});

export const CasePointSchema = z.object({
  claim: z.string(),
  citation: z.number().nullable(),
});

export const CatalystSchema = z.object({
  what: z.string(),
  whenHint: z.string().default(""),
  citation: z.number().nullable(),
});

export const BriefSchema = z.object({
  headline: z.string(),
  summary: z.string(),
  bullish: z.array(CasePointSchema),
  bearish: z.array(CasePointSchema),
  catalysts: z.array(CatalystSchema),
  sourceNote: z.string().default(""),
  sources: z.array(IntelSourceSchema),
  generatedAt: z.string().optional(),
  model: z.string().optional(),
});

export const BriefPageSchema = z.object({ brief: BriefSchema });

export const DriverSchema = z.object({
  kind: z.enum(["trade_flow", "news", "lifecycle", "liquidity", "other"]),
  weight: z.number(),
  evidence: z.string(),
  citation: z.number().nullable().optional(),
});

export const ExplanationSchema = z.object({
  narrative: z.string(),
  drivers: z.array(DriverSchema),
  confidence: z.enum(["low", "medium", "high"]),
  range: z.string(),
  window: z.object({ from: z.string(), to: z.string() }),
  /* computed by the exchange, not the model (absent on older artifacts) */
  facts: z
    .object({
      startPrice: z.number().nullable(),
      endPrice: z.number().nullable(),
      trades: z.number(),
      yesBoughtCents: z.number(),
      yesSoldCents: z.number(),
    })
    .optional(),
  sources: z.array(
    z.object({
      idx: z.number(),
      title: z.string(),
      url: z.string(),
      publisher: z.string(),
      publishedAt: z.string().nullable().optional(),
    }),
  ),
  generatedAt: z.string().optional(),
  model: z.string().optional(),
});

/* GET /api/intel/status: whether the LLM behind briefs/explanations is set up */
export const IntelStatusSchema = z.object({ llmConfigured: z.boolean() });

export const ExplanationPageSchema = z.object({ explanation: ExplanationSchema });

export const LeaderboardEntrySchema = z.object({
  id: z.number(),
  trader: z.string(),
  cashCents: z.number(),
  mintedCents: z.number(),
  realizedPnlCents: z.number(),
  volumeCents: z.number(),
});

export const PortfolioPositionSchema = z.object({
  slug: z.string(),
  question: z.string(),
  ticker: z.string(),
  side: z.string(),
  shares: z.number(),
  costCents: z.number(),
  priceCents: z.number(),
  valueCents: z.number(),
  pnlCents: z.number(),
  status: z.string(),
});

export const PortfolioSchema = z.object({
  cashCents: z.number(),
  mintedCents: z.number(),
  realizedPnlCents: z.number(),
  volumeCents: z.number(),
  positionsValueCents: z.number(),
  netWorthCents: z.number(),
  positions: z.array(PortfolioPositionSchema),
});

export const UserProfileSchema = z.object({
  id: z.number(),
  displayName: z.string(),
  joinedAt: z.string(),
  cashCents: z.number(),
  realizedPnlCents: z.number(),
  volumeCents: z.number(),
  tradesCount: z.number(),
});

export const ProfilePositionSchema = z.object({
  slug: z.string(),
  question: z.string(),
  ticker: z.string(),
  side: z.string(),
  shares: z.number(),
  costCents: z.number(),
  priceCents: z.number(),
  valueCents: z.number(),
  status: z.string(),
});

export const ProfilePositionsPageSchema = z.object({
  positions: z.array(ProfilePositionSchema),
  nextCursor: z.string().nullable(),
});

export const UserProfilePageSchema = z.object({
  user: UserProfileSchema,
  recentTrades: z.array(
    z.object({
      slug: z.string(),
      question: z.string(),
      ticker: z.string(),
      side: z.string(),
      action: z.string(),
      shares: z.number(),
      priceCents: z.number(),
      amountCents: z.number(),
      at: z.string(),
    }),
  ),
  positions: z.array(ProfilePositionSchema), // first page
  positionsNextCursor: z.string().nullable(),
});

export const TickSchema = z.object({
  type: z.string(),
  slug: z.string(),
  seq: z.number(),
  price: z.number(),
  status: z.string(),
  outcome: z.string().nullable(),
  /* the operator just took this market off the site */
  hidden: z.boolean().optional(),
});

// ------------------------------ write paths ---------------------------------
// The most important responses in the app (fills, balances) parse at the
// boundary like every read — a server shape change fails loudly here
// instead of surfacing as NaN balances.

export const FillSchema = z.object({
  side: z.string(),
  action: z.string(),
  shares: z.number(),
  priceCents: z.number(),
  amountCents: z.number(),
});

export const OrderResponseSchema = z.object({
  fill: FillSchema,
  market: MarketSummarySchema,
  position: z.object({ yes: PositionSideSchema, no: PositionSideSchema }),
  balanceCents: z.number(),
});

export const CreateMarketResponseSchema = z.object({
  market: MarketCardSchema,
});

export const ResolveResponseSchema = z.object({
  market: MarketSummarySchema,
  /* true on a 202: the outcome is recorded in the lifecycle workflow but the
     worker hasn't confirmed settlement yet; poll the market until resolved */
  settling: z.boolean().optional(),
});

export type User = z.infer<typeof UserSchema>;
export type MarketSummary = z.infer<typeof MarketSummarySchema>;
export type MarketsPage = z.infer<typeof MarketsPageSchema>;
export type CategorySummary = z.infer<typeof CategorySummarySchema>;
export type MarketCardData = z.infer<typeof MarketCardSchema>;
export type MarketDetail = z.infer<typeof MarketDetailSchema>;
export type Tick = z.infer<typeof TickSchema>;
export type Trade = z.infer<typeof TradeSchema>;
export type HistoryPoint = z.infer<typeof HistoryPointSchema>;
export type Candle = z.infer<typeof CandleSchema>;
export type Marker = z.infer<typeof MarkerSchema>;
export type Candles = z.infer<typeof CandlesSchema>;
export type LeaderboardEntry = z.infer<typeof LeaderboardEntrySchema>;
export type PortfolioPosition = z.infer<typeof PortfolioPositionSchema>;
export type Portfolio = z.infer<typeof PortfolioSchema>;
export type UserProfilePage = z.infer<typeof UserProfilePageSchema>;
export type IntelSource = z.infer<typeof IntelSourceSchema>;
export type CasePoint = z.infer<typeof CasePointSchema>;
export type Catalyst = z.infer<typeof CatalystSchema>;
export type Brief = z.infer<typeof BriefSchema>;
export type Driver = z.infer<typeof DriverSchema>;
export type IntelStatus = z.infer<typeof IntelStatusSchema>;
export type Explanation = z.infer<typeof ExplanationSchema>;
export type Fill = z.infer<typeof FillSchema>;
export type OrderResponse = z.infer<typeof OrderResponseSchema>;
export type CreateMarketResponse = z.infer<typeof CreateMarketResponseSchema>;
export type ResolveResponse = z.infer<typeof ResolveResponseSchema>;
