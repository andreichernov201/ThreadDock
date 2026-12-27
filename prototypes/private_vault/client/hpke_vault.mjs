import { Aes128Gcm, CipherSuite, DhkemX25519HkdfSha256, HkdfSha256 } from "@hpke/core";
import { PAIRED_PROOF_BYTES, pairedProofAnswer, pairedProofInfo } from "./paired_proof_wire.mjs";
import { challengeAnswer, challengeRef, challengeSealInfo, recordCapture, recordSealInfo } from "./vault_format.mjs";
import { ciphertextBytes, parseEnvelope, publicKeyFingerprint } from "./vault_wire.mjs";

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
