import Link from "next/link";
import { pageMeta } from "@/lib/siteMeta";

export const metadata = pageMeta(
  "Privacy",
  "What Meridian stores about you, what other people can see, and who processes it.",
  "/privacy",
);

/* Every statement here describes the code. Change one, check the other:
   accounts and sessions in routers/auth.py, retention.py, prefs.ts,
   orderKeys.ts, reportCrash.ts and the font link in layout.tsx. */
export default function Privacy() {
  return (
    <main className="wrap page prose">
      <h1 className="page-title">Privacy</h1>
      <p className="page-sub">
        Meridian is a personal portfolio project. It has no ads and no analytics. Last updated 22
        December 2026.
      </p>

      <h2>What is stored</h2>
      <ul>
        <li>
          <b>Your account:</b> your email address, your display name, and a scrambled form of your
          password that can&apos;t be read back.
        </li>
        <li>
          <b>What you do here:</b> your trades, balance, the markets you create and any reports
          you send.
        </li>
        <li>
          <b>Your sign-in:</b> one cookie keeps you signed in for up to 30 days. Signing out ends
          it sooner.
        </li>
        <li>
          <b>In your browser only:</b> display settings and, until you close the tab, the details of
          any order that hasn&apos;t been answered, so it can&apos;t fill twice.
        </li>
      </ul>
      <p>
        Your email address is only used to sign in. It isn&apos;t checked, and Meridian sends no
        email, so any address you can remember will do. Please don&apos;t reuse a password from
        another site.
      </p>

      <h2>What other people see</h2>
      <p>
        Your display name, balance, trades, open positions and profit are public, along with the
        markets you create. Your email address and your reports are not.
      </p>

      <h2>Who else handles it</h2>
      <ul>
        <li>Render hosts the site and Aiven hosts the database.</li>
        <li>
          Your browser loads the fonts from Google, which receives your IP address when it does.
        </li>
        <li>
          Your IP address is also used to stop repeated sign-in attempts. Meridian doesn&apos;t
          save it to the database, but the hosting company may keep its own request logs.
        </li>
        <li>
          Meridian&apos;s own log on Render notes each request&apos;s kind of page, result and
          time taken, and what went wrong if it failed. It leaves out who asked, and Render deletes
          it after 7 days.
        </li>
        <li>
          If a page breaks, your browser reports the kind of page and the type of error. The report
          doesn&apos;t say who you are, which market it was or what you typed, and is deleted after
          30 days.
        </li>
      </ul>

      <h2>Deleting your account</h2>
      <p>
        There is no delete button yet. Trades are part of a shared ledger that has to add up, so
        they stay. To have your email address and display name removed, see{" "}
        <Link href="/contact">Contact</Link>.
      </p>
    </main>
  );
}
