import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { Worker } from "node:worker_threads";
import { generateIdentity, identityToRecipient } from "age-encryption";
import { ciphertextBytes } from "./envelope.mjs";
import { readMessage } from "./read_record.mjs";
import { exportRecovery, importRecovery, openKeyChallenge } from "./recovery.mjs";

const root = fileURLToPath(new URL("../../..", import.meta.url));
const now = 1760000000;
let identities, records, recovered;

async function readStage(lines, kind) {
  const next = await lines.next();
  assert.equal(next.done, false, `Server stopped before the ${kind} stage`);
  const result = JSON.parse(next.value);
  assert.equal(result.kind, kind);
  return result.payload;
}

before(async () => {
  // Identities stay in the client or its simulated recovery device. The
  // Python subprocess receives only public recipients and fresh proof answers.
  identities = await Promise.all([generateIdentity(), generateIdentity()]);
  const recipients = await Promise.all(identities.map(identityToRecipient));
  const child = spawn(
    process.env.VAULT_PYTHON || "python3",
    ["-B", "-m", "prototypes.private_vault.rehearsal", "--age", process.env.VAULT_AGE || "/usr/bin/age"],
    { cwd: root, timeout: 45_000, stdio: ["pipe", "pipe", "pipe"] },
  );
  const exit = once(child, "close");
  let stderr = "";
  child.stderr.setEncoding("utf8").on("data", (chunk) => {
    stderr = (stderr + chunk).slice(-4096);
  });
  const reader = createInterface({ input: child.stdout });
  const lines = reader[Symbol.asyncIterator]();
  const send = (payload) => child.stdin.write(JSON.stringify(payload) + "\n");
  try {
    send(recipients);
    const challenges = await readStage(lines, "enroll");
    const proofs = await Promise.all(challenges.map((wire, index) => openKeyChallenge({
      identity: identities[index],
      wire,
      expected: { owner_id: index + 1, purpose: "enroll", key_epoch: 0 },
      now,
    })));
    await assert.rejects(openKeyChallenge({
      identity: identities[1],
      wire: challenges[0],
      expected: { owner_id: 1, purpose: "enroll", key_epoch: 0 },
      now,
    }), /Cannot confirm/);
    send(proofs);

    const challenge = await readStage(lines, "recover");
    const vault = { owner_id: 1, vault_id: challenges[0].ref.vault_id, key_epoch: 1 };
    const backup = await exportRecovery(identities[0], vault);
    await assert.rejects(importRecovery(backup, { ...vault, owner_id: 2 }), /Cannot import/);
    recovered = new Worker(new URL("./recovery_device.mjs", import.meta.url), {
      workerData: { backup, vault, challenge, now },
    });
    const [proof] = await once(recovered, "message");
    send(proof.answer);
    child.stdin.end();

    records = await readStage(lines, "records");
    const [status] = await exit;
    assert.equal(status, 0, stderr);
  } finally {
    reader.close();
    if (child.exitCode === null) child.kill();
  }
});

after(async () => {
  if (recovered) await recovered.terminate();
});

function input(index) {
  return {
    ciphertext: ciphertextBytes(records[index]),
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

test("separate recovery client imports the owner key and opens restored records", async () => {
  const response = once(recovered, "message");
  recovered.postMessage({ record: records[0] });
  const [{ capture }] = await response;
  assert.equal(capture.payload.body, "Confidential fixture 1 — проверка");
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
    { consent_epoch: 2 },
    { recipient_fingerprint: records[1].ref.recipient_fingerprint },
    { expires_at: valid.expected.expires_at + 1 },
  ]) {
    await assert.rejects(readMessage({ ...valid, expected: { ...valid.expected, ...changed } }), /Cannot open/);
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
