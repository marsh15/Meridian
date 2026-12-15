/* Leading + trailing throttle: the first call runs at once, calls inside the
   window collapse into one run at the window's end. Without the trailing run
   the last event of a burst is dropped until something else happens. */

export interface Throttled {
  (): void;
  cancel(): void;
}

export function throttleTrailing(
  fn: () => void,
  intervalMs: number,
  now: () => number = Date.now,
): Throttled {
  let last = -Infinity;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const run = () => {
    timer = null;
    last = now();
    fn();
  };

  const throttled = (() => {
    const wait = intervalMs - (now() - last);
    if (wait <= 0) {
      if (timer) clearTimeout(timer);
      run();
    } else if (!timer) {
      timer = setTimeout(run, wait);
    }
  }) as Throttled;

  throttled.cancel = () => {
    if (timer) clearTimeout(timer);
    timer = null;
  };
  return throttled;
}
