# ADR 0002: The market creator resolves their own market

## Status

Accepted (2026-09-30)

## Context

Every prediction market must eventually answer its own question. The
alternatives considered:

1. Creator resolution: whoever opened the market rules YES or NO.
2. Automated resolution: an oracle or UMA-style dispute process decides.
3. No resolution: markets trade forever.

Automated resolution against real-world sources is the hard 80% of a
production prediction market and cannot be meaningfully demoed locally.
No resolution leaves the product without its payoff moment.

## Decision

The creator of a market may resolve it YES or NO at any time while it is
open (trading also halts at the close date). On resolution, each winning
share pays $1 into its holder's balance, losing shares expire, and all
positions on the market are cleared. The resolution is attributed: the
detail page shows who created the market.

## Consequences

- Trivial to implement and to understand; gives the demo a complete
  create → trade → resolve → settle loop.
- Centralizes trust in one account per market. A malicious or careless
  creator can resolve against reality. Fine for play money; unacceptable
  for real stakes without a dispute window, an oracle, or stake
  slashing.
- Because trading halts at the close date but resolution is manual,
  markets can sit "closed, awaiting resolution", so the UI needs that
  state.

## Amendment (2026-12-12): creators cannot trade their own markets

Status: Accepted. Supersedes nothing above; it narrows the Decision.

Context: a creator who can also trade holds both the power to resolve and a
position that profits from the ruling. The "malicious or careless creator"
risk in the Consequences was therefore not only theoretical: the same
account could take a position and then rule in its own favor.

Decision: the account that created a market cannot place orders on it. The
API rejects the order (it is the source of truth) and the web client
mirrors that: the market page shows "You created this market, so you can't
trade it" in place of the trade panel (driven by the `isCreator` field of
the market payload). The creator keeps the resolve controls, so the
create, trade, resolve loop now takes two accounts (the end-to-end test
creates and resolves as one user and trades as another).

Consequences:

- Closes the self-dealing path; it does not remove the trust placed in the
  creator's ruling, and a second account can still trade on the creator's
  behalf. Real stakes would still need a dispute window or an oracle.
