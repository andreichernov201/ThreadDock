import { decodeEnvelope } from "./envelope.mjs";
import { openHpkePairedRecord } from "./hpke_vault.mjs";
import { PAIRED_PROOF_BYTES, pairedProofAnswer, readPairedRef } from "./paired_proof_wire.mjs";
import { recoveryRecipients } from "./private_keyset.mjs";
import { ciphertextBytes, publicKeyFingerprint } from "./vault_wire.mjs";

export async function openPairedChallenge({ keys, wire, expected, now }) {
  try {
    const recipients = await recoveryRecipients(keys);
    const [record, attachment] = await Promise.all([
      publicKeyFingerprint(recipients.record),
      publicKeyFingerprint(recipients.attachment),
    ]);
    const ref = readPairedRef(wire, expected, { record, attachment }, now);
    const [recordAnswer, attachmentValue] = await Promise.all([
      openHpkePairedRecord({
        keyPair: keys.recordKeyPair,
        ciphertext: ciphertextBytes({ ciphertext: wire.ciphertexts.record }, PAIRED_PROOF_BYTES),
        ref,
      }),
      decodeEnvelope(
        keys.attachmentIdentity,
        ciphertextBytes({ ciphertext: wire.ciphertexts.attachment }, PAIRED_PROOF_BYTES),
        PAIRED_PROOF_BYTES,
      ),
    ]);
    return {
      ref: ref.scope,
      answers: { record: recordAnswer, attachment: pairedProofAnswer(attachmentValue, ref, "attachment") },
    };
  } catch {
    throw new Error("Cannot confirm private vault keys");
  }
}
