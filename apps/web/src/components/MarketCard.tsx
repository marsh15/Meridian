import Link from "next/link";
import { changeLabel, fmtVol, fmtCloseDate } from "@/lib/format";
import type { MarketCardData } from "@meridian/contracts";
import Sparkline from "./Sparkline";

export default function MarketCard({
  market,
  index = 0,
}: {
  market: MarketCardData;
  index?: number;
}) {
  const change = changeLabel(market.change24h);
  const resolved = market.status === "resolved";
  const settled = resolved || market.status === "cancelled";

  return (
    <Link
      href={`/market/${market.slug}`}
      className={`card market-card ${settled ? "is-resolved" : ""}`}
      style={{ animationDelay: `${Math.min(index, 10) * 40}ms` }}
    >
      <div className="mc-top">
        <span className="mc-cat">{market.category}</span>
        {resolved ? (
          <span className="badge resolved">
            Resolved {market.outcome === "yes" ? "YES" : "NO"}
          </span>
        ) : market.status === "cancelled" ? (
          <span className="badge cancelled">Cancelled</span>
        ) : market.status === "closed" ? (
          <span className="badge closed">Closed</span>
        ) : (
          <span className={`badge ${change.dir}`}>{change.text}</span>
        )}
      </div>

      <div className="mc-mid">
        <h3 className="mc-q">{market.question}</h3>
        {market.history?.length > 1 && <Sparkline history={market.history} />}
      </div>

      <div className="mc-bottom">
        <div className="mini-btns">
          <span className="mini yes">Yes {market.price}¢</span>
          <span className="mini no">No {100 - market.price}¢</span>
        </div>
        <div className="mc-meta">
          <b>{fmtVol(market.volumeCents)}</b> vol
          {/* a settled market can carry a date still to come: it says nothing */}
          {!settled && (
            <>
              <br />
              Ends {fmtCloseDate(market.closesAt)}
            </>
          )}
        </div>
      </div>
    </Link>
  );
}
