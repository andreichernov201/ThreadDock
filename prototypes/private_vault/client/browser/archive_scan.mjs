import { calendarKey } from "./archive_data.mjs";

const eventLimit = 32_768;
const scanPageLimit = 768;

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
  for (let attempt = 0; attempt < 4; attempt++) {
    await pace(signal);
    signal.throwIfAborted();
    const page = await model.next();
    signal.throwIfAborted();
    if (page.status !== "rate_limited") return page;
    if (attempt < 3) await delay(3500, signal);
  }
  return { status: "rate_limited" };
}

// Accumulate only identifiers, categorical counts and day buckets. The
// underlying bounded views discard plaintext when the scan advances.
export function archiveTotals() {
  const events = new Set(), media = new Set(), days = new Map(), categories = new Map();
  let expires = Infinity;
  function collect(data, deadline) {
    expires = Math.min(expires, deadline);
    for (const event of data.events) {
      if (events.has(event.id)) continue;
      if (events.size >= eventLimit) return false;
      events.add(event.id);
      const day = calendarKey(event.occurred_at);
      days.set(day, (days.get(day) ?? 0) + 1);
      categories.set(event.category, (categories.get(event.category) ?? 0) + 1);
    }
    for (const row of data.gallery) {
      if (!row.available) continue;
      const id = row.attachment.attachment_id ?? row.attachment.id ?? row.version.id + ":" + row.index;
      if (media.has(id)) continue;
      if (media.size >= eventLimit) return false;
      media.add(id);
    }
    return true;
  }
  return {
    collect,
    result(complete) {
      return { complete, expires, days: new Map(days), categories: new Map(categories), events: events.size, media: media.size };
    },
  };
}

export async function scanArchive(model, {
  pace, signal, step, mode, budget = scanPageLimit,
}) {
  for (let index = 0; index < Math.min(budget, scanPageLimit); index++) {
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
