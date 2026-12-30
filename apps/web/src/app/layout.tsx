import type { Metadata, Viewport } from "next";
import Link from "next/link";
import "../styles/tokens.css";
import "../styles/app.css";
/* after app.css: these refine its classes, and at equal weight the last rule wins */
import "../styles/charts.css";
import "../styles/pages.css";
import "../styles/palette.css";
import "../styles/intel.css";
import { Providers } from "../providers";
import Header from "../components/Header";
import TickerTape from "../components/TickerTape";
import AuthModal from "../components/AuthModal";
import CommandPalette from "../components/CommandPalette";
import ConnectionStatus from "../components/ConnectionStatus";
import ShortcutsToggle from "../components/ShortcutsToggle";
import { pageMeta, siteUrl } from "../lib/siteMeta";

const TITLE = "Meridian — Trade on What Happens Next";
const DESCRIPTION =
  "Create markets and trade Yes and No shares on politics, economics, crypto, sports and science with play money. Instant fills, prices set by the crowd.";

export function generateMetadata(): Metadata {
  return {
    ...pageMeta(TITLE, DESCRIPTION),
    metadataBase: siteUrl(),
    title: { default: TITLE, template: "%s — Meridian" },
  };
}

export const viewport: Viewport = {
  themeColor: "#f5f1e8",
};

function Logo() {
  return (
    <span className="footer-logo">
      <span className="logo-mark" aria-hidden="true">
        <svg viewBox="0 0 14 14" fill="none">
          <path d="M1 7L7 1l6 6-6 6z" fill="currentColor" />
        </svg>
      </span>
      Meridian
    </span>
  );
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <head>
        <link rel="preconnect" href="https://fonts.googleapis.com" />
        <link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="anonymous" />
        <link
          href="https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght@0,9..144,400..700;1,9..144,400..700&family=Instrument+Sans:ital,wght@0,400..700;1,400..700&display=swap"
          rel="stylesheet"
        />
      </head>
      <body>
        <Providers>
          <a className="skip-link" href="#content">
            Skip to content
          </a>
          <Header />
          <TickerTape />
          <div id="content" tabIndex={-1}>
            {children}
          </div>
          <footer className="site-footer">
            <div className="wrap footer-inner">
              <Logo />
              <div className="footer-note">
                <span>Prediction market demo — play money only</span>
                <span className="sep">·</span>
                <span>Not financial advice</span>
                <Link href="/how-it-works">How it works</Link>
                <Link href="/privacy">Privacy</Link>
                <Link href="/contact">Contact</Link>
                <ShortcutsToggle />
              </div>
            </div>
          </footer>
          <ConnectionStatus />
          <AuthModal />
          <CommandPalette />
        </Providers>
      </body>
    </html>
  );
}
