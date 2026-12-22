import { Decrypter } from "age-encryption";

const format = "threaddock.private-record.v1";
const refFields = ["vault_id", "record_id", "key_epoch", "expires_at"];
const maxEnvelopeBytes = 64 * 1024 + 4096;

// expected is the client's requested vault/record context, not a second copy of
// the untrusted envelope. Do not expose partial decoded content on errors.
export async function readMessage({ identity, ciphertext, expected, ownerId }) {
  try {
    if (!(ciphertext instanceof Uint8Array) || ciphertext.length > maxEnvelopeBytes) {
      throw new Error();
    }
    const decrypter = new Decrypter();
    decrypter.addIdentity(identity);
    const clear = await decrypter.decrypt(ciphertext);
    const value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(clear));
    if (
      value.format !== format ||
      value.kind !== "message" ||
      Object.keys(value.ref).length !== refFields.length ||
      !refFields.every((name) => Object.hasOwn(expected, name) && value.ref[name] === expected[name]) ||
      value.capture.owner_id !== ownerId
    ) {
      throw new Error();
    }
    return value.capture;
  } catch {
    throw new Error("Cannot open private vault record");
  }
}
