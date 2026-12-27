import { decodeEnvelope, recipientFingerprint } from "./envelope.mjs";
import { recordCapture } from "./vault_format.mjs";

const maxEnvelopeBytes = 64 * 1024 + 4096;

// expected is the client's requested vault/record context, not a second copy of
// the untrusted envelope. Do not expose partial decoded content on errors.
export async function readMessage({ identity, ciphertext, expected, ownerId }) {
  try {
    const value = await decodeEnvelope(identity, ciphertext, maxEnvelopeBytes);
    return recordCapture(value, expected, await recipientFingerprint(identity), ownerId);
  } catch {
    throw new Error("Cannot open private vault record");
  }
}
