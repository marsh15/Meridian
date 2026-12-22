"use client";

import { useCallback, useEffect, useRef, useState, type PointerEvent } from "react";

/* Escape to close, body scroll lock, a short exit animation before the
   caller actually unmounts the modal, and the keyboard behavior
   aria-modal="true" promises: Tab cycles inside the dialog, and focus
   returns to the trigger on close. Attach the returned ref to the
   [role="dialog"] element and spread `overlayProps` on the backdrop.

   Two modals can overlap for a moment (the palette opens sign-in while it
   fades out), so the scroll lock is counted and a closing modal leaves focus
   alone when another one already has it. */
let locks = 0;

/* Safari doesn't focus a button when it is clicked, so the opener has to be
   remembered from the press itself. A key press means focus is the truth. */
let pressed: HTMLElement | null = null;
if (typeof document !== "undefined") {
  document.addEventListener(
    "pointerdown",
    (e) => {
      pressed = e.target instanceof Element ? e.target.closest("button, a[href]") : null;
    },
    true,
  );
  document.addEventListener("keydown", () => (pressed = null), true);
}

function opener(): HTMLElement | null {
  if (typeof document === "undefined") return null;
  const active = document.activeElement;
  return active instanceof HTMLElement && active !== document.body ? active : pressed;
}

function lockScroll() {
  if (locks++ === 0) document.body.style.overflow = "hidden";
}
function unlockScroll() {
  if (--locks === 0) document.body.style.overflow = "";
}

export function useModalLifecycle(onClose: () => void) {
  const [closing, setClosing] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  /* read while rendering: by the time effects run, autoFocus has moved focus
     into the dialog and the opener is no longer known */
  const [trigger] = useState(opener);

  const close = useCallback(() => {
    if (closing) return;
    setClosing(true);
    timer.current = setTimeout(onClose, 190);
  }, [closing, onClose]);

  useEffect(() => {
    /* a dialog without an autoFocus field still has to take focus */
    if (!dialogRef.current?.contains(document.activeElement)) focusables()[0]?.focus();

    function focusables(): HTMLElement[] {
      const root = dialogRef.current;
      if (!root) return [];
      return [...root.querySelectorAll<HTMLElement>(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), ' +
        'textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      )].filter((el) => el.offsetParent !== null || el === document.activeElement);
    }

    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") close();
      if (e.key === "Tab" && dialogRef.current) {
        const items = focusables();
        if (items.length === 0) return;
        const first = items[0];
        const last = items[items.length - 1];
        const active = document.activeElement;
        const inside = dialogRef.current.contains(active);
        if (e.shiftKey && (!inside || active === first)) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && (!inside || active === last)) {
          e.preventDefault();
          first.focus();
        }
      }
    }

    window.addEventListener("keydown", onKey);
    lockScroll();
    return () => {
      window.removeEventListener("keydown", onKey);
      unlockScroll();
      const active = document.activeElement;
      if (!active || active === document.body || !active.closest('[role="dialog"], dialog[open]'))
        trigger?.focus?.();
    };
  }, []);

  /* clear any pending unmount only on real teardown, never mid-close */
  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current);
  }, []);

  /* on press, not click: a text selection that starts in a field and ends on
     the backdrop would otherwise close the form and lose what was typed */
  const overlayProps = {
    onPointerDown: (e: PointerEvent) => {
      if (e.target === e.currentTarget && e.button === 0) close();
    },
  };

  return { closing, close, dialogRef, overlayProps };
}
