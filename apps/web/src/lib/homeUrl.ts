/* The home page's search and category live in its URL: a filtered list can be
   shared, and Back returns to it. */
export function homeHref({ category, q }: { category?: string; q?: string }): string {
  const params = new URLSearchParams();
  if (category && category !== "All") params.set("category", category);
  if (q?.trim()) params.set("q", q.trim());
  const qs = params.toString();
  return qs ? `/?${qs}` : "/";
}
