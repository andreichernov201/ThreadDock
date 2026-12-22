import { Decrypter, identityToRecipient } from "age-encryption";
import { parseEnvelope, publicKeyFingerprint } from "./vault_wire.mjs";

export { ciphertextBytes, sameFields } from "./vault_wire.mjs";

export async function decodeEnvelope(identity, ciphertext, maxBytes) {
  if (!(ciphertext instanceof Uint8Array) || ciphertext.length > maxBytes) {
    throw new Error("Invalid encrypted envelope");
  }
  const decrypter = new Decrypter();
  decrypter.addIdentity(identity);
  return parseEnvelope(await decrypter.decrypt(ciphertext));
}

export async function recipientFingerprint(identity) {
  return publicKeyFingerprint(await identityToRecipient(identity));
}
