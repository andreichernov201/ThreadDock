import assert from "node:assert/strict";
import { test } from "node:test";
import { archiveTotals, scanArchive } from "./browser/archive_scan.mjs";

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
  const stats = archiveTotals();
  const event = { id: "legacy:17", occurred_at: 1700000000, category: "edited" };
  const media = { available: true, attachment: { id: "saved-1" }, version: { id: "version-1" }, index: 0 };
  assert.equal(stats.collect({ events: [event], gallery: [media] }, 1700000100), true);
  assert.equal(stats.collect({ events: [event, { ...event, id: "record:18", category: "deleted" }], gallery: [media] }, 1700000200), true);
  const report = stats.result(false);
  assert.equal(report.complete, false);
  assert.equal(report.expires, 1700000100);
  assert.equal(report.events, 2);
  assert.equal(report.media, 1);
  assert.equal(report.categories.get("edited"), 1);
  assert.equal(report.categories.get("deleted"), 1);
});
