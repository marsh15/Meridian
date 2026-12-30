"use client";

import { useSyncExternalStore } from "react";

/* Small per-browser switches (shortcuts, ticker motion). localStorage can be
   missing or throw (private windows), so the choice also lives in memory. */
const memory = new Map<string, boolean>();
const CHANGED = "meridian:pref";

function read(name: string): boolean {
  if (memory.has(name)) return memory.get(name)!;
  try {
    return localStorage.getItem(`meridian:${name}`) !== "off";
  } catch {
    return true;
  }
}

function subscribe(cb: () => void) {
  window.addEventListener(CHANGED, cb);
  return () => window.removeEventListener(CHANGED, cb);
}

export function usePref(name: "shortcuts" | "ticker"): [boolean, () => void] {
  const on = useSyncExternalStore(subscribe, () => read(name), () => true);
  return [
    on,
    () => {
      memory.set(name, !on);
      try {
        localStorage.setItem(`meridian:${name}`, on ? "off" : "on");
      } catch {
        /* memory holds it for this page */
      }
      window.dispatchEvent(new Event(CHANGED));
    },
  ];
}
