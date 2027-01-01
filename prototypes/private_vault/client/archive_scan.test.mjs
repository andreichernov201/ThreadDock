import assert from "node:assert/strict";
import { test } from "node:test";
import { metricIndex } from "./browser/archive_metrics.mjs";
import { archivePage, scanArchive } from "./browser/archive_scan.mjs";
import { ACCOUNT_TIMELINE_WINDOW_PAGES, TIMELINE_CIPHERTEXT_BYTES, timelineWindowFull } from "./timeline_page.mjs";

const pace = async () => {};

test("a full archive scan visits each bounded window and never claims partial completion", async () => {
  let index = 0, windows = 0;
  const pages = [
    { status: "loaded", more: true, windowFull: true },
    { status: "loaded", more: true, windowFull: true },
    { status: "loaded", more: false, windowFull: false },
  ];
  const view = { next: async () => pages[index++], nextWindow: () => { windows++; return true; } };
  const signal = new AbortController().signal;
  assert.equal((await scanArchive(view, { pace, signal, mode: "feed", step: () => {} })).incomplete, true);
  assert.equal(index, 1);
  assert.equal(windows, 0);
  index = 0;
  assert.equal((await scanArchive(view, { pace, signal, mode: "stats", step: () => {} })).incomplete, false);
  assert.equal(index, 3);
  assert.equal(windows, 2);
});

test("cancelled scans do not publish their last response", async () => {
  const abort = new AbortController();
  const view = { next: async () => {
    abort.abort();
    return { status: "loaded", more: false };
  } };
  let steps = 0;
  await assert.rejects(scanArchive(view, {
    pace, signal: abort.signal, mode: "search", step: () => { steps++; },
  }), { name: "AbortError" });
  assert.equal(steps, 0);
});

test("canonical source IDs deduplicate statistics across windows and preserve first expiry", () => {
  const stats = metricIndex();
  const event = { id: "legacy:17", occurred_at: 1700000000, category: "edited" };
  const media = { available: true, attachment: { id: "saved-1" }, version: { id: "version-1" }, index: 0 };
  assert.equal(stats.collect({ events: [event], gallery: [media] }, 1700000100), true);
  assert.equal(stats.collect({ events: [event, { ...event, id: "record:18", category: "deleted" }], gallery: [media] }, 1700000200), true);
  const report = stats.result(false);
  assert.equal(report.complete, false);
  assert.equal(report.expires, 1700000100);
  assert.equal(report.activity.size, 2);
  assert.equal(report.files.size, 1);
  assert.equal(report.activity.get("legacy:17").kind, "edited");
  assert.equal(report.activity.get("record:18").kind, "deleted");
});

test("owner scan reserves a full page within its 6 MiB bound and paired view remains at 8 pages", () => {
  const capacity = 6 * 1024 * 1024;
  assert.equal(timelineWindowFull(9, capacity - TIMELINE_CIPHERTEXT_BYTES, true), false);
  assert.equal(timelineWindowFull(9, capacity - TIMELINE_CIPHERTEXT_BYTES + 1, true), true);
  assert.equal(timelineWindowFull(ACCOUNT_TIMELINE_WINDOW_PAGES, 0, true), true);
  assert.equal(timelineWindowFull(8, 0, false), true);
});

test("more than 768 pages are counted to genuine end of history", async () => {
  let index = 0, windows = 0, count = 0;
  const view = { next: async () => ({ status: "loaded", more: ++index < 1000, windowFull: index % 8 === 0 }),
    nextWindow: () => { windows++; return true; } };
  const result = await scanArchive(view, { pace, signal: new AbortController().signal,
    mode: "stats", step: () => { count++; } });
  assert.equal(result.incomplete, false);
  assert.equal(count, 1000);
  assert.equal(windows, 124);
});


test("timeline admission waits for the real hint and refuses delays above its budget", async () => {
  let attempts = 0;
  const signal = new AbortController().signal;
  const start = performance.now();
  const model = { next: async () => ++attempts === 1 ? { status: "rate_limited", retryAfter: 1 } : { status: "loaded" } };
  assert.equal((await archivePage(model, pace, signal)).status, "loaded");
  assert.equal(attempts, 2);
  assert.ok(performance.now() - start >= 990);
  attempts = 0;
  const wait = { next: async () => { attempts++; return { status: "rate_limited", retryAfter: 16 }; } };
  assert.equal((await archivePage(wait, pace, signal)).retryAfter, 16);
  assert.equal(attempts, 1);
});

test("cancelled timeline admission never sends another page", async () => {
  const controller = new AbortController();
  let attempts = 0;
  const model = { next: async () => { attempts++; setTimeout(() => controller.abort(), 20); return { status: "rate_limited", retryAfter: 5 }; } };
  await assert.rejects(archivePage(model, pace, controller.signal), { name: "AbortError" });
  assert.equal(attempts, 1);
});
