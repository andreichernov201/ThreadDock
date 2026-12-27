import { Decrypter } from "age-encryption";
import { recipientFingerprint, sameFields } from "./envelope.mjs";

const format = "threaddock.private-attachment.v1";
const refFields = ["vault_id", "record_id", "key_epoch", "consent_epoch", "recipient_fingerprint", "expires_at"];
const maxHeader = 4096;
const ageBlock = 64 * 1024;
const maxInputBlock = 4 * ageBlock;

function ciphertextLimit(plainLimit) {
  const framed = plainLimit + maxHeader + 4;
  return framed + 16 * 1024 + 64 * (Math.floor(framed / ageBlock) + 1);
}

function limitedCiphertext(stream, bytes, signal) {
  let total = 0;
  return stream.pipeThrough(new TransformStream({
    transform(chunk, controller) {
      if (!(chunk instanceof Uint8Array) || chunk.length > maxInputBlock || total + chunk.length > bytes) {
        throw new Error("Ciphertext exceeded its admitted size");
      }
      total += chunk.length;
      controller.enqueue(chunk);
    },
    flush() {
      if (total !== bytes) throw new Error("Ciphertext is incomplete");
    },
  }), { signal });
}

function buffered(reader) {
  let pending = new Uint8Array(0);
  return {
    async take(length) {
      const out = new Uint8Array(length);
      let offset = 0;
      while (offset < length) {
        if (!pending.length) {
          const part = await reader.read();
          if (part.done) throw new Error("Attachment header is incomplete");
          pending = part.value;
        }
        const count = Math.min(length - offset, pending.length);
        out.set(pending.subarray(0, count), offset);
        pending = pending.subarray(count);
        offset += count;
      }
      return out;
    },
    async *rest() {
      if (pending.length) yield pending;
      for (;;) {
        const part = await reader.read();
        if (part.done) break;
        yield part.value;
      }
    },
  };
}

// The consumer stages bytes privately and makes them visible only on close.
// An abort discards staged data. Reading a valid prefix does not publish a file.
export async function readAttachment({
  identity, ciphertext, ciphertextSize, expected, ownerId, parentId, maxBytes, staging,
}) {
  const abort = new AbortController();
  const writer = staging.getWriter();
  let reader, started = false;
  try {
    if (
      !Number.isSafeInteger(maxBytes) || maxBytes < 0 ||
      !Number.isSafeInteger(ciphertextSize) || ciphertextSize < 1 ||
      ciphertextSize > ciphertextLimit(maxBytes) ||
      expected.recipient_fingerprint !== await recipientFingerprint(identity)
    ) {
      throw new Error("Attachment is outside the expected scope");
    }
    const decrypter = new Decrypter();
    decrypter.addIdentity(identity);
    const bounded = limitedCiphertext(ciphertext, ciphertextSize, abort.signal);
    started = true;
    const plain = await decrypter.decrypt(bounded);
    reader = plain.getReader();
    const input = buffered(reader);
    const headerSize = new DataView((await input.take(4)).buffer).getUint32(0);
    if (headerSize < 1 || headerSize > maxHeader) throw new Error("Invalid attachment header size");
    const header = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(await input.take(headerSize)));
    if (
      header.format !== format ||
      !sameFields(header.ref, expected, refFields) ||
      header.media.owner_id !== ownerId ||
      header.media.parent_id !== parentId ||
      !Number.isSafeInteger(header.media.size) ||
      header.media.size < 0 || header.media.size > maxBytes ||
      typeof header.media.filename !== "string" ||
      typeof header.media.mime_type !== "string" ||
      typeof header.media.protected !== "boolean" ||
      typeof header.media.ephemeral !== "boolean"
    ) {
      throw new Error("Attachment context does not match");
    }
    let remaining = header.media.size;
    for await (const part of input.rest()) {
      if (part.length > remaining) throw new Error("Attachment exceeded its authenticated plaintext size");
      remaining -= part.length;
      await writer.write(part);
    }
    if (remaining !== 0) throw new Error("Authenticated plaintext is incomplete");
    // EOF here means Typage has accepted age's final authenticated block.
    await writer.close();
    return header.media;
  } catch {
    abort.abort();
    await Promise.allSettled([reader?.cancel(), writer.abort(), started ? undefined : ciphertext.cancel()]);
    throw new Error("Cannot verify private attachment");
  } finally {
    reader?.releaseLock();
    writer.releaseLock();
  }
}
