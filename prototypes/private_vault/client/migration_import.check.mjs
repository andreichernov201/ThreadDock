import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { generateIdentity } from "age-encryption";

import { generateRecordKey } from "./hpke_vault.mjs";
import { openPairedChallenge } from "./paired_proof.mjs";
import { recoveryRecipients } from "./private_keyset.mjs";
import { readAttachment } from "./read_attachment.mjs";
import { openPrivateTimeline } from "./timeline.mjs";
import { timelineVersion } from "./timeline_entry.mjs";

const now = 1760000000;
const root = fileURLToPath(new URL("../../..", import.meta.url));

test("client timeline and playback read migrated ciphertext from the paused paired store", async () => {
  const keys = await Promise.all(Array.from({ length: 2 }, async () => ({
    recordKeyPair: await generateRecordKey(),
    attachmentIdentity: await generateIdentity(),
  })));
  const recipients = await Promise.all(keys.map(recoveryRecipients));
  const child = spawn(
    process.env.VAULT_PYTHON || "python3",
    ["-B", "-m", "prototypes.private_vault.migration_import_fixture"],
    { cwd: root, timeout: 60_000, stdio: ["pipe", "pipe", "pipe"] },
  );
  const exit = once(child, "close");
  let diagnostics = "";
  child.stderr.setEncoding("utf8").on("data", (chunk) => { diagnostics = (diagnostics + chunk).slice(-4096); });
  const reader = createInterface({ input: child.stdout });
  const lines = reader[Symbol.asyncIterator]();
  const send = (payload) => child.stdin.write(JSON.stringify(payload) + "\n");
  async function stage(kind) {
    const { done, value } = await lines.next();
    assert.equal(done, false, "The synthetic importer stopped early");
    const result = JSON.parse(value);
    assert.equal(result.kind, kind);
    return result.payload;
  }
  try {
    send(recipients);
    const challenges = await stage("proof");
    const proofs = await Promise.all(challenges.map((wire, index) => openPairedChallenge({
      keys: keys[index], wire, now, expected: { owner_id: index + 1, purpose: "enroll", key_epoch: 0 },
    })));
    send(proofs.map((proof) => proof.answers));
    const { pages, attachment, ciphertext, sha256, size, shape_cases } = await stage("imported");
    child.stdin.end();
    assert.equal((await exit)[0], 0, diagnostics);

    assert.equal(shape_cases.length, 15);
    for (const { name, capture, accepted } of shape_cases) {
      const projection = () => timelineVersion(pages[0].records[0].ref, capture);
      if (accepted) assert.doesNotThrow(projection, name);
      else assert.throws(projection, name);
    }

    const opened = await Promise.all(pages.map(async (page, index) => {
      const timeline = await openPrivateTimeline({
        context: page, recordRecipient: recipients[index].record, keyPair: keys[index].recordKeyPair,
        readPage: () => page, now: () => now,
      });
      const outcome = await timeline.next();
      assert.equal(outcome.opened, index === 0 ? 3 : 1);
      assert.equal(outcome.omitted, 0);
      assert.equal(timeline.search("ordinary message outside retained").length, 0);
      assert.equal(timeline.search("source owner never selected").length, 0);
      return timeline;
    }));
    const [item] = opened[0].search();
    const [ownerTwo] = opened[1].search();
    assert.equal(ownerTwo.latest.body, "Confidential fixture 2 — проверка");
    const versions = opened[0].details(item.id).versions;
    assert.deepEqual(versions.map(({ body }) => body), [
      "Final edit at the same second — проверка",
      "Updated synthetic archive version — проверка",
      "Confidential fixture 1 — проверка",
    ]);
    const [saved] = versions[0].saved_attachments;
    assert.equal(saved.id, attachment.ref.record_id);
    assert.equal(versions[0].id, attachment.parent_id);
    assert.deepEqual([saved.protected, saved.ephemeral], [true, true]);
    assert.equal(Object.hasOwn(saved, "file_id"), false);
    assert.equal(Object.hasOwn(saved, "send"), false);

    const wire = Uint8Array.from(atob(ciphertext), (char) => char.charCodeAt(0));
    const record = (identity, staging) => readAttachment({
      identity, ciphertext: new Blob([wire]).stream(), ciphertextSize: wire.length,
      expected: attachment.ref, ownerId: 1, parentId: attachment.parent_id, maxBytes: size, staging,
    });
    let count = 0, ready = false;
    const digest = createHash("sha256");
    const result = await record(keys[0].attachmentIdentity, new WritableStream({
      write(bytes) { count += bytes.length; digest.update(bytes); },
      close() { ready = true; },
    }));
    assert(ready);
    assert.equal(count, size);
    assert.equal(digest.digest("hex"), sha256);
    assert.deepEqual([result.protected, result.ephemeral], [true, true]);
    await assert.rejects(record(keys[1].attachmentIdentity, new WritableStream({
      write() { assert.fail("Wrong owner received attachment plaintext"); },
    })), /Cannot verify/);
  } catch (error) {
    child.kill();
    await exit;
    throw new Error(diagnostics || error.message, { cause: error });
  } finally {
    reader.close();
  }
});
