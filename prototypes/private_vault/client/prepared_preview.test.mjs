import { test } from "node:test";
import assert from "node:assert/strict";
import { backgroundPhoto, photoDimensions, BACKFILL_MAX_FILE } from "./browser/prepared_preview.mjs";

function png(width, height) {
  const bytes = new Uint8Array(24), data = new DataView(bytes.buffer);
  data.setUint32(0, 0x89504e47); data.setUint32(4, 0x0d0a1a0a); data.setUint32(8, 13);
  data.setUint32(12, 0x49484452); data.setUint32(16, width); data.setUint32(20, height);
  return bytes;
}
function jpeg(width, height) {
  return Uint8Array.of(255, 216, 255, 192, 0, 8, 8, height >> 8, height & 255, width >> 8, width & 255, 1, 255, 217);
}
test("historical automatic preparation admits only small JPEG/PNG with bounded decoded dimensions", () => {
  assert.ok(backgroundPhoto("image/jpeg", BACKFILL_MAX_FILE));
  assert.ok(backgroundPhoto("image/png", 100));
  assert.ok(!backgroundPhoto("video/mp4", 100));
  assert.ok(!backgroundPhoto("image/jpeg", BACKFILL_MAX_FILE + 1));
  assert.ok(!backgroundPhoto("image/png", 0));
  assert.deepEqual(photoDimensions(png(2000, 3000), "image/png"), { width: 2000, height: 3000 });
  assert.deepEqual(photoDimensions(jpeg(1280, 720), "image/jpeg"), { width: 1280, height: 720 });
  assert.equal(photoDimensions(png(4096, 4096), "image/png"), null);
  assert.equal(photoDimensions(jpeg(320, 10000), "image/jpeg"), null);
  assert.equal(photoDimensions(png(160, 90), "image/jpeg"), null);
  assert.equal(photoDimensions(jpeg(160, 90).slice(0, 8), "image/jpeg"), null);
});
