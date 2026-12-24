import type { ReactNode } from "react";
import { pageMeta } from "@/lib/siteMeta";

export const metadata = pageMeta(
  "Leaderboard",
  "Meridian traders ranked by realized play-money profit.",
  "/leaderboard",
);

export default function Layout({ children }: { children: ReactNode }) {
  return children;
}
