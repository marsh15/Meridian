"use client";

import { useMemo, useRef, useState } from "react";
import { fmtMoney } from "@/lib/format";
import { useQueryClient } from "@tanstack/react-query";
import { useAuth } from "@/auth/AuthContext";
import { api } from "@/lib/api";
import { sharesForDollars, sellCents } from "@/lib/amm";
import { createOrderKeys, orderErrorMessage } from "@/lib/orderKeys";
import { usePref } from "@/lib/prefs";
import { useHotkeys } from "@/hooks/useHotkeys";
import type { MarketDetail } from "@meridian/contracts";

const PRESETS = [10, 50, 100, 250];

export default function TradePanel({
  market,
  onDone,
  setToast,
}: {
  market: MarketDetail;
  onDone: () => void;
  setToast: (msg: string, isError?: boolean) => void;
}) {
  const { user, openAuth, setBalanceCents } = useAuth();
  const qc = useQueryClient();
  const [side, setSide] = useState<"yes" | "no">("yes");
  const [action, setAction] = useState<"buy" | "sell">("buy");
  const [dollars, setDollars] = useState<number | "">(50);
  const [sellShares, setSellShares] = useState<number | "">(0);
  const [busy, setBusy] = useState(false);
  // synchronous guard — a double-click fires two handlers before the busy
  // state re-renders, and each order keeps one key so retries dedupe server-side
  const inFlight = useRef(false);
  const [keys] = useState(() => createOrderKeys());
  const [shortcuts] = usePref("shortcuts");

  const tradable = market.status === "open";
  const price = side === "yes" ? market.price : 100 - market.price;
  const owned = market.yourPosition?.[side]?.shares ?? 0;

  /* keyboard trading: B/S flips the action, Y/N the side, Esc resets amounts.
     useHotkeys leaves form fields and open dialogs alone. */
  useHotkeys(
    {
      b: () => setAction("buy"),
      s: () => setAction("sell"),
      y: () => setSide("yes"),
      n: () => setSide("no"),
      escape: () => {
        setDollars(50);
        setSellShares(0);
      },
    },
    shortcuts && tradable && !market.isCreator,
  );

  const estimate = useMemo(() => {
    if (!market.q) return null;
    const { yes, no } = market.q;
    if (action === "buy") {
      const d = Number(dollars);
      if (!(d > 0)) return null;
      const shares = sharesForDollars(yes, no, side, d);
      return { shares, avgCents: Math.round((d / shares) * 100), cents: Math.round(d * 100) };
    }
    const s = Number(sellShares);
    if (!(s > 0) || s > owned) return null;
    const cents = sellCents(yes, no, side, s);
    return { shares: s, avgCents: Math.round(cents / s), cents };
  }, [market.q, action, side, dollars, sellShares, owned]);

  const buyOk =
    action === "buy" &&
    Number(dollars) >= 1 &&
    Number(dollars) <= (user?.balanceCents ?? 0) / 100;
  const sellOk = action === "sell" && estimate !== null && estimate.cents >= 1;
  const holding = Number(owned.toFixed(2));
  /* why the button is off, in words */
  const problem = !tradable || !user
    ? ""
    : action === "buy"
      ? dollars === "" || Number(dollars) < 1
        ? "The smallest order is $1."
        : !buyOk
          ? `That's more than your balance of ${fmtMoney(user.balanceCents)}.`
          : ""
      : owned <= 0.004
        ? `You don't hold any ${side.toUpperCase()} shares in this market.`
        : Number(sellShares) > owned
          ? `You only hold ${holding} ${side.toUpperCase()} shares.`
          : !(Number(sellShares) > 0)
            ? "Enter how many shares to sell."
            : !sellOk
              ? "Sell enough shares to receive at least 1¢."
              : "";
  const canSubmit = tradable && !!user && (action === "buy" ? buyOk : sellOk);

  async function submit() {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    const body =
      action === "buy"
        ? { side, action, dollarsCents: Math.round(Number(dollars) * 100) }
        : { side, action, shares: Number(sellShares) };
    try {
      const res = await api.order(market.slug, body, keys.keyFor(body));
      keys.settled();
      setBalanceCents(res.balanceCents);
      setToast(
        `${res.fill.action === "buy" ? "Bought" : "Sold"} ${res.fill.shares} ${side.toUpperCase()} @ ${res.fill.priceCents}¢`,
      );
      setSellShares(0);
      qc.invalidateQueries({ queryKey: ["market", market.slug] });
      qc.invalidateQueries({ queryKey: ["markets"] });
      onDone();
    } catch (err) {
      keys.settled(err);
      setToast(orderErrorMessage(err), true);
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  // creators resolve their market, so they can't also trade it (ADR 0002)
  if (market.isCreator) {
    return (
      <div className="card trade-card">
        <p className="fineprint" role="note">
          You created this market, so you can&apos;t trade it.
        </p>
      </div>
    );
  }

  return (
    <div className="card trade-card">
      <div className="side-toggle">
        <button
          className={`yes ${side === "yes" ? "active" : ""}`}
          onClick={() => setSide("yes")}
          aria-pressed={side === "yes"}
          disabled={!tradable}
        >
          Yes {market.price}¢
        </button>
        <button
          className={`no-side ${side === "no" ? "active" : ""}`}
          onClick={() => setSide("no")}
          aria-pressed={side === "no"}
          disabled={!tradable}
        >
          No {100 - market.price}¢
        </button>
      </div>

      <div
        className={`segmented action-toggle ${action === "sell" ? "alt" : ""}`}
        role="group"
        aria-label="Trade action"
      >
        <span className="seg-thumb" aria-hidden="true" />
        <button
          className={action === "buy" ? "active" : ""}
          onClick={() => setAction("buy")}
          aria-pressed={action === "buy"}
        >
          Buy
        </button>
        <button
          className={action === "sell" ? "active" : ""}
          onClick={() => setAction("sell")}
          aria-pressed={action === "sell"}
        >
          Sell
        </button>
      </div>

      {action === "buy" ? (
        <>
          <div className="amount-label">
            <span className="label">Amount</span>
            {user && <span className="label">Balance {fmtMoney(user.balanceCents)}</span>}
          </div>
          <div className="amount-box">
            <span>$</span>
            <input
              type="number"
              min="1"
              step="1"
              value={dollars}
              onChange={(e) => setDollars(e.target.value === "" ? "" : Number(e.target.value))}
              inputMode="decimal"
              aria-label="Trade amount in dollars"
              aria-describedby="trade-problem"
              aria-invalid={!!problem}
              disabled={!tradable}
            />
          </div>
          <div className="presets">
            {PRESETS.map((p) => (
              <button
                key={p}
                onClick={() => setDollars(p)}
                type="button"
                className={dollars === p ? "active" : ""}
                aria-pressed={dollars === p}
              >
                ${p}
              </button>
            ))}
            {user && (
              <button
                onClick={() => setDollars(Math.floor(user.balanceCents / 100))}
                type="button"
              >
                Max
              </button>
            )}
          </div>
        </>
      ) : (
        <>
          <div className="amount-label">
            <span className="label">Shares to sell</span>
            <span className="label">You own {holding}</span>
          </div>
          <div className="amount-box">
            <input
              type="number"
              min="0"
              step="any"
              value={sellShares}
              onChange={(e) => setSellShares(e.target.value === "" ? "" : Number(e.target.value))}
              inputMode="decimal"
              aria-label="Shares to sell"
              aria-describedby="trade-problem"
              disabled={!tradable}
            />
            <span className="amount-side">{side.toUpperCase()}</span>
          </div>
          <div className="presets">
            {[25, 50, 75].map((pct) => {
              const v = Number(((owned * pct) / 100).toFixed(2));
              return (
                <button
                  key={pct}
                  type="button"
                  className={owned > 0.004 && sellShares === v ? "active" : ""}
                  aria-pressed={owned > 0.004 && sellShares === v}
                  onClick={() => setSellShares(v)}
                >
                  {pct}%
                </button>
              );
            })}
            <button
              type="button"
              className={owned > 0.004 && sellShares === owned ? "active" : ""}
              onClick={() => setSellShares(owned)}
            >
              All
            </button>
          </div>
        </>
      )}

      <p className="trade-problem" id="trade-problem" aria-live="polite">
        {problem}
      </p>
      <div className="summary">
        <div className="sum-row">
          <span>{action === "buy" ? "Est. shares" : "Shares"}</span>
          <b>{estimate ? estimate.shares.toFixed(2) : "—"}</b>
        </div>
        <div className="sum-row">
          <span>Est. avg price</span>
          <b>{estimate ? `${estimate.avgCents}¢` : "—"}</b>
        </div>
        <div className="sum-row total">
          <span>{action === "buy" ? "You pay" : "You receive (est.)"}</span>
          <b>
            {estimate ? `$${(estimate.cents / 100).toFixed(2)}` : "—"}
          </b>
        </div>
      </div>

      {!tradable ? (
        <button className="btn btn-primary btn-block" disabled>
          {market.status === "resolved"
            ? "Market resolved"
            : market.status === "cancelled"
              ? "Market cancelled"
              : "Market closed"}
        </button>
      ) : !user ? (
        <button className="btn btn-primary btn-block" onClick={() => openAuth("login")}>
          Sign in to trade
        </button>
      ) : (
        <button
          className="btn btn-primary btn-block"
          onClick={submit}
          disabled={!canSubmit || busy}
        >
          {busy
            ? "Filling…"
            : `${action === "buy" ? "Buy" : "Sell"} ${side === "yes" ? "Yes" : "No"}`}
        </button>
      )}

      <p className="fineprint">
        Instant fill at market price · play money · $1 per winning share at resolution
        {shortcuts && (
          <span className="trade-keys">
            Keys: <kbd>B</kbd>/<kbd>S</kbd> buy·sell · <kbd>Y</kbd>/<kbd>N</kbd> side ·{" "}
            <kbd>Esc</kbd> reset
          </span>
        )}
      </p>
    </div>
  );
}
