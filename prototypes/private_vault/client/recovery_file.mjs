import { Decrypter, Encrypter, identityToRecipient } from "age-encryption";
import { isOpaqueId } from "./vault_format.mjs";
import { hasFields, parseEnvelope, sameFields } from "./vault_wire.mjs";

export const MAX_RECOVERY_FILE_BYTES = 8192;
const contextFields = ["owner_id", "vault_id", "key_epoch"];
const alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ";
const codeLength = 28;
const codePattern = new RegExp("^[" + alphabet + "]{" + codeLength + "}$");
const workFactor = 15;
// Check the profile before allocating KDF memory. Typage authenticates the file.
const recoveryHeader = new RegExp(
  "^age-encryption\\.org/v1\n-> scrypt [A-Za-z0-9+/]{22} " + workFactor +
    "\n[A-Za-z0-9+/]{43}\n--- [A-Za-z0-9+/]{43}\n",
);

export function recoveryContext(value) {
  if (!hasFields(value, contextFields)) {
    throw new Error("Invalid private vault recovery context");
  }
  const { owner_id, vault_id, key_epoch } = value;
  if (
    !Number.isSafeInteger(owner_id) || owner_id < 1 ||
    !isOpaqueId(vault_id) || !Number.isSafeInteger(key_epoch) ||
    key_epoch < 1
  ) {
    throw new Error("Invalid private vault recovery context");
  }
  return { owner_id, vault_id, key_epoch };
}

export function matchesRecoveryContext(actual, expected) {
  return sameFields(actual, expected, contextFields);
}

export function ageRecoveryRecipient(identity) {
  if (
    typeof identity !== "string" || identity.length > 256 ||
    !identity.startsWith("AGE-SECRET-KEY-PQ-1")
  ) {
    throw new Error("Invalid private vault attachment identity");
  }
  return identityToRecipient(identity);
}

function normalizeCode(code) {
  if (
    typeof code !== "string" || code.length > 128 ||
    /[^\x20-\x7e\t\n\r]/.test(code)
  ) throw new Error();
  const normalized = code.toUpperCase().replace(/[-\s]/g, "");
  if (!codePattern.test(normalized)) throw new Error();
  return normalized;
}

// The caller keeps code on the client. Only the encrypted bytes may leave it.
export async function sealRecoveryFile(value) {
  const random = crypto.getRandomValues(new Uint8Array(codeLength));
  const code = Array.from(random, (byte) => alphabet[byte & 31]).join("");
  random.fill(0);
  const clear = new TextEncoder().encode(JSON.stringify(value));
  try {
    const encrypter = new Encrypter();
    encrypter.setScryptWorkFactor(workFactor);
    encrypter.setPassphrase(code);
    const backup = await encrypter.encrypt(clear);
    if (backup.length > MAX_RECOVERY_FILE_BYTES) {
      throw new Error("Private recovery file is too large");
    }
    return { backup, code: code.match(/.{4}/g).join("-") };
  } finally {
    clear.fill(0);
  }
}

export async function openRecoveryFile(backup, code) {
  if (
    !(backup instanceof Uint8Array) ||
    backup.length > MAX_RECOVERY_FILE_BYTES
  ) throw new Error();
  // Check and decrypt the same buffer even if the caller changes its copy.
  const sealed = Uint8Array.from(backup);
  if (
    !recoveryHeader.test(new TextDecoder().decode(sealed.subarray(0, 192)))
  ) throw new Error();
  const decrypter = new Decrypter();
  decrypter.addPassphrase(normalizeCode(code));
  const clear = await decrypter.decrypt(sealed);
  try {
    return parseEnvelope(clear);
  } finally {
    clear.fill(0);
  }
}
