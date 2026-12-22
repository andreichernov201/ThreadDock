import { hasFields, sameFields, sealInfo } from "./vault_wire.mjs";

const recordFormat = "threaddock.private-record.v2";
const proofFormat = "threaddock.private-vault.key-proof.v1";
const recordFields = ["vault_id", "record_id", "key_epoch", "consent_epoch", "recipient_fingerprint", "expires_at"];
const proofFields = ["challenge_id", "owner_id", "vault_id", "purpose", "key_epoch", "consent_epoch", "expires_at"];
export function isOpaqueId(value) {
  return typeof value === "string" && value.length === 32 && /^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$/.test(value);
}
const digest = (value) => typeof value === "string" && value.length === 64 && /^[0-9a-f]{64}$/.test(value);
const whole = (value, min) => Number.isSafeInteger(value) && value >= min;

export function validRecordRef(ref) {
  return hasFields(ref, recordFields) &&
    isOpaqueId(ref.vault_id) && isOpaqueId(ref.record_id) && whole(ref.key_epoch, 1) && whole(ref.consent_epoch, 1) &&
    digest(ref.recipient_fingerprint) && (ref.expires_at === null || whole(ref.expires_at, 1));
}

export function recordSealInfo(ref, ownerId) {
  if (!whole(ownerId, 1) || !validRecordRef(ref)) throw new Error();
  return sealInfo(recordFormat, [ownerId, ...recordFields.map((name) => ref[name])]);
}

export function recordCapture(value, expected, fingerprint, ownerId) {
  if (
    value.format !== recordFormat || value.kind !== "message" ||
    !sameFields(value.ref, expected, recordFields) ||
    value.ref.recipient_fingerprint !== fingerprint || value.capture?.owner_id !== ownerId
  ) {
    throw new Error();
  }
  return value.capture;
}

export function challengeRef(wire, expected, now) {
  const ref = wire.ref;
  if (
    !hasFields(ref, proofFields) || !whole(ref.owner_id, 1) || !whole(ref.key_epoch, 0) ||
    !whole(ref.consent_epoch, 0) || !whole(ref.expires_at, 1) || !whole(now, 1) ||
    !isOpaqueId(ref.vault_id) || !isOpaqueId(ref.challenge_id) ||
    !["enroll", "recover"].includes(ref.purpose) || !(ref.expires_at > now) ||
    expected.owner_id !== ref.owner_id || expected.purpose !== ref.purpose ||
    Object.entries(expected).some(([field, value]) => ref[field] !== value)
  ) {
    throw new Error();
  }
  return ref;
}

export function challengeSealInfo(ref) {
  return sealInfo(proofFormat, proofFields.map((name) => ref[name]));
}

export function challengeAnswer(value, expected) {
  if (
    value.format !== proofFormat || !sameFields(value.ref, expected, proofFields) ||
    typeof value.answer !== "string" || value.answer.length !== 43 || !/^[0-9A-Za-z_-]{43}$/.test(value.answer)
  ) {
    throw new Error();
  }
  return value.answer;
}
