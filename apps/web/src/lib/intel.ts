import { ApiError } from "@/lib/api";

/* The API's messages for these are written for people; the exceptions are
   the ones that are about this browser or this deployment. */
export function intelErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return "Your session ended. Sign in and try again.";
    if (err.status === 503 && err.message.includes("LLM_BASE_URL"))
      return "AI features are turned off on this site.";
    // a proxy's error page has no JSON message
    if (err.status >= 500 && err.message === "Request failed")
      return "The AI request failed on the way. Try again.";
    return err.message;
  }
  if (err instanceof TypeError) return "Couldn't reach the server. Check your connection.";
  return "Something went wrong. Try again.";
}

/* limits and "nothing happened in this range" don't change by asking again */
export function canRetry(err: unknown): boolean {
  return !(err instanceof ApiError && [401, 409, 429].includes(err.status));
}

export type ProsePart = string | number;

/* "Rates fell [1, 2]." → ["Rates fell ", 1, 2, "."]; numbers without a
   matching source are dropped */
export function splitCitations(prose: string, known: ReadonlySet<number>): ProsePart[] {
  const parts: ProsePart[] = [];
  let at = 0;
  for (const m of prose.matchAll(/\s*\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]/g)) {
    if (m.index > at) parts.push(prose.slice(at, m.index));
    for (const n of m[1].split(",").map(Number)) if (known.has(n)) parts.push(n);
    at = m.index + m[0].length;
  }
  if (at < prose.length) parts.push(prose.slice(at));
  return parts;
}
