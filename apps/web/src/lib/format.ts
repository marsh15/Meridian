export function fmtVol(cents: number): string {
  const v = cents / 100;
  if (v >= 1_000_000) return `$${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `$${Math.round(v / 1_000)}K`;
  return `$${Math.round(v)}`;
}

export function fmtMoney(cents: number): string {
  return `$${(cents / 100).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function fmtDate(iso: string): string {
  return new Date(iso).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

/* 24h move with a direction that isn't only a color; no move has none */
export function changeLabel(cents: number): { dir: "up" | "down" | "flat"; text: string } {
  if (cents === 0) return { dir: "flat", text: "0¢" };
  return cents > 0
    ? { dir: "up", text: `▲ ${cents}¢` }
    : { dir: "down", text: `▼ ${-cents}¢` };
}

/* Markets close at 23:59 UTC on the day the creator picked. In local time that
   is already the next day east of UTC, so show the UTC date. */
export function fmtCloseDate(iso: string): string {
  return new Date(iso).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

export function timeAgo(iso: string): string {
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export const CATEGORIES = [
  "Politics", "Economics", "Crypto", "Tech", "Science", "Culture", "Sports", "Weather",
];
