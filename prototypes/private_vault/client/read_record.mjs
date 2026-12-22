import { decodeEnvelope, recipientFingerprint, sameFields } from "./envelope.mjs";

const format = "threaddock.private-record.v2";
const refFields = ["vault_id", "record_id", "key_epoch", "consent_epoch", "recipient_fingerprint", "expires_at"];
const maxEnvelopeBytes = 64 * 1024 + 4096;

// expected is the client's requested vault/record context, not a second copy of
// the untrusted envelope. Do not expose partial decoded content on errors.
export async function readMessage({ identity, ciphertext, expected, ownerId }) {
  try {
    const value = await decodeEnvelope(identity, ciphertext, maxEnvelopeBytes);
    if (
      value.format !== format ||
      value.kind !== "message" ||
      !sameFields(value.ref, expected, refFields) ||
      value.ref.recipient_fingerprint !== await recipientFingerprint(identity) ||
      value.capture.owner_id !== ownerId
    ) {
      throw new Error();
    }
    return value.capture;
  } catch {
    throw new Error("Cannot open private vault record");
  }
}
