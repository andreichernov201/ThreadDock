function delay(milliseconds, signal) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const abort = () => {
      clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", abort);
      resolve();
    }, milliseconds);
    signal.addEventListener("abort", abort, { once: true });
  });
}

// Keep interactive control/media requests within the same server quota. This
// is a client courtesy, not an authorization or quota override.
export function archivePacer() {
  let available = 11, sampled = performance.now();
  return async (signal) => {
    for (;;) {
      const now = performance.now();
      available = Math.min(11, available + (now - sampled) / 2600);
      sampled = now;
      if (available >= 1) {
        available--;
        return;
      }
      await delay(Math.ceil((1 - available) * 2600), signal);
    }
  };
}

export async function archivePage(model, pace, signal) {
  let remaining = 15;
  for (let attempt = 0; ; attempt++) {
    await pace(signal);
    signal.throwIfAborted();
    const page = await model.next();
    signal.throwIfAborted();
    const seconds = page.retryAfter ?? 3.5;
    if (page.status !== "rate_limited" || attempt >= 3 || !Number.isFinite(seconds)
        || seconds < 1 || seconds > remaining) return page;
    remaining -= seconds;
    await delay(seconds * 1000, signal);
  }
}

export async function scanArchive(model, {
  pace, signal, step, mode, budget = Infinity,
}) {
  for (let index = 0; index < budget; index++) {
    const page = await archivePage(model, pace, signal);
    if (page.status !== "loaded") return { page, incomplete: true };
    const stop = step(page, index);
    if (stop || !page.more) return { page, incomplete: Boolean(stop || page.more) };
    if (page.windowFull) {
      if (mode === "feed" || !model.nextWindow()) return { page, incomplete: true };
    }
  }
  return { incomplete: true };
}
