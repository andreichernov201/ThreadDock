import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createReadStream } from "node:fs";
import { Readable } from "node:stream";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { Worker } from "node:worker_threads";
import { generateIdentity, identityToRecipient } from "age-encryption";
import { ciphertextBytes } from "./envelope.mjs";
import { readAttachment } from "./read_attachment.mjs";
import { readMessage } from "./read_record.mjs";
import { exportRecovery, importRecovery, openKeyChallenge } from "./recovery.mjs";

const root = fileURLToPath(new URL("../../..", import.meta.url));
const now = 1760000000;
let identities, records, recovered, restoredInventory, attachment, otherAttachment, fixture, fixtureExit;
let fixtureStderr = "";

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
  fixture = spawn(
    process.env.VAULT_PYTHON || "python3",
    [
      "-B", "-m", "prototypes.private_vault.rehearsal", "--age", process.env.VAULT_AGE || "/usr/bin/age",
      "--attachment-size", process.env.VAULT_ATTACHMENT_SIZE || "18000000",
    ],
    { cwd: root, timeout: 45_000, stdio: ["pipe", "pipe", "pipe"] },
  );
  fixtureExit = once(fixture, "close");
  fixture.stderr.setEncoding("utf8").on("data", (chunk) => {
    fixtureStderr = (fixtureStderr + chunk).slice(-4096);
  });
  const reader = createInterface({ input: fixture.stdout });
  const lines = reader[Symbol.asyncIterator]();
  const send = (payload) => fixture.stdin.write(JSON.stringify(payload) + "\n");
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
    const recovery = await exportRecovery(identities[0], vault);
    await assert.rejects(importRecovery({ ...recovery, context: { ...vault, owner_id: 2 } }), /Cannot import/);
    recovered = new Worker(new URL("./recovery_device.mjs", import.meta.url), {
      workerData: { ...recovery, vault, challenge, now },
    });
    const [proof] = await once(recovered, "message");
    send(proof.answer);
    restoredInventory = await readStage(lines, "backup");
    records = await readStage(lines, "records");
    attachment = await readStage(lines, "attachment");
    otherAttachment = await readStage(lines, "attachment");
    if (process.env.VAULT_ATTACHMENT_REPORT === "1") {
      console.info(JSON.stringify({ plaintext_bytes: attachment.size, ...attachment.stats }));
    }
  } catch (error) {
    fixture.kill();
    await fixtureExit;
    throw new Error(fixtureStderr || error.message);
  } finally {
    reader.close();
  }
});

after(async () => {
  if (recovered) await recovered.terminate();
  if (attachment && fixture.exitCode === null) {
    fixture.stdin.end("true\n");
    const [status] = await fixtureExit;
    assert.equal(status, 0, fixtureStderr);
  }
});

function input(index) {
  return {
    ciphertext: ciphertextBytes(records[index]),
    expected: records[index].ref,
    ownerId: index + 1,
    identity: identities[index],
  };
}

test("the separate author witness refuses the stale backup, without losing the two other owners", () => {
  assert.deepEqual(restoredInventory, { author_revision: 1, stale_refused: true, records: 2, attachments: 2 });
});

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

function ciphertextSource(options = {}) {
  return Readable.toWeb(createReadStream(attachment.path, { highWaterMark: 65536, ...options }));
}

function stagedSink() {
  const digest = createHash("sha256");
  let size = 0, largest = 0, complete = false, aborted = false;
  const stream = new WritableStream({
    write(chunk) {
      size += chunk.length;
      largest = Math.max(chunk.length, largest);
      digest.update(chunk);
    },
    close() {
      complete = true;
    },
    abort() {
      aborted = true;
    },
  });
  return { stream, stats: () => ({ size, largest, complete, aborted, sha256: digest.digest("hex") }) };
}

function attachmentInput(staging, options = {}) {
  return {
    identity: identities[0],
    ciphertext: ciphertextSource(),
    ciphertextSize: attachment.stats.ciphertext_bytes,
    expected: attachment.ref,
    ownerId: 1,
    parentId: attachment.parent_id,
    maxBytes: attachment.size,
    staging,
    ...options,
  };
}

test("streamed attachment is released only after age verifies final block and size", async () => {
  const sink = stagedSink();
  const metadata = await readAttachment(attachmentInput(sink.stream));
  const result = sink.stats();
  assert.equal(metadata.filename, "fixture-private-video.mp4");
  assert.equal(metadata.protected, true);
  assert.equal(metadata.size, attachment.size);
  assert.equal(result.size, attachment.size);
  assert.equal(result.sha256, attachment.sha256);
  assert.equal(result.complete, true);
  assert.ok(result.largest <= 65536);
  assert.ok(attachment.stats.python_peak_allocated < 8 * 1024 * 1024);
});

test("the other restored owner can open their own attachment and not the first owner's", async () => {
  const sink = stagedSink();
  const options = {
    identity: identities[1],
    ciphertext: Readable.toWeb(createReadStream(otherAttachment.path, { highWaterMark: 65536 })),
    ciphertextSize: otherAttachment.stats.ciphertext_bytes,
    expected: otherAttachment.ref,
    ownerId: 2,
    parentId: otherAttachment.parent_id,
    maxBytes: otherAttachment.size,
    staging: sink.stream,
  };
  const result = await readAttachment(options);
  assert.equal(result.size, otherAttachment.size);
  assert.equal(sink.stats().sha256, otherAttachment.sha256);
  const wrong = stagedSink();
  await assert.rejects(readAttachment(attachmentInput(wrong.stream, { identity: identities[1] })), /Cannot verify/);
  assert.equal(wrong.stats().complete, false);
});

test("wrong attachment owner, recipient or parent cannot commit a staged result", async () => {
  for (const fields of [
    { ownerId: 2 },
    { identity: identities[1] },
    { parentId: records[1].ref.record_id },
  ]) {
    const sink = stagedSink();
    await assert.rejects(readAttachment(attachmentInput(sink.stream, fields)), /Cannot verify/);
    const result = sink.stats();
    assert.equal(result.complete, false);
    assert.equal(result.aborted, true);
    assert.equal(result.size, 0);
  }
});

test("truncated age completion cannot commit even when the supplied length matches", async () => {
  const sink = stagedSink();
  const size = attachment.stats.ciphertext_bytes - 1;
  await assert.rejects(readAttachment(attachmentInput(sink.stream, {
    ciphertext: ciphertextSource({ end: size - 1 }),
    ciphertextSize: size,
  })), /Cannot verify/);
  const result = sink.stats();
  assert.equal(result.complete, false);
  assert.equal(result.aborted, true);
  assert.ok(result.size > 0);
});

test("ciphertext tampering and reordered blocks abort and never complete", async () => {
  const size = attachment.stats.ciphertext_bytes;
  let seen = 0;
  const altered = ciphertextSource().pipeThrough(new TransformStream({
    transform(part, controller) {
      seen += part.length;
      if (seen === size) {
        part = part.slice();
        part[part.length - 1] ^= 1;
      }
      controller.enqueue(part);
    },
  }));
  async function* reordered() {
    const block = 65536;
    for (const [start, end] of [[0, 2 * block], [3 * block, 4 * block], [2 * block, 3 * block], [4 * block, size]]) {
      for await (const chunk of createReadStream(attachment.path, { start, end: end - 1, highWaterMark: block })) {
        yield chunk;
      }
    }
  }
  for (const ciphertext of [altered, Readable.toWeb(Readable.from(reordered()))]) {
    const sink = stagedSink();
    await assert.rejects(readAttachment(attachmentInput(sink.stream, { ciphertext })), /Cannot verify/);
    const result = sink.stats();
    assert.equal(result.complete, false);
    assert.equal(result.aborted, true);
  }
});

test("refusal before decryption cancels even an unused ciphertext input", async () => {
  let cancelled = false;
  const unopened = new ReadableStream({ cancel() { cancelled = true; } });
  const sink = stagedSink();
  await assert.rejects(readAttachment(attachmentInput(sink.stream, {
    ciphertext: unopened,
    identity: identities[1],
  })), /Cannot verify/);
  assert.equal(cancelled, true);
  assert.equal(sink.stats().complete, false);
});
