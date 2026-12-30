"use client";

import { usePref } from "@/lib/prefs";

/* Single-key shortcuts (/, B, S, Y, N) can clash with speech input and
   screen readers, so they can be switched off (WCAG 2.1.4). */
export default function ShortcutsToggle() {
  const [on, toggle] = usePref("shortcuts");
  return (
    <button className="footer-toggle" onClick={toggle} aria-pressed={on}>
      Single-key shortcuts: {on ? "on" : "off"}
    </button>
  );
}
