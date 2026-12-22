"use client";

import { useEffect, useRef, useState } from "react";
import {
  motion,
  useMotionValue,
  useReducedMotion,
  useSpring,
  useTransform,
} from "motion/react";

/* A price/balance that tweens between values as ticks and fills land,
   flashing its direction. Still under reduced motion. */

export function AnimatedNumber({
  value,
  format,
  className,
  flash = false,
}: {
  value: number;
  format: (v: number) => string;
  className?: string;
  /** flash the text color toward up/down on change */
  flash?: boolean;
}) {
  const reduce = useReducedMotion();
  const mv = useMotionValue(value);
  // damping >= 2 * sqrt(stiffness): any less and the number swings past its
  // target, showing for a moment money the trader doesn't have
  const spring = useSpring(mv, { stiffness: 140, damping: 24 });
  const text = useTransform(spring, (v) => format(v));
  const [dir, setDir] = useState<"up" | "down" | null>(null);
  const prev = useRef(value);

  useEffect(() => {
    mv.set(value);
    if (value === prev.current) return;
    if (flash) {
      setDir(value > prev.current ? "up" : "down");
      const t = setTimeout(() => setDir(null), 650);
      prev.current = value;
      return () => clearTimeout(t);
    }
    prev.current = value;
  }, [value, mv, flash]);

  const cls = `${className ?? ""} ${dir ? `tick-${dir}` : ""}`.trim();
  if (reduce) return <span className={cls}>{format(value)}</span>;
  return <motion.span className={cls}>{text}</motion.span>;
}
