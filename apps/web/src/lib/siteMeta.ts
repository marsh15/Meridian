import type { Metadata } from "next";

/* Link previews need absolute URLs. Render sets RENDER_EXTERNAL_URL, and
   CORS_ORIGINS already names the deployed origin everywhere else. Prerendered
   pages read them during `next build`, so the Dockerfile passes both in. */
export function siteUrl(): URL {
  const candidates = [process.env.RENDER_EXTERNAL_URL, process.env.CORS_ORIGINS?.split(",")[0]];
  for (const c of candidates) {
    if (c && URL.canParse(c.trim())) return new URL(c.trim());
  }
  return new URL("http://localhost:3001");
}

/* Page title and link preview together, so they can't drift apart. Next
   replaces the parent's openGraph object whole, hence the repeated fields. */
export function pageMeta(title: string, description: string, path?: string): Metadata {
  return {
    title,
    description,
    ...(path ? { alternates: { canonical: path } } : {}),
    openGraph: {
      title,
      description,
      type: "website",
      siteName: "Meridian",
      images: [OG_IMAGE],
      ...(path ? { url: path } : {}),
    },
    twitter: { card: "summary_large_image", title, description, images: [OG_IMAGE.url] },
  };
}

export const OG_IMAGE = {
  url: "/opengraph-image",
  width: 1200,
  height: 630,
  alt: "Meridian, a play-money prediction market",
};

/* For generateMetadata: the API's answer, or why there is none. */
export async function fetchForMeta(path: string): Promise<{ body: unknown; missing: boolean }> {
  const base = process.env.MERIDIAN_API_URL ?? "http://127.0.0.1:8393";
  try {
    const res = await fetch(`${base}${path}`, {
      next: { revalidate: 30 },
      signal: AbortSignal.timeout(3_000), // a slow API must not hold the page
    });
    return { body: res.ok ? await res.json() : null, missing: res.status === 404 };
  } catch {
    return { body: null, missing: false };
  }
}
