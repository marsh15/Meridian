import type { Metadata } from "next";
import type { ReactNode } from "react";

/* private to whoever is signed in: nothing for a search engine */
export const metadata: Metadata = { title: "Portfolio", robots: { index: false } };

export default function Layout({ children }: { children: ReactNode }) {
  return children;
}
