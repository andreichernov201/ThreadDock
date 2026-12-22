import { identityToRecipient } from "age-encryption";
import { decodeEnvelope, sameFields } from "./envelope.mjs";

const format = "threaddock.private-record.v2";
const refFields = ["vault_id", "record_id", "key_epoch", "consent_epoch", "recipient_fingerprint", "expires_at"];
const maxEnvelopeBytes = 64 * 1024 + 4096;

// expected is the client's requested vault/record context, not a second copy of
// the untrusted envelope. Do not expose partial decoded content on errors.
export async function readMessage({ identity, ciphertext, expected, ownerId }) {
  try {
    const recipient = await identityToRecipient(identity);
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(recipient));
    const fingerprint = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
    const value = await decodeEnvelope(identity, ciphertext, maxEnvelopeBytes);
    if (
      value.format !== format ||
      value.kind !== "message" ||
      !sameFields(value.ref, expected, refFields) ||
      value.ref.recipient_fingerprint !== fingerprint ||
      value.capture.owner_id !== ownerId
    ) {
      throw new Error();
    }
    return value.capture;
  } catch {
    throw new Error("Cannot open private vault record");
  }
}
