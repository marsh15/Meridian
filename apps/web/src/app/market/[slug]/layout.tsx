import type { Metadata } from "next";
import type { ReactNode } from "react";
import { fetchForMeta, pageMeta } from "@/lib/siteMeta";

/* Server wrapper so market pages get a real title + link preview instead
   of the site default — the page itself is a client component. The API
   fetch happens at request time; if it's unreachable (or during a build
   with no stack running) the fallback title keeps rendering working. */

export async function generateMetadata({
  params,
}: {
  params: Promise<{ slug: string }>;
}): Promise<Metadata> {
  const { slug } = await params;
  const path = encodeURIComponent(slug);
  const { body, missing } = await fetchForMeta(`/api/markets/${path}`);
  const m = (
    body as {
      market?: { question?: string; price?: number; category?: string; status?: string; outcome?: string };
    } | null
  )?.market;
  if (m?.question) {
    const state =
      m.status === "resolved"
        ? `Resolved ${m.outcome === "yes" ? "YES" : "NO"}`
        : m.status === "cancelled"
          ? "Cancelled and refunded"
          : `The crowd puts YES at ${m.price}%`;
    return pageMeta(
      m.question,
      `${state} · ${m.category} · play-money prediction market on Meridian`,
      `/market/${path}`,
    );
  }
  return missing
    ? { title: "Market not found", robots: { index: false } }
    : { title: "Market" };
}

export default function MarketLayout({ children }: { children: ReactNode }) {
  return children;
}
