"use client";

import { useState } from "react";
import { fmtMoney } from "@/lib/format";
import { useOrder } from "@/hooks/useOrder";
import type { MarketDetail } from "@meridian/contracts";

/* one row per side the user holds */
export default function PositionCard({
  market,
  setToast,
}: {
  market: MarketDetail;
  setToast: (msg: string, isError?: boolean) => void;
}) {
  const { place, busy } = useOrder(market.slug, setToast);
  const [selling, setSelling] = useState<"yes" | "no" | null>(null); // which button says so
  const pos = market.yourPosition;
  if (!pos) return null;

  const sides = (["yes", "no"] as const)
    .map((side) => ({ side, ...pos[side] }))
    .filter((p) => p.shares > 0.004);
  if (!sides.length) return null;

  const sellAll = async (side: "yes" | "no") => {
    setSelling(side);
    const res = await place({ side, action: "sell", shares: pos[side].shares });
    if (res) setToast(`Sold ${res.fill.shares} ${side.toUpperCase()} for ${fmtMoney(res.fill.amountCents)}`);
  };

  return (
    <div className="card stats-card position-card">
      <div className="label card-label">Your position</div>
      {sides.map(({ side, shares, costCents }) => {
        const price = side === "yes" ? market.price : 100 - market.price;
        const value = Math.round(shares * price);
        const pl = value - costCents;
        return (
          <div className="pos-row" key={side}>
            <div className="pos-main">
              <b className={`pos-side ${side}`}>{side === "yes" ? "YES" : "NO"}</b>
              <span className="pos-shares">{Number(shares.toFixed(2))} sh</span>
            </div>
            <div className="pos-nums">
              <span>avg {costCents > 0 ? `${Math.round(costCents / shares)}¢` : "—"}</span>
              <span>worth {fmtMoney(value)}</span>
              <b className={pl >= 0 ? "up" : "down"}>
                {pl >= 0 ? "+" : "−"}
                {fmtMoney(Math.abs(pl))}
              </b>
            </div>
            {market.status === "open" && (
              <button
                className="btn-mini"
                onClick={() => sellAll(side)}
                disabled={busy}
                aria-label={`Sell all ${side.toUpperCase()} shares`}
              >
                {busy && selling === side ? "Selling…" : "Sell all"}
              </button>
            )}
          </div>
        );
      })}
    </div>
  );
}
