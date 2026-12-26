import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";
import { generateIdentity } from "age-encryption";
import { startAcceptedApp } from "../../../tests/support_private_vault_owner.mjs";

import { generateRecordKey, readHpkeMessage } from "./hpke_vault.mjs";
import { pairedHttp } from "./paired_http.mjs";
import { openPairedChallenge } from "./paired_proof.mjs";
import { recoveryRecipients } from "./private_keyset.mjs";
import { openPrivateTimeline } from "./timeline.mjs";
import { timelineHttp } from "./timeline_http.mjs";
import { ciphertextBytes } from "./vault_wire.mjs";

const original = "Acceptance unedited private version";
const edit = "Acceptance retained private edit";
const kept = "Acceptance retained after backup";
const audio = "Acceptance audio: client decrypts this caption";
const denied = "Acceptance refused before consent";


test("actual archive Dispatcher to paired proof, ciphertext read, erasure and paused restore", async () => {
  const attachments = process.env.VAULT_ACCEPTANCE_AUDIO === "1";
  const started = process.hrtime.bigint();
  const scoped = process.env.VAULT_ACCEPTANCE_DEFAULT_PRIVATE === "1";
  const fixture = await startAcceptedApp({ attachments, scoped, audio_seconds: Number(process.env.VAULT_ACCEPTANCE_AUDIO_SECONDS ?? 2) });
  const nativeFetch = globalThis.fetch;
  globalThis.fetch = (input, options) => {
    const url = new URL(input, fixture.origin);
    assert.equal(url.origin, fixture.origin, "Acceptance cannot use the network outside its fixture");
    return nativeFetch(url, {
      ...options,
      redirect: "error",
      headers: { ...options?.headers, Origin: fixture.origin },
    });
  };
  try {
    async function login(init_data) {
      const response = await fetch("/api/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ init_data }),
      });
      assert.equal(response.status, 200);
      const authenticated = await response.json();
      assert.equal(authenticated.locked, false);
      return { init_data, token: authenticated.token, csrf: authenticated.csrf };
    }

    const owner = await login(fixture.owner);
    const legacy = await login(fixture.legacy);
    const client = pairedHttp(owner);
    const initialStatus = await client.status();
    assert.equal(initialStatus.vault, null);
    if (scoped) {
      assert.deepEqual(initialStatus.scope.chat_ids, [120, 121, 122]);
      await client.confirmScope({ ...initialStatus.scope, purpose: "enrollment", expected_epoch: null, retention_seconds: null });
    }
    await assert.rejects(pairedHttp(legacy).status(), { status: 403 });
    await assert.rejects(pairedHttp({ ...legacy, init_data: fixture.owner }).status(), { status: 401 });
    const keys = { recordKeyPair: await generateRecordKey(), attachmentIdentity: await generateIdentity() };
    const recipients = await recoveryRecipients(keys);
    const challenge = await client.enroll(recipients);
    assert.equal((await client.status()).vault.capture_enabled, false);
    const pending = await openPairedChallenge({
      keys, wire: challenge, expected: { owner_id: fixture.owner_id, key_epoch: 0, purpose: "enroll" },
      now: Math.floor(Date.now() / 1000),
    });
    const { proof } = await client.confirm(pending.ref.challenge_id, "enroll", pending.answers);
    assert.equal((await client.status()).vault.capture_enabled, false);
    assert.deepEqual(await fixture.send({ step: "before-consent" }), { paused: true, legacy_rows: 1 });
    if (scoped) await client.confirmScope({ ...initialStatus.scope, purpose: "capture", expected_epoch: 0, retention_seconds: fixture.retention });
    const { vault } = await client.consent({
      proof_id: proof.challenge_id, expected_epoch: 0, enabled: true, retention_seconds: fixture.retention,
    });
    assert(vault.capture_enabled);
    assert.equal(vault.consent_epoch, 1);
    if (scoped) await new Promise((resolve) => setTimeout(resolve, 6000));

    const initial = await fixture.send({ step: "initial-context" });
    if (process.env.VAULT_ACCEPTANCE_RETAINED === "1") {
      assert.equal(initial.retained_policy, true, "Native acceptance needs the retained-history adapter");
    }
    async function projection(credential = owner) {
      const timeline = await openPrivateTimeline({
        context: vault.context, recordRecipient: recipients.record, keyPair: keys.recordKeyPair,
        readPage: timelineHttp({ context: vault.context, session: credential }),
      });
      return { timeline, outcome: await timeline.next() };
    }
    if (initial.retained_policy) {
      const invisible = await projection();
      assert.equal(invisible.outcome.opened, 0);
      assert.equal(invisible.timeline.search(original).length, 0);
    }
    const written = await fixture.send({ step: "capture" });
    const first = await projection();
    assert.equal(first.outcome.opened, written.records);
    assert.equal(first.outcome.omitted, 0);
    assert.equal(first.timeline.search(denied).length, 0);
    assert.equal(first.timeline.details(first.timeline.search(edit)[0].id).versions[1].body, original);
    assert.equal((await projection(legacy)).timeline.search(edit).length, 0);
    let play;
    if (attachments) {
      const { openPrivateAttachment } = await import("./attachment_http.mjs");
      play = (session) => openPrivateAttachment({
        ownerId: fixture.owner_id, identity: keys.attachmentIdentity, parentRef: written.parent,
        attachmentRef: written.attachment, session,
      });
      const [version] = first.timeline.search(audio);
      assert(version);
      if (initial.retained_policy) assert.equal(first.timeline.details(version.id).versions[0].kind, "deleted");
      const blob = await play(owner);
      assert.equal(blob.type, "audio/wav");
      assert.equal(createHash("sha256").update(Buffer.from(await blob.arrayBuffer())).digest("hex"), written.sha256);
      await assert.rejects(play(legacy), /Cannot open/);
    }

    await fixture.send({ step: "erase-author" });
    if (scoped) await new Promise((resolve) => setTimeout(resolve, 6000));
    const withoutAuthor = await projection();
    assert.equal(withoutAuthor.timeline.search(edit).length, 0);
    assert.equal(withoutAuthor.timeline.search(kept).length, 1);
    if (attachments) {
      assert.equal(withoutAuthor.timeline.search(audio).length, 1);
      assert.deepEqual(await fixture.send({ step: "expire" }), { supported: true, records: initial.retained_policy ? 2 : 1 });
      assert.equal((await projection()).timeline.search(audio).length, 0);
      await assert.rejects(play(owner), /Cannot open/);
    }

    const restored = await fixture.send({ step: "restore" });
    assert.equal(restored.paused, true);
    assert.equal(restored.obsolete_backup_refused, true);
    assert.equal(restored.records, initial.retained_policy ? 2 : 1);
    const clear = await Promise.all(restored.survivors.map((record) => readHpkeMessage({
      keyPair: keys.recordKeyPair, ownerId: fixture.owner_id, expected: record.ref,
      ciphertext: ciphertextBytes(record),
    })));
    assert(clear.some((value) => value.payload.body === kept));
    if (process.env.VAULT_ACCEPTANCE_REPORT === "1") {
      console.info(JSON.stringify({
        ...restored.resources,
        node_ru_maxrss: process.resourceUsage().maxRSS,
        media_bytes: written.media_bytes,
        seconds: Number(process.hrtime.bigint() - started) / 1e9,
      }));
    }
  } finally {
    globalThis.fetch = nativeFetch;
    await fixture.close();
  }
});
