import type { ReactNode } from "react";
import { pageMeta } from "@/lib/siteMeta";

export const metadata = pageMeta(
  "Categories",
  "Every prediction market on Meridian by category, from politics and economics to science and sports.",
  "/categories",
);

export default function Layout({ children }: { children: ReactNode }) {
  return children;
}
