import { ImageResponse } from "next/og";

/* iOS home-screen icon: a PNG, square (iOS rounds it) */
export const size = { width: 180, height: 180 };
export const contentType = "image/png";

export default function AppleIcon() {
  return new ImageResponse(
    (
      <div style={{ width: "100%", height: "100%", display: "flex", background: "#2747C4" }}>
        <svg width="180" height="180" viewBox="0 0 32 32">
          <path d="M8 16l8-8 8 8-8 8z" fill="#FFFDF8" />
        </svg>
      </div>
    ),
    size,
  );
}
