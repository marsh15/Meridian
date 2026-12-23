"use client";

import { useEffect } from "react";
import { reportCrash } from "@/lib/reportCrash";

/* The frame around every page broke, so error.tsx had nothing to stand in.
   It replaces the whole document: no header, fonts or stylesheet to rely on. */
export default function GlobalError({ error }: { error: Error & { digest?: string } }) {
  useEffect(() => reportCrash(error), [error]);
  return (
    <html lang="en">
      <body style={{ font: "16px/1.5 system-ui, sans-serif", margin: "15vh auto", maxWidth: 480, padding: "0 20px" }}>
        <title>Something went wrong · Meridian</title>
        <h1>Meridian hit an error</h1>
        <p>Your account and positions are not affected.</p>
        <button style={{ font: "inherit", padding: "10px 18px" }} onClick={() => window.location.assign("/")}>
          Reload Meridian
        </button>
      </body>
    </html>
  );
}
