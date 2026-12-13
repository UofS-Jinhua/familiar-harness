/**
 * Run *load* every *ms* milliseconds while the page can be seen, and at once when it comes back into view.
 * A hidden page (minimized, another tab, the window behind others on some systems) asks the server nothing:
 * the folder's status alone starts six git processes each time. Returns the function that stops it.
 */
export function pollWhileVisible(load: () => void, ms: number): () => void {
  const tick = () => { if (!document.hidden) load(); };
  const timer = setInterval(tick, ms);
  document.addEventListener("visibilitychange", tick);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", tick);
  };
}
