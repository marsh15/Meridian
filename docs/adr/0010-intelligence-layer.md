# ADR 0010: An intelligence layer that earns trust with citations

## Status

Accepted (2026-10-01). Phase 6 of the ROADMAP (intelligence).

## Context

The ROADMAP's intelligence phase asked for market briefs (retrieval →
rerank → LLM → structured, cited bull/bear cases, catalysts, source
quality), "explain this move" over a chart range, and event-timeline
overlays. The interesting constraints: no paid API keys should be
required to develop or demo, the output must be verifiable (not a wall
of generated prose), and an LLM outage must degrade as gracefully as
every other optional dependency in this system.

## Decision

Keyless retrieval. Google News RSS plus Wikipedia's API, with a real
User-Agent: real, linkable, dated sources and background, no search-API
key. A local lexical reranker (term overlap with the
question/description, a recency boost that can never substitute for
topical relevance, a per-publisher cap) picks the context window. All
retrieval fails open to "no sources".

One provider shape, any backend. The LLM client speaks the
OpenAI-compatible chat protocol; `LLM_BASE_URL` selects the deployment:
Ollama on the laptop (free, offline, what this phase was verified
against; qwen3:1.7b produced a fully-cited brief in ~2 minutes), or any
hosted API with a key. Unset means the endpoints answer a clean 503.
Reasoning-model quirks are handled in the client (`<think>` stripping,
empty-content fallback, `/no_think` for qwen3, retry without
`response_format`).

The LLM cannot fabricate citations. It receives numbered sources and
cites by index; the server attaches the titles and URLs the retriever
actually fetched, validates that every index exists, and rates
per-source quality from the model's assessments. A claim's citation can
only point at a real retrieved article, which is the property the whole
feature stands on.

Explanations are grounded in the exchange's own data first. "Explain
this range" feeds the model the window's prices, every trade (sides,
sizes, timestamps), lifecycle events, and net flow computed from our
tables; news published inside the window is context, not the substance.
Drivers come back typed and weighted (`trade_flow|news|lifecycle|
liquidity|other`, weights 0-1) with a confidence grade.

Artifacts, not calls. Briefs and explanations persist in
`intel_artifacts` with the model name and generation time; reads are
cheap cache hits (12h for briefs, 15 min per range for explanations)
and both share one set of limits because each miss costs a model call. Generation is authenticated; a 404 on the
brief read is "nothing yet", not an error.

The event timeline is deterministic. Large trades (at least the
window's p90 volume, floor $20) and sharp candle moves (at least
max(8¢, 2× the median absolute candle delta; median, because the moves
being detected are exactly the outliers that inflate a mean) join the
lifecycle markers on the candles endpoint. No model involved; the chart
explains itself even with the LLM off.

## Consequences

- The full pipeline runs locally: `ollama serve`,
  `LLM_BASE_URL=http://localhost:11434/v1`. Verified live: a Fed-rates
  brief with five real cited sources and grounded market stats, and a
  range explanation driven by the actual trades in the window.
- Latency is model-bound (a 1.7b model on a laptop: ~2 min per brief);
  the UI says so, and the cache makes it a one-time cost per market.
- GET reads cached briefs and explanations. Authenticated POST generates
  a result only on a cache miss. Browser clients send application/json.
  Checking for updates uses GET and consumes no model quota. When a brief
  expires, the user can generate a new one. Prices still flow over SSE.
- Hosted upgrades are one env pair away (LLM_BASE_URL + LLM_API_KEY),
  with retrieval quality (a real search API) as the natural next rung.

## Amendment (2026-12-22, Phase 9)

**Hosted AI is off.** `LLM_BASE_URL` is unset in `render.yaml`, so the site
shows no AI panels and makes no model calls. Turning it on is a spending
decision for the owner, not a deploy detail. Steps are in
[deploy.md](../deploy.md#turning-on-hosted-ai).

What changed:

- *Limits are counted in Postgres* (`intel_usage`, migration `m0014`): 6 an
  hour per user, 60 an hour and 200 a day for everyone. In-process counters
  reset each time a free Render instance woke up. If the count can't be read,
  no call is made. A call the provider refused, or couldn't be reached for, is
  given back; a timeout or an unusable answer is not, because it may have
  been billed.
- *One generation per artifact at a time.* Later requests wait for the result.
- *The web proxy allows 300 s.* Next cuts proxied requests at 30 s by default,
  so slower generations failed in the browser while the model kept running.
  `LLM_TIMEOUT_S` now bounds the whole model step and can't exceed 240.
- *Failures are told apart:* 503 unavailable, 504 too slow, 502 unusable
  answer, 409 nothing to write about, 429 limit reached. The panels show the
  elapsed time, and offer a retry only where retrying can help.
- *Explanations use the chart's window.* "All" starts at the first price
  rather than in 2020, news is searched for and filtered to that window, and a
  range with no trades or price change is refused without calling the model.
- *Grounding covers prose too.* Bracketed numbers without a source are
  removed, a "news" driver is dropped when no news was found, and a source or
  explanation the model didn't rate is no longer shown as "medium".
- *The prompt states* today's date, whether the outcome is known, and that the
  price is a probability. Without that, qwen3:1.7b reported a future event as
  past and read 34¢ as the price of Bitcoin.
- *Explanations show exchange data* (start and end price, trades, flow) that
  the server computed, next to the model's text.
- *Syndicated copies* of one story count as one source.
- *Settling a market retires* its earlier briefs and explanations, and settled
  markets can't be briefed.
- *Every panel says it is AI-generated,* that it can be wrong and isn't
  advice, and names the model and time.

A citation proves the source exists and was given to the model. It does not
prove the source supports the claim; that is why the panels ask readers to
check.

**Model quality.** Checked live on 2026-12-22 with qwen3:1.7b: a brief took
2 min 50 s and an explanation 2 min 8 s on a busy laptop. Even with the
better prompt it reversed a price move and invented a catalyst. It is good
enough to develop against, not to publish. Judge any hosted model on real
markets before switching it on.
