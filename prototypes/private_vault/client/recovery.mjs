import { identityToRecipient } from "age-encryption";
import { ciphertextBytes, decodeEnvelope, sameFields } from "./envelope.mjs";

const proofFormat = "threaddock.private-vault.key-proof.v1";
const recoveryFormat = "threaddock.private-vault.recovery.v1";
const keyContextFields = ["owner_id", "vault_id", "key_epoch"];
const refFields = ["challenge_id", ...keyContextFields, "purpose", "consent_epoch", "expires_at"];
const maxKeyFileBytes = 8192;

export async function openKeyChallenge({ identity, wire, expected, now }) {
  try {
    const ref = wire.ref;
    if (
      Object.entries(expected).some(([field, value]) => ref[field] !== value) ||
      !(ref.expires_at > now)
    ) {
      throw new Error();
    }
    const value = await decodeEnvelope(identity, ciphertextBytes(wire, maxKeyFileBytes), maxKeyFileBytes);
    if (
      value.format !== proofFormat ||
      !sameFields(value.ref, ref, refFields) ||
      typeof value.answer !== "string" ||
      !/^[0-9A-Za-z_-]{43}$/.test(value.answer)
    ) {
      throw new Error();
    }
    return value.answer;
  } catch {
    throw new Error("Cannot confirm private vault key");
  }
}

// The returned bytes contain a private key. Only the owner can save or transfer
// them; they are never sent to the server by these functions.
export async function exportRecovery(identity, context) {
  const publicKey = await identityToRecipient(identity);
  return new TextEncoder().encode(JSON.stringify({
    format: recoveryFormat,
    context,
    identity,
    recipient: publicKey,
  }));
}

export async function importRecovery(bytes, expected) {
  try {
    if (!(bytes instanceof Uint8Array) || bytes.length > maxKeyFileBytes) {
      throw new Error();
    }
    const value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
    if (
      value.format !== recoveryFormat ||
      !sameFields(value.context, expected, keyContextFields) ||
      await identityToRecipient(value.identity) !== value.recipient
    ) {
      throw new Error();
    }
    return value.identity;
  } catch {
    throw new Error("Cannot import private vault recovery file");
  }
}
