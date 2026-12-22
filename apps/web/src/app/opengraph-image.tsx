import { ImageResponse } from "next/og";

/* The card shown when a Meridian link is shared. Drawn once, at build time. */
export const size = { width: 1200, height: 630 };
export const contentType = "image/png";
export const alt = "Meridian, a play-money prediction market";

export default function OpenGraphImage() {
  return new ImageResponse(
    (
      <div
        style={{
          width: "100%",
          height: "100%",
          display: "flex",
          flexDirection: "column",
          justifyContent: "space-between",
          padding: 80,
          background: "#F5F1E8",
          color: "#191512",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 24, fontSize: 44 }}>
          <div style={{ display: "flex", borderRadius: 16, background: "#2747C4" }}>
            <svg width="72" height="72" viewBox="0 0 32 32">
              <path d="M8 16l8-8 8 8-8 8z" fill="#FFFDF8" />
            </svg>
          </div>
          Meridian
        </div>
        <div style={{ display: "flex", flexDirection: "column", fontSize: 104, lineHeight: 1.05 }}>
          <span>Trade on what</span>
          <span style={{ color: "#2747C4" }}>happens next.</span>
        </div>
        <div style={{ display: "flex", fontSize: 34, color: "#4C4438" }}>
          A prediction market with play money
        </div>
      </div>
    ),
    size,
  );
}
