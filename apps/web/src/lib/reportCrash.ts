/* Tell the exchange that a page broke, so someone finds out. Only the kind of
   page and the type of error are sent: a message or an address can carry a
   name, a question or what someone typed (privacy page). */

const PAGES = ["market", "u", "portfolio", "leaderboard", "categories"];

export function crashReport(pathname: string, error: Error) {
  const first = pathname.split("/")[1] ?? "";
  return {
    page: first === "" ? "home" : PAGES.includes(first) ? first : "other",
    error: /^[A-Za-z]{1,40}$/.test(error.name) ? error.name : "Error",
  };
}

export function reportCrash(error: Error): void {
  // never throws and never retries: the visitor has a broken page already
  try {
    void fetch("/api/client-errors", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(crashReport(window.location.pathname, error)),
      credentials: "omit",
      keepalive: true,
    }).catch(() => {});
  } catch {
    /* nothing left to do */
  }
}
