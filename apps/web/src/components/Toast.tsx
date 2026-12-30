"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { usePathname } from "next/navigation";
import { AnimatePresence, motion } from "motion/react";

export type ShowToast = (msg: string, isError?: boolean) => void;

const ToastContext = createContext<ShowToast | null>(null);
const SUCCESS_MS = 4_000;

/* One toast for the whole site. The live region is always in the page, because
   screen readers miss a region that arrives together with its text. A success
   fades by itself; an error stays until it is dismissed or replaced. */
export function ToastProvider({ children }: { children: ReactNode }) {
  const [toast, setToast] = useState<{ id: number; msg: string; isError: boolean } | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const nextId = useRef(0);
  const pathname = usePathname();

  const show = useCallback<ShowToast>((msg, isError = false) => {
    if (timer.current) clearTimeout(timer.current);
    setToast({ id: ++nextId.current, msg, isError });
    timer.current = isError ? null : setTimeout(() => setToast(null), SUCCESS_MS);
  }, []);

  /* an error belongs to the page it happened on */
  useEffect(() => setToast((t) => (t?.isError ? null : t)), [pathname]);

  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current);
  }, []);

  return (
    <ToastContext.Provider value={show}>
      {children}
      <div className="toast-region" role="status">
        <AnimatePresence mode="wait">
          {toast && (
            <motion.div
              key={toast.id}
              className={`toast ${toast.isError ? "error" : ""}`}
              initial={{ y: 14, opacity: 0, scale: 0.98 }}
              animate={{ y: 0, opacity: 1, scale: 1 }}
              exit={{ y: 6, opacity: 0, transition: { duration: 0.12 } }}
              transition={{ type: "spring", stiffness: 420, damping: 32 }}
            >
              <span>{toast.msg}</span>
              {toast.isError && (
                <button className="toast-x" onClick={() => setToast(null)}>
                  Dismiss
                </button>
              )}
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    </ToastContext.Provider>
  );
}

export function useToast(): ShowToast {
  const show = useContext(ToastContext);
  if (!show) throw new Error("useToast outside ToastProvider");
  return show;
}
