import { exportRecordPrivateKey, importRecordPrivateKey, publicRecordKey } from "./hpke_vault.mjs";
import {
  ageRecoveryRecipient,
  matchesRecoveryContext,
  openRecoveryFile,
  recoveryContext,
  sealRecoveryFile,
} from "./recovery_file.mjs";
import { hasFields, publicKeyFingerprint } from "./vault_wire.mjs";

const format = "threaddock.private-vault.recovery.v3";
const attachmentFamily = "age-pq-v1";
const recordFamily = "hpke-x25519-v1";
const keySlots = ["attachment", "record"];

function accountRecipients(value) {
  if (!hasFields(value, keySlots)) throw new Error();
  const { attachment, record } = value;
  if (
    ![attachment, record].every((key) => typeof key === "string" && key.length > 0 && key.length <= 4096)
  ) {
    throw new Error();
  }
  return { attachment, record };
}

export async function recoveryRecipients(
  { attachmentIdentity, recordKeyPair },
) {
  const [attachment, record] = await Promise.all([
    ageRecoveryRecipient(attachmentIdentity),
    publicRecordKey(recordKeyPair.publicKey),
  ]);
  return { attachment, record };
}

function encodePrivateKey(bytes) {
  return btoa(String.fromCharCode(...bytes));
}

async function restoreRecordKey(encoded) {
  if (
    typeof encoded !== "string" || encoded.length !== 44 ||
    !/^[0-9A-Za-z+/]{43}=$/.test(encoded)
  ) {
    throw new Error();
  }
  const bytes = Uint8Array.from(atob(encoded), (char) => char.charCodeAt(0));
  try {
    if (encodePrivateKey(bytes) !== encoded) throw new Error();
    return await importRecordPrivateKey(bytes);
  } finally {
    bytes.fill(0);
  }
}

async function exportVerifiedRecordKey(privateKey, recipient) {
  const bytes = await exportRecordPrivateKey(privateKey);
  try {
    const verified = await importRecordPrivateKey(bytes);
    if (await publicRecordKey(verified.publicKey) !== recipient) {
      throw new Error("Invalid private vault record key pair");
    }
    return encodePrivateKey(bytes);
  } finally {
    bytes.fill(0);
  }
}

export async function exportRecoveryBundle({ keys, context }) {
  const scope = recoveryContext(context);
  const { attachmentIdentity, recordKeyPair: { privateKey, publicKey } } = keys;
  const recipients = await recoveryRecipients({
    attachmentIdentity,
    recordKeyPair: { publicKey },
  });
  const [attachmentHash, recordHash] = await Promise.all(
    keySlots.map((slot) => publicKeyFingerprint(recipients[slot])),
  );
  const sealed = await sealRecoveryFile({
    format,
    context: scope,
    keys: {
      attachment: {
        family: attachmentFamily,
        fingerprint: attachmentHash,
        identity: attachmentIdentity,
      },
      record: {
        family: recordFamily,
        fingerprint: recordHash,
        private_key: await exportVerifiedRecordKey(
          privateKey,
          recipients.record,
        ),
      },
    },
  });
  return { ...sealed, recipients };
}

// Both recipients come from the verified account, never the imported file.
export async function importRecoveryBundle(
  { backup, code, context, recipients },
) {
  try {
    const scope = recoveryContext(context);
    const expected = accountRecipients(recipients);
    const value = await openRecoveryFile(backup, code);
    if (
      !hasFields(value, ["format", "context", "keys"]) ||
      value.format !== format ||
      !matchesRecoveryContext(value.context, scope) ||
      !hasFields(value.keys, keySlots)
    ) {
      throw new Error();
    }
    const { attachment, record } = value.keys;
    if (
      !hasFields(attachment, ["family", "fingerprint", "identity"]) ||
      attachment.family !== attachmentFamily ||
      !hasFields(record, ["family", "fingerprint", "private_key"]) ||
      record.family !== recordFamily
    ) {
      throw new Error();
    }
    const keys = {
      attachmentIdentity: attachment.identity,
      recordKeyPair: await restoreRecordKey(record.private_key),
    };
    const derived = await recoveryRecipients(keys);
    for (const slot of keySlots) {
      if (
        derived[slot] !== expected[slot] ||
        await publicKeyFingerprint(derived[slot]) !==
          value.keys[slot].fingerprint
      ) {
        throw new Error();
      }
    }
    return keys;
  } catch {
    throw new Error("Cannot import private vault recovery file");
  }
}
