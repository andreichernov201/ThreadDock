import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { generateIdentity, identityToRecipient } from "age-encryption";
import { readMessage } from "./read_record.mjs";

const root = fileURLToPath(new URL("../../..", import.meta.url));
let identities, records;

before(async () => {
  // Private keys never go to Python, SQLite, a file, or process arguments.
  identities = await Promise.all([generateIdentity(), generateIdentity()]);
  const recipients = await Promise.all(identities.map(identityToRecipient));
  const result = spawnSync(
    process.env.VAULT_PYTHON || "python3",
    ["-B", "-m", "prototypes.private_vault.rehearsal", "--age", process.env.VAULT_AGE || "/usr/bin/age"],
    { cwd: root, input: JSON.stringify(recipients), encoding: "utf8", timeout: 30_000 },
  );
  assert.equal(result.status, 0, result.stderr || result.error?.message);
  records = JSON.parse(result.stdout);
});

function input(index) {
  return {
    ciphertext: new Uint8Array(Buffer.from(records[index].ciphertext, "base64")),
    expected: records[index].ref,
    ownerId: index + 1,
    identity: identities[index],
  };
}

test("official age CLI -> SQLite snapshot restore -> client-held identity", async () => {
  for (const index of [0, 1]) {
    const capture = await readMessage(input(index));
    const ownerId = index + 1;
    assert.equal(capture.payload.body, `Confidential fixture ${ownerId} — проверка`);
    assert.equal(capture.connection_id, `fixture-routing-${ownerId}`);
    assert.equal(capture.source_chat_id, ownerId + 100);
    assert.equal(capture.payload.media[0].file_id, `fixture-file-token-${ownerId}`);
  }
});

test("wrong recipient cannot read the envelope", async () => {
  await assert.rejects(readMessage({ ...input(0), identity: identities[1] }), /Cannot open/);
});

test("same key with a different context is refused", async () => {
  const valid = input(0);
  for (const changed of [
    { vault_id: records[1].ref.vault_id },
    { record_id: records[1].ref.record_id },
    { key_epoch: 2 },
    { expires_at: valid.expected.expires_at + 1 },
  ]) {
    await assert.rejects(
      readMessage({ ...valid, expected: { ...valid.expected, ...changed } }),
      /Cannot open/,
    );
  }
  await assert.rejects(readMessage({ ...valid, ownerId: 2 }), /Cannot open/);
});

test("modified and truncated ciphertext never returns a message", async () => {
  const valid = input(0);
  const shortened = valid.ciphertext.slice(0, -1);
  valid.ciphertext[valid.ciphertext.length - 1] ^= 1;
  await assert.rejects(readMessage(valid), /Cannot open/);
  await assert.rejects(readMessage({ ...valid, ciphertext: shortened }), /Cannot open/);
});
