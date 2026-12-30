import Link from "next/link";
import { pageMeta } from "@/lib/siteMeta";

export const metadata = pageMeta(
  "Contact",
  "Report a market, a bug or a security problem on Meridian.",
  "/contact",
);

const REPO = "https://github.com/marsh15/Meridian";

export default function Contact() {
  return (
    <main className="wrap page prose">
      <h1 className="page-title">Contact</h1>
      <p className="page-sub">
        Meridian is run by one person, so a reply can take about a week.
      </p>

      <h2>A market that shouldn&apos;t be here</h2>
      <p>
        Open the market and choose <b>Report this market</b>. You need to be signed in. Reports
        are private.
      </p>

      <h2>A bug or a question</h2>
      <p>
        <a href={`${REPO}/issues`}>Open an issue on GitHub</a>. Issues are public, so leave out
        your email address and anything else personal.
      </p>

      <h2>A security problem, or your personal data</h2>
      <p>
        <a href={`${REPO}/security/advisories/new`}>Send a private report on GitHub</a>. Only the
        owner can read it. Use this for account removal too, and give your display name.
      </p>

      <p>
        See also <Link href="/privacy">Privacy</Link> and{" "}
        <Link href="/how-it-works">How it works</Link>.
      </p>
    </main>
  );
}
