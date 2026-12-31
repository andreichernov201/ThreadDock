import { test } from "node:test";
import assert from "node:assert/strict";
import { Aes128Gcm, CipherSuite, DhkemX25519HkdfSha256, HkdfSha256 } from "@hpke/core";
import { generateRecordKey, publicRecordKey, readHpkeThumbnail, sealHpkeThumbnail, THUMBNAIL_FORMAT, THUMBNAIL_JPEG_BYTES } from "./hpke_vault.mjs";
import { publicKeyFingerprint, sealInfo } from "./vault_wire.mjs";

const encoder = new TextEncoder();
const suite = new CipherSuite({ kem: new DhkemX25519HkdfSha256(), kdf: new HkdfSha256(), aead: new Aes128Gcm() });

test("prepared thumbnail binds the exact owner, parent, child and recipient", async () => {
  const keyPair = await generateRecordKey(), recipient = await publicRecordKey(keyPair.publicKey);
  const fingerprint = await publicKeyFingerprint(recipient);
  const ownerId = 41;
  const parentRef = { vault_id: "8f21c6ff32e447099cd605813a6852aa", record_id: "00000000000040008000000000000001",
    key_epoch: 1, consent_epoch: 3, expires_at: null, recipient_fingerprint: fingerprint };
  const attachmentRef = { ...parentRef, record_id: "00000000000040008000000000000002", recipient_fingerprint: "f".repeat(64) };
  const info = sealInfo(THUMBNAIL_FORMAT, [ownerId, parentRef.vault_id, parentRef.record_id, attachmentRef.record_id,
    parentRef.key_epoch, parentRef.consent_epoch, fingerprint, null]);
  const sender = await suite.createSenderContext({ recipientPublicKey: keyPair.publicKey, info });
  const jpeg = Uint8Array.of(255, 216, 1, 2, 255, 217);
  const payload = encoder.encode(JSON.stringify({ format: THUMBNAIL_FORMAT, mime: "image/jpeg", data: Buffer.from(jpeg).toString("base64") }));
  const encrypted = new Uint8Array(await sender.seal(payload));
  const ciphertext = Uint8Array.from([...encoder.encode("TDHPKE\x01"), ...new Uint8Array(sender.enc), ...encrypted]);
  const args = { ownerId, keyPair, parentRef, attachmentRef, ciphertext };
  const blob = await readHpkeThumbnail(args);
  assert.equal(blob.type, "image/jpeg");
  assert.deepEqual(new Uint8Array(await blob.arrayBuffer()), jpeg);
  await assert.rejects(readHpkeThumbnail({ ...args, ownerId: ownerId + 1 }));
  await assert.rejects(readHpkeThumbnail({ ...args, attachmentRef: { ...attachmentRef, record_id: "00000000000040008000000000000003" } }));
  await assert.rejects(readHpkeThumbnail({ ...args, parentRef: { ...parentRef, key_epoch: 2 } }));
  await assert.rejects(readHpkeThumbnail({ ...args, ciphertext: ciphertext.slice(0, -1) }));
  await assert.rejects(readHpkeThumbnail({ ...args, ciphertext: new Uint8Array(16 * 1024 + 1) }));
  const clientSealed = await sealHpkeThumbnail({ ...args, file: new Blob([jpeg], { type: "image/jpeg" }) });
  assert.notDeepEqual(clientSealed, ciphertext);
  assert.deepEqual(new Uint8Array(await (await readHpkeThumbnail({ ...args, ciphertext: clientSealed })).arrayBuffer()), jpeg);
  await assert.rejects(readHpkeThumbnail({ ...args, ciphertext: clientSealed, ownerId: ownerId + 1 }));
  await assert.rejects(sealHpkeThumbnail({ ...args, file: new Blob([new Uint8Array(THUMBNAIL_JPEG_BYTES + 1)], { type: "image/jpeg" }) }));
  await assert.rejects(sealHpkeThumbnail({ ...args, file: new Blob([jpeg], { type: "image/png" }) }));
});
