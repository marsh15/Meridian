import type { Metadata } from "next";
import { fetchForMeta, pageMeta } from "./siteMeta";

/* Shared by /u/id/[id] and the older /u/[name] links; both name the id URL as
   the canonical one, because a display name can change. */
export async function profileMeta(apiPath: string): Promise<Metadata> {
  const { body, missing } = await fetchForMeta(apiPath);
  const user = (body as { user?: { id?: number; displayName?: string } } | null)?.user;
  if (user?.displayName) {
    return pageMeta(
      user.displayName,
      `${user.displayName}'s open positions, recent trades and results on Meridian, a play-money prediction market.`,
      `/u/id/${user.id}`,
    );
  }
  return missing
    ? { title: "Trader not found", robots: { index: false } }
    : { title: "Trader profile" };
}
