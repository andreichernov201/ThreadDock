import { THUMBNAIL_JPEG_BYTES } from "../hpke_vault.mjs";

// Only small, visible, ordinary still images are eligible for background
// originals. Large images and videos get a preview after an explicit open.
export const BACKFILL_MAX_FILE = 1024 * 1024;
export const BACKFILL_MAX_BYTES = 16 * 1024 * 1024;
export const BACKFILL_MAX_ITEMS = 16;
const maxPixels = 12 * 1024 * 1024;
const maxSide = 4096;

export function backgroundPhoto(mime, size) {
  return ["image/jpeg", "image/png"].includes(mime) && Number.isSafeInteger(size) && size > 0 && size <= BACKFILL_MAX_FILE;
}

// Reject oversized or unknown image headers before invoking an image decoder.
// This also keeps compressed, unusually large photographs out of background work.
export function photoDimensions(bytes, mime) {
  if (!(bytes instanceof Uint8Array)) return null;
  const data = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let width, height;
  if (mime === "image/png") {
    if (bytes.length < 24 || data.getUint32(0) !== 0x89504e47 || data.getUint32(4) !== 0x0d0a1a0a ||
      data.getUint32(8) !== 13 || data.getUint32(12) !== 0x49484452) return null;
    width = data.getUint32(16);
    height = data.getUint32(20);
  } else if (mime === "image/jpeg") {
    if (bytes[0] !== 255 || bytes[1] !== 216) return null;
    let offset = 2;
    while (offset + 3 < bytes.length) {
      if (bytes[offset++] !== 255) return null;
      while (offset < bytes.length && bytes[offset] === 255) offset++;
      const marker = bytes[offset++];
      if (marker === 0xda || marker === 0xd9 || offset + 2 > bytes.length) return null;
      const size = data.getUint16(offset);
      if (size < 2 || offset + size > bytes.length) return null;
      if ([0xc0, 0xc1, 0xc2].includes(marker)) {
        if (size < 8) return null;
        height = data.getUint16(offset + 3);
        width = data.getUint16(offset + 5);
        break;
      }
      offset += size;
    }
  }
  if (!(width > 0 && height > 0 && width <= maxSide && height <= maxSide && width * height <= maxPixels)) return null;
  return { width, height };
}

function imageSize(source) {
  return [source.videoWidth || source.naturalWidth || source.width, source.videoHeight || source.naturalHeight || source.height];
}
const encode = (canvas, type, quality) => new Promise(resolve => canvas.toBlob(resolve, type, quality));

// JPEG is the persisted wire format; reduce quality then dimensions to fit
// its small bound. Local fallback remains a bounded still, never the source.
export async function encodePreview(source, signal) {
  const [width, height] = imageSize(source);
  if (!(width > 0 && height > 0)) return null;
  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d");
  if (!context) return null;
  function draw(maximum) {
    const scale = Math.min(1, maximum / Math.max(width, height));
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    context.fillStyle = "#fff";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(source, 0, 0, canvas.width, canvas.height);
  }
  try {
    signal?.throwIfAborted();
    // Snapshot once, synchronously, before the user can close the full player.
    draw(320);
    for (const quality of [.72, .46, .26]) {
      const file = await encode(canvas, "image/jpeg", quality);
      signal?.throwIfAborted();
      if (file?.type === "image/jpeg" && file.size <= THUMBNAIL_JPEG_BYTES) return file;
    }
    const reduced = document.createElement("canvas");
    reduced.width = Math.max(1, Math.round(canvas.width * .55));
    reduced.height = Math.max(1, Math.round(canvas.height * .55));
    try {
      reduced.getContext("2d").drawImage(canvas, 0, 0, reduced.width, reduced.height);
      const file = await encode(reduced, "image/jpeg", .42);
      signal?.throwIfAborted();
      if (file?.type === "image/jpeg" && file.size <= THUMBNAIL_JPEG_BYTES) return file;
    } finally { reduced.width = reduced.height = 0; }
    const local = await encode(canvas, "image/webp", .65);
    signal?.throwIfAborted();
    return local && local.size <= 80 * 1024 ? local : null;
  } finally { canvas.width = canvas.height = 0; }
}

export async function backgroundPreview(file, signal) {
  if (!(file instanceof Blob) || !backgroundPhoto(file.type, file.size) || typeof createImageBitmap !== "function") return null;
  const bytes = new Uint8Array(await file.slice(0, 65536).arrayBuffer());
  signal.throwIfAborted();
  const dimensions = photoDimensions(bytes, file.type);
  bytes.fill(0);
  if (!dimensions) return null;
  const scale = Math.min(1, 320 / Math.max(dimensions.width, dimensions.height));
  const bitmap = await createImageBitmap(file, { resizeWidth: Math.max(1, Math.round(dimensions.width * scale)),
    resizeHeight: Math.max(1, Math.round(dimensions.height * scale)), resizeQuality: "medium" });
  try {
    signal.throwIfAborted();
    return await encodePreview(bitmap, signal);
  } finally { bitmap.close(); }
}
