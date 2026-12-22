import Link from "next/link";
import { pageMeta } from "@/lib/siteMeta";

export const metadata = pageMeta(
  "How it works",
  "How Meridian sets prices, what a share pays, and what play money means.",
  "/how-it-works",
);

export default function HowItWorks() {
  return (
    <main className="wrap page prose">
      <h1 className="page-title">How it works</h1>
      <p className="page-sub">
        Meridian is a prediction market that runs on play money. You trade on whether something
        will happen, and the price shows how likely traders think it is.
      </p>

      <h2 id="shares">What a share pays</h2>
      <p>
        Each market asks one yes-or-no question. A Yes share pays $1 if the answer is yes and
        nothing if it is no. A No share is the reverse. If Yes costs 63¢, traders put the chance
        at about 63%, and No costs 37¢.
      </p>
      <p>
        You don&apos;t have to wait for the answer. You can sell your shares at the current price
        for as long as the market is open.
      </p>

      <h2 id="prices">Where the price comes from</h2>
      <p>
        You trade with the market itself, not with another person, so an order fills at once. A
        formula called LMSR (logarithmic market scoring rule) sets the price: buying Yes pushes
        the Yes price up, and buying No pushes it down.
      </p>
      <p>
        A large order moves the price while it fills, so you pay a little more for each share
        than the last. In a market at 50¢, $10 of Yes moves the price to about 52¢ and $100 moves
        it to about 66¢. The order form shows what you will get before you confirm. There are no
        fees.
      </p>

      <h2 id="results">Who decides the result</h2>
      <p>
        The person who created a market settles it, following the resolution rules on its page.
        They can&apos;t trade in their own market. When it settles, winning shares pay $1 each
        straight into your balance.
      </p>
      <p>
        If the question turns out to be unclear, the creator can cancel the market. A market left
        unsettled for 7 days after it closes is cancelled automatically. Either way, you get back
        what you paid for the shares you still hold.
      </p>

      <h2 id="play-money">Play money only</h2>
      <p>
        Every account starts with $1,000 that isn&apos;t real. You can&apos;t deposit, withdraw or
        exchange it, and it has no value outside this site. Prices are the opinions of players,
        not financial advice.
      </p>
      <p>
        Some markets, traders and past trades were added as samples, so the site isn&apos;t empty.
      </p>

      <p>
        <Link href="/">Browse the markets</Link>
      </p>
    </main>
  );
}
