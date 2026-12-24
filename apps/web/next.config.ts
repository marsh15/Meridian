import path from "node:path";
import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // real pnpm workspace now: the contracts package is TS source, so Next
  // transpiles it, and file tracing roots at the repo (workspace) root.
  // standalone bundles a self-contained server for the deploy image.
  output: "standalone",
  transpilePackages: ["@meridian/contracts"],
  outputFileTracingRoot: path.join(__dirname, "../../"),
  experimental: {
    // Next drops a proxied request after 30 s by default, which cut off every
    // AI generation slower than that while the model kept running (and
    // billing). Above the API's own bound: LLM_TIMEOUT_S (240 at most) plus
    // source retrieval (12). Streams ping every 15 s, well inside it.
    proxyTimeout: 300_000,
  },
  async rewrites() {
    // API + SSE live on the FastAPI service in dev and behind the same
    // origin in prod deployments — no CORS in the browser's path.
    // Rewrites are resolved by `next build` and baked into the output, so
    // MERIDIAN_API_URL must be set when building (or running `next dev`);
    // setting it when a built server starts has no effect. The default is
    // the API loopback the single-container image binds.
    const api = process.env.MERIDIAN_API_URL ?? "http://127.0.0.1:8393";
    return [{ source: "/api/:path*", destination: `${api}/api/:path*` }];
  },
  async headers() {
    // Next's dev server (HMR, react-refresh) needs eval; production keeps
    // the strict script policy
    const dev = process.env.NODE_ENV === "development";
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
          { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
          // browsers ignore HSTS over plain http, so local `next start` is
          // unaffected; production is https-only (Render terminates TLS)
          ...(dev
            ? []
            : [{ key: "Strict-Transport-Security", value: "max-age=31536000; includeSubDomains" }]),
          {
            // self for everything; fonts from Google's CDN (layout.tsx);
            // script 'unsafe-inline' because Next hydration injects inline
            // scripts without a nonce in standalone mode
            key: "Content-Security-Policy",
            value: [
              "default-src 'self'",
              `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
              "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
              "font-src 'self' https://fonts.gstatic.com",
              "img-src 'self' data:",
              "connect-src 'self'",
              "object-src 'none'",
              "base-uri 'self'",
              "form-action 'self'",
              "frame-ancestors 'none'",
            ].join("; "),
          },
        ],
      },
    ];
  },
};

export default nextConfig;
