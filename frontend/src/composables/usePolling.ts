import { onUnmounted } from "vue";

// Single abstraction replacing the dashboard's hand-rolled setTimeout poll chains
// (pollEval, kit-list refresh). Uses a recursive timeout (not setInterval) so a slow
// tick can't pile up, supports a variable interval per tick, and stops automatically
// on component unmount.
//
//   const poll = usePolling(async () => {
//     const d = await api.get<EvaluationStatus>("/api/evaluation/status");
//     return d.in_progress ? 4000 : null;  // ms until next tick, or null to stop
//   });
//   poll.start();
//
// The callback returns the delay (ms) before the next run, or null/undefined to stop.
//
// While the tab is hidden, a due tick waits instead of running, and runs as soon as
// the tab is visible again: a background tab doesn't poll the server through a long
// scoring drain, and the user still sees fresh state the moment they come back.

export function usePolling(tick: () => Promise<number | null | undefined>) {
  let timer: ReturnType<typeof setTimeout> | null = null;
  let running = false;
  let dueWhileHidden = false;

  function clear(): void {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    dueWhileHidden = false;
  }

  function due(): void {
    timer = null;
    if (document.hidden) {
      dueWhileHidden = true;
      return;
    }
    void loop();
  }

  function onVisibilityChange(): void {
    if (!document.hidden && running && dueWhileHidden) {
      dueWhileHidden = false;
      void loop();
    }
  }

  async function loop(): Promise<void> {
    if (!running) return;
    let next: number | null | undefined = null;
    try {
      next = await tick();
    } catch {
      next = null; // a thrown tick stops the loop; caller decides retries via the delay
    }
    if (!running) return;
    if (next && next > 0) {
      timer = setTimeout(due, next);
    } else {
      running = false;
    }
  }

  function start(): void {
    if (running) return; // a loop is already active
    running = true;
    void loop();
  }

  function stop(): void {
    running = false;
    clear();
  }

  function isRunning(): boolean {
    return running;
  }

  document.addEventListener("visibilitychange", onVisibilityChange);
  onUnmounted(() => {
    stop();
    document.removeEventListener("visibilitychange", onVisibilityChange);
  });
  return { start, stop, isRunning };
}
