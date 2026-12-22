import { Decrypter, identityToRecipient } from "age-encryption";

export async function decodeEnvelope(identity, ciphertext, maxBytes) {
  if (!(ciphertext instanceof Uint8Array) || ciphertext.length > maxBytes) {
    throw new Error("Invalid encrypted envelope");
  }
  const decrypter = new Decrypter();
  decrypter.addIdentity(identity);
  const bytes = await decrypter.decrypt(ciphertext);
  return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
}

export function sameFields(actual, expected, fields) {
  return (
    actual && typeof actual === "object" &&
    Object.keys(actual).length === fields.length &&
    fields.every((name) => Object.hasOwn(expected, name) && actual[name] === expected[name])
  );
}

export function ciphertextBytes(wire, maxBytes = 64 * 1024 + 4096) {
  if (typeof wire.ciphertext !== "string" || wire.ciphertext.length > 4 * Math.ceil(maxBytes / 3)) {
    throw new Error("Invalid encrypted envelope");
  }
  return Uint8Array.from(atob(wire.ciphertext), (character) => character.charCodeAt(0));
}

export async function recipientFingerprint(identity) {
  const recipient = await identityToRecipient(identity);
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(recipient));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}
