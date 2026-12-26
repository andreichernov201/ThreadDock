import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { generateRecordKey, openHpkeChallenge, publicRecordKey, readHpkeMessage } from "./hpke_vault.mjs";
import { ciphertextBytes } from "./vault_wire.mjs";

const now = 1760000000;
const root = fileURLToPath(new URL("../../..", import.meta.url));

test("client-held HPKE keys read exactly the selected SQLCipher migration versions", async () => {
  const keys = await Promise.all([generateRecordKey(), generateRecordKey()]);
  const recipients = await Promise.all(keys.map((key) => publicRecordKey(key.publicKey)));
  const fixture = spawn(
    process.env.VAULT_PYTHON || "python3",
    ["-B", "-m", "prototypes.private_vault.migration_fixture"],
    { cwd: root, timeout: 45_000, stdio: ["pipe", "pipe", "pipe"] },
  );
  const exit = once(fixture, "close");
  let diagnostics = "";
  fixture.stderr.setEncoding("utf8").on("data", (chunk) => { diagnostics = (diagnostics + chunk).slice(-4096); });
  const reader = createInterface({ input: fixture.stdout });
  const lines = reader[Symbol.asyncIterator]();
  const send = (payload) => fixture.stdin.write(JSON.stringify(payload) + "\n");
  async function stage(kind) {
    const result = await lines.next();
    assert.equal(result.done, false, `Migration fixture stopped before ${kind}`);
    const value = JSON.parse(result.value);
    assert.equal(value.kind, kind);
    return value.payload;
  }
  try {
    send(recipients);
    const challenges = await stage("enroll");
    send(await Promise.all(challenges.map((wire, index) => openHpkeChallenge({
      keyPair: keys[index], wire, now,
      expected: { owner_id: index + 1, purpose: "enroll", key_epoch: 0 },
    }))));
    const recover = await stage("recover");
    send(await openHpkeChallenge({
      keyPair: keys[0], wire: recover, now,
      expected: { owner_id: 1, purpose: "recover", key_epoch: 1, vault_id: challenges[0].ref.vault_id },
    }));
    const { receipt, scopes } = await stage("candidate");
    fixture.stdin.end();
    const [status] = await exit;
    assert.equal(status, 0, diagnostics);
    assert.deepEqual(scopes.map((scope) => scope.length), [2, 1]);
    assert.deepEqual(receipt.scopes[1].excluded_unretained, { messages: 1, versions: 1, events: 1, media_metadata: 1 });
    assert.deepEqual(receipt.scopes.map((scope) => [scope.counts.messages, scope.counts.versions, scope.counts.media_metadata]), [[1, 2, 1], [1, 1, 0]]);

    const captures = await Promise.all(scopes.map((scope, index) => Promise.all(scope.map((wire) => readHpkeMessage({
      keyPair: keys[index], ciphertext: ciphertextBytes(wire), expected: wire.ref, ownerId: index + 1,
    })))));
    assert.equal(captures[1][0].payload.body, "Confidential fixture 2 — проверка");
    assert.deepEqual(captures[1][0].payload.legacy_import.media_metadata, []);
    const versions = captures[0].map((capture) => capture.payload);
    const first = versions.find((item) => item.legacy_import.position_from_latest === 1);
    const latest = versions.find((item) => item.legacy_import.position_from_latest === 0);
    assert.equal(first.body, "Confidential fixture 1 — проверка");
    assert.equal(latest.body, "Updated synthetic archive version — проверка");
    assert.equal(first.legacy_import.message, latest.legacy_import.message);
    assert.deepEqual(new Set(latest.legacy_import.events.map((event) => event.kind)), new Set(["new", "edited", "view_once", "deleted"]));
    const [reference] = latest.legacy_import.media_metadata;
    assert.deepEqual([reference.protected, reference.ephemeral, reference.copied_bytes], [true, true, false]);
    assert.equal(reference.file_id, "fixture-file-token-1");
    const wire = scopes[0][0];
    await assert.rejects(readHpkeMessage({
      keyPair: keys[1], ciphertext: ciphertextBytes(wire), expected: wire.ref, ownerId: 1,
    }), /Cannot open private vault record/);
  } catch (error) {
    fixture.kill();
    await exit;
    throw new Error(diagnostics || error.message, { cause: error });
  } finally {
    reader.close();
  }
});
