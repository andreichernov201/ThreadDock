const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true });

export function hasFields(value, fields) {
  return (
    value && typeof value === "object" && !Array.isArray(value) &&
    Object.keys(value).length === fields.length && fields.every((name) => Object.hasOwn(value, name))
  );
}

export function sameFields(actual, expected, fields) {
  return hasFields(actual, fields) && fields.every((name) => Object.hasOwn(expected, name) && actual[name] === expected[name]);
}

export function ciphertextBytes(wire, maxBytes = 64 * 1024 + 4096) {
  if (typeof wire.ciphertext !== "string" || wire.ciphertext.length > 4 * Math.ceil(maxBytes / 3)) {
    throw new Error("Invalid encrypted envelope");
  }
  return Uint8Array.from(atob(wire.ciphertext), (character) => character.charCodeAt(0));
}

export function parseEnvelope(bytes) {
  return JSON.parse(decoder.decode(bytes));
}

export async function publicKeyFingerprint(publicKey) {
  const digest = await crypto.subtle.digest("SHA-256", encoder.encode(publicKey));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export function sealInfo(domain, fields) {
  return encoder.encode("ThreadDock vault HPKE v1\0" + JSON.stringify([domain, ...fields]));
}
