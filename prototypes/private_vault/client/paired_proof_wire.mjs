import { challengeRef } from "./vault_format.mjs";
import { hasFields, sameFields, sealInfo } from "./vault_wire.mjs";

const format = "threaddock.private-vault.paired-key-proof.v1";
const scopeFields = ["challenge_id", "owner_id", "vault_id", "purpose", "key_epoch", "consent_epoch", "expires_at"];
const refFields = ["scope", "record_fingerprint", "attachment_fingerprint"];
const answerFields = ["format", "ref", "role", "answer"];
export const PAIRED_PROOF_BYTES = 8192;

export function readPairedRef(wire, expected, fingerprints, now) {
  const ref = wire.ref;
  if (
    !hasFields(ref, refFields) || !hasFields(wire.ciphertexts, ["record", "attachment"]) ||
    ref.record_fingerprint !== fingerprints.record || ref.attachment_fingerprint !== fingerprints.attachment
  ) {
    throw new Error();
  }
  challengeRef({ ref: ref.scope }, expected, now);
  return ref;
}

export function pairedProofInfo(ref, role) {
  return sealInfo(format, [
    ...scopeFields.map((field) => ref.scope[field]),
    role,
    ref.record_fingerprint,
    ref.attachment_fingerprint,
  ]);
}

export function pairedProofAnswer(value, expected, role) {
  if (
    !hasFields(value, answerFields) || value.format !== format || value.role !== role ||
    !hasFields(value.ref, refFields) || !sameFields(value.ref.scope, expected.scope, scopeFields) ||
    value.ref.record_fingerprint !== expected.record_fingerprint ||
    value.ref.attachment_fingerprint !== expected.attachment_fingerprint ||
    typeof value.answer !== "string" || value.answer.length !== 43 || !/^[0-9A-Za-z_-]{43}$/.test(value.answer)
  ) {
    throw new Error();
  }
  return value.answer;
}
