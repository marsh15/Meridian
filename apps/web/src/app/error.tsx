"use client";

import { useEffect } from "react";
import Link from "next/link";
import { useOnline } from "@/components/ConnectionStatus";
import { reportCrash } from "@/lib/reportCrash";

/* The page's own code didn't load (connection lost on the way, or a deploy
   replaced the files this tab knew) or crashed. Without this Next shows a
   blank "Application error". The header and ticker stay. */

/* one automatic reload, so a page that is really broken can't loop */
const RELOADED = "meridian:reloaded-at";

function mayReload(): boolean {
  try {
    const last = Number(sessionStorage.getItem(RELOADED) ?? 0);
    if (Date.now() - last < 30_000) return false;
    sessionStorage.setItem(RELOADED, String(Date.now()));
    return true;
  } catch {
    return false; // no storage to remember it in: leave it to the button
  }
}

const isLoadFailure = (e: Error) =>
  e.name === "ChunkLoadError" || /loading (css )?chunk/i.test(e.message);

export default function PageError({ error }: { error: Error & { digest?: string } }) {
  const online = useOnline();
  const loadFailure = isLoadFailure(error);

  useEffect(() => {
    if (loadFailure && online && mayReload()) window.location.reload();
  }, [loadFailure, online]);

  /* a dropped connection or a new deploy is not a bug; anything else is */
  useEffect(() => {
    if (!loadFailure) reportCrash(error);
  }, [loadFailure, error]);

  return (
    <main className="wrap notfound">
      <h1>{loadFailure ? "This page didn't load" : "Something went wrong here"}</h1>
      <p>
        {!online
          ? "You're offline. It will load when your connection is back."
          : loadFailure
            ? "The connection dropped, or Meridian was just updated. Reload to carry on."
            : "The page hit an error. Your account and positions are not affected."}
      </p>
      <div className="notfound-actions">
        <button className="btn btn-primary" onClick={() => window.location.reload()}>
          Reload the page
        </button>
        <Link className="btn-ghost" href="/">
          Back to markets
        </Link>
      </div>
    </main>
  );
}
