"use client";

import { useSyncExternalStore } from "react";
import { useStreamLive } from "@/hooks/useMarketStream";

function subscribe(cb: () => void) {
  window.addEventListener("online", cb);
  window.addEventListener("offline", cb);
  return () => {
    window.removeEventListener("online", cb);
    window.removeEventListener("offline", cb);
  };
}

export function useOnline(): boolean {
  return useSyncExternalStore(subscribe, () => navigator.onLine, () => true);
}

/* Every page shows prices, so every page says when they may be old. */
export default function ConnectionStatus() {
  const online = useOnline();
  const live = useStreamLive();
  const message = !online
    ? "You're offline. Prices may be out of date, and orders won't go through."
    : !live
      ? "Reconnecting to live prices. What you see may be out of date."
      : "";
  return (
    <div className="conn-status" aria-live="polite">
      {message && <p>{message}</p>}
    </div>
  );
}
