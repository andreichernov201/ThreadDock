import { Aes128Gcm, CipherSuite, DhkemX25519HkdfSha256, HkdfSha256 } from "@hpke/core";
import { PAIRED_PROOF_BYTES, pairedProofAnswer, pairedProofInfo } from "./paired_proof_wire.mjs";
import { challengeAnswer, challengeRef, challengeSealInfo, recordCapture, recordSealInfo, validRecordRef } from "./vault_format.mjs";
import { ciphertextBytes, parseEnvelope, publicKeyFingerprint, sealInfo, hasFields } from "./vault_wire.mjs";

const suite = new CipherSuite({ kem: new DhkemX25519HkdfSha256(), kdf: new HkdfSha256(), aead: new Aes128Gcm() });
const magic = new TextEncoder().encode("TDHPKE\x01");
const keyPrefix = "hpke-x25519-v1:";
const encapsulationBytes = 32;
const overhead = magic.length + encapsulationBytes + 16;
const recordLimit = 64 * 1024 + overhead;

export function generateRecordKey() {
  return suite.kem.generateKeyPair();
}

export async function publicRecordKey(publicKey) {
  if (publicKey?.type !== "public" || publicKey.algorithm?.name !== "X25519") {
    throw new Error("Invalid private vault HPKE key");
  }
  const raw = new Uint8Array(await suite.kem.serializePublicKey(publicKey));
  if (raw.length !== 32) throw new Error("Invalid private vault HPKE key");
  const encoded = btoa(String.fromCharCode(...raw)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  return keyPrefix + encoded;
}

// Only the client uses these bytes, as input to its protected recovery file.
export async function exportRecordPrivateKey(privateKey) {
  if (privateKey?.type !== "private" || privateKey.algorithm?.name !== "X25519") {
    throw new Error("Invalid private vault HPKE key");
  }
  const raw = new Uint8Array(await suite.kem.serializePrivateKey(privateKey));
  if (raw.length !== 32) throw new Error("Invalid private vault HPKE key");
  return raw;
}

export async function importRecordPrivateKey(raw) {
  if (!(raw instanceof Uint8Array) || raw.length !== 32) {
    throw new Error("Invalid private vault HPKE key");
  }
  const privateKey = await suite.kem.deserializePrivateKey(raw);
  // Read x from the native key imported from private bytes, not from a file field.
  const { x } = await crypto.subtle.exportKey("jwk", privateKey);
  const publicKey = await crypto.subtle.importKey("jwk", { kty: "OKP", crv: "X25519", x }, "X25519", true, []);
  return { privateKey, publicKey };
}

async function openEnvelope(privateKey, ciphertext, maxBytes, info) {
  if (
    !(ciphertext instanceof Uint8Array) || ciphertext.length <= overhead || ciphertext.length > maxBytes ||
    !magic.every((byte, index) => byte === ciphertext[index])
  ) {
    throw new Error();
  }
  const start = magic.length;
  const end = start + encapsulationBytes;
  const context = await suite.createRecipientContext({
    recipientKey: privateKey,
    enc: ciphertext.slice(start, end),
    info,
  });
  return parseEnvelope(await context.open(ciphertext.slice(end)));
}

export async function openHpkeChallenge({ keyPair, wire, expected, now }) {
  try {
    const ref = challengeRef(wire, expected, now);
    const limit = 8192;
    const value = await openEnvelope(keyPair.privateKey, ciphertextBytes(wire, limit), limit, challengeSealInfo(ref));
    return challengeAnswer(value, ref);
  } catch {
    throw new Error("Cannot confirm private vault key");
  }
}

export async function openHpkePairedRecord({ keyPair, ciphertext, ref }) {
  const value = await openEnvelope(keyPair.privateKey, ciphertext, PAIRED_PROOF_BYTES, pairedProofInfo(ref, "record"));
  return pairedProofAnswer(value, ref, "record");
}

export async function readHpkeMessage({ keyPair, ciphertext, expected, ownerId }) {
  try {
    const fingerprint = await publicKeyFingerprint(await publicRecordKey(keyPair.publicKey));
    if (expected.recipient_fingerprint !== fingerprint) {
      throw new Error();
    }
    const value = await openEnvelope(keyPair.privateKey, ciphertext, recordLimit, recordSealInfo(expected, ownerId));
    return recordCapture(value, expected, fingerprint, ownerId);
  } catch {
    throw new Error("Cannot open private vault record");
  }
}

export const THUMBNAIL_FORMAT = "threaddock.private-thumbnail.v1";
export const THUMBNAIL_BYTES = 16 * 1024;
export const THUMBNAIL_JPEG_BYTES = 10 * 1024;
async function thumbnailInfo(keyPair, parentRef, attachmentRef, ownerId) {
  const fingerprint = await publicKeyFingerprint(await publicRecordKey(keyPair.publicKey));
  if (!Number.isSafeInteger(ownerId) || ownerId < 1 || !validRecordRef(parentRef) || !validRecordRef(attachmentRef) ||
    parentRef.recipient_fingerprint !== fingerprint || parentRef.record_id === attachmentRef.record_id ||
    ["vault_id", "key_epoch", "consent_epoch", "expires_at"].some(name => parentRef[name] !== attachmentRef[name])) throw new Error();
  return sealInfo(THUMBNAIL_FORMAT, [ownerId, parentRef.vault_id, parentRef.record_id,
    attachmentRef.record_id, parentRef.key_epoch, parentRef.consent_epoch, fingerprint, parentRef.expires_at]);
}
function validJpeg(bytes) {
  return bytes.length >= 4 && bytes.length <= THUMBNAIL_JPEG_BYTES && bytes[0] === 255 && bytes[1] === 216 &&
    bytes.at(-2) === 255 && bytes.at(-1) === 217;
}
export async function readHpkeThumbnail({ keyPair, ciphertext, parentRef, attachmentRef, ownerId }) {
  const info = await thumbnailInfo(keyPair, parentRef, attachmentRef, ownerId);
  const value = await openEnvelope(keyPair.privateKey, ciphertext, THUMBNAIL_BYTES, info);
  if (!hasFields(value, ["format", "mime", "data"]) || value.format !== THUMBNAIL_FORMAT || value.mime !== "image/jpeg" ||
    typeof value.data !== "string" || value.data.length > THUMBNAIL_BYTES || !/^[A-Za-z0-9+/]+={0,2}$/.test(value.data)) throw new Error();
  const bytes = Uint8Array.from(atob(value.data), c => c.charCodeAt(0));
  if (!validJpeg(bytes)) throw new Error();
  return new Blob([bytes], { type: "image/jpeg" });
}

// A client-generated thumbnail is sealed to the same existing record key
// and exact parent/attachment scope. The server receives ciphertext only.
export async function sealHpkeThumbnail({ keyPair, file, parentRef, attachmentRef, ownerId }) {
  if (!(file instanceof Blob) || file.type !== "image/jpeg" || file.size > THUMBNAIL_JPEG_BYTES) throw new Error();
  const info = await thumbnailInfo(keyPair, parentRef, attachmentRef, ownerId);
  const jpeg = new Uint8Array(await file.arrayBuffer());
  let plain;
  try {
    if (!validJpeg(jpeg)) throw new Error();
    plain = new TextEncoder().encode(JSON.stringify({ format: THUMBNAIL_FORMAT, mime: "image/jpeg", data: btoa(String.fromCharCode(...jpeg)) }));
    const sender = await suite.createSenderContext({ recipientPublicKey: keyPair.publicKey, info });
    const sealed = new Uint8Array(await sender.seal(plain)), enc = new Uint8Array(sender.enc);
    const result = new Uint8Array(magic.length + enc.length + sealed.length);
    result.set(magic); result.set(enc, magic.length); result.set(sealed, magic.length + enc.length);
    if (result.length > THUMBNAIL_BYTES) throw new Error();
    return result;
  } finally { jpeg.fill(0); plain?.fill(0); }
}
