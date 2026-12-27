const assert = require("node:assert/strict");
const { test } = require("node:test");
const { startVaultHttpFixture } = require("./support_private_vault_http.cjs");
const {
  attachmentPath,
  device,
  hasNoPersistentSecrets,
  scope,
  withFixture,
} = require(
  "./support_private_vault_browser.cjs",
);

const secondScope = {
  ...scope,
  owner_id: 2,
  vault_id: "cee948e4ca87438fb396807ec7d33593",
};

function prepareDevice(page, context) {
  return page.evaluate(async (scope) => {
    const { generateIdentity } = await import("age-encryption");
    const { generateRecordKey, readHpkeMessage } = await import(
      "/hpke_vault.mjs"
    );
    const { recoveryRecipients } = await import("/recovery_bundle.mjs");
    const { timelineHttp } = await import("/timeline_http.mjs");
    const { openPrivateAttachment } = await import("/attachment_http.mjs");
    const [attachmentIdentity, recordKeyPair] = await Promise.all([
      generateIdentity(),
      generateRecordKey(),
    ]);
    let pending, url, audio;
    function close() {
      pending?.abort();
      if (url) URL.revokeObjectURL(url);
      audio?.remove();
      pending = url = audio = undefined;
    }
    globalThis.vaultAttachmentFixture = {
      close,
      async open({ parentRef, attachmentRef, session, wrongKey = false }) {
        close();
        const attempt = new AbortController();
        pending = attempt;
        try {
          const page = await timelineHttp({ context: scope, session })({
            cursor: null,
            limit: 8,
          }, attempt.signal);
          const record = page.records.find((row) =>
            row.ref.record_id === parentRef.record_id
          );
          const capture = await readHpkeMessage({
            keyPair: recordKeyPair,
            ciphertext: Uint8Array.from(
              atob(record.ciphertext),
              (value) => value.charCodeAt(0),
            ),
            expected: parentRef,
            ownerId: scope.owner_id,
          });
          if (
            capture.payload.media[0]?.attachment_id !== attachmentRef.record_id
          ) return false;
          const identity = wrongKey
            ? await generateIdentity()
            : attachmentIdentity;
          const blob = await openPrivateAttachment({
            ownerId: scope.owner_id,
            identity,
            parentRef,
            attachmentRef,
            session,
            signal: attempt.signal,
          });
          if (pending !== attempt || attempt.signal.aborted) return false;
          url = URL.createObjectURL(blob);
          audio = document.createElement("audio");
          audio.controls = true;
          audio.controlsList.add("nodownload");
          audio.dataset.fixture = "vault-audio";
          audio.src = url;
          document.body.append(audio);
          return true;
        } catch {
          if (pending === attempt) close();
          return false;
        }
      },
    };
    return recoveryRecipients({ attachmentIdentity, recordKeyPair });
  }, context);
}

function play(page, input) {
  return page.evaluate(
    (request) => vaultAttachmentFixture.open(request),
    input,
  );
}

test(
  "Chromium opens a full authenticated private attachment only inside the browser",
  {
    timeout: 90_000,
    skip: !process.env.VAULT_AGE && "Set VAULT_AGE to official age 1.4",
  },
  (t) =>
    withFixture(async (browser, fixture) => {
      const first = await device(browser, fixture);
      const second = await device(browser, fixture, undefined, secondScope);
      const [recipients, secondRecipients] = await Promise.all([
        prepareDevice(first.page, scope),
        prepareDevice(second.page, secondScope),
      ]);
      const backend = await startVaultHttpFixture({
        origin: fixture.origin,
        owners: [{ scope, recipients }, { scope: secondScope, recipients: secondRecipients }],
        age: process.env.VAULT_AGE,
      }, { module: "tests.private_vault_attachment_fixture" });
      try {
        fixture.bindTimeline(backend.port);
        const request = {
          parentRef: backend.parentRef,
          attachmentRef: backend.attachmentRef,
          session: backend.sessions[0],
        };
        const audio = first.page.locator("audio[data-fixture=vault-audio]");
        await t.test("actual HPKE parent, native age audio and no persisted plaintext", async () => {
          assert.equal(await play(first.page, request), true);
          await first.page.waitForFunction(() =>
            document.querySelector("audio[data-fixture]")?.duration === 2
          );
          assert.ok(await audio.isVisible());
          assert.match(await audio.getAttribute("src"), /^blob:/);
          await first.page.evaluate(() => vaultAttachmentFixture.close());
          assert.equal(await audio.count(), 0);
          assert.ok(await hasNoPersistentSecrets(first.page));
        });

        await t.test("wrong owner, wrong key and unmarked protected attachment never appear", async () => {
          assert.equal(
            await play(second.page, {
              ...request,
              session: backend.sessions[1],
            }),
            false,
          );
          assert.equal(
            await play(first.page, { ...request, wrongKey: true }),
            false,
          );
          assert.equal(
            await play(first.page, {
              ...request,
              parentRef: backend.blockedParentRef,
              attachmentRef: backend.blockedAttachmentRef,
            }),
            false,
          );
          assert.equal(await audio.count(), 0);
          assert.equal(await second.page.locator("audio").count(), 0);
        });

        await t.test("authenticated prefix is not enough if the last ciphertext byte changes", async () => {
          const flip = async (route) => {
            const response = await route.fetch();
            const data = await response.body();
            data[data.length - 1] ^= 1;
            await route.fulfill({ response, body: data });
          };
          await first.page.route(`**${attachmentPath}`, flip);
          try {
            assert.equal(await play(first.page, request), false);
            assert.equal(await audio.count(), 0);
            assert.ok(await hasNoPersistentSecrets(first.page));
          } finally {
            await first.page.unroute(`**${attachmentPath}`, flip);
          }
        });

        await t.test("local cancel leaves no playable object when a request is still in flight", async () => {
          let arrive, release;
          const entered = new Promise((resolve) => arrive = resolve);
          const held = new Promise((resolve) => release = resolve);
          const hold = async (route) => {
            arrive();
            await held;
            await route.abort().catch(() => {});
          };
          await first.page.route(`**${attachmentPath}`, hold);
          try {
            const answer = play(first.page, request);
            await entered;
            await first.page.evaluate(() => vaultAttachmentFixture.close());
            release();
            assert.equal(await answer, false);
            assert.equal(await audio.count(), 0);
          } finally {
            release();
            await first.page.unroute(`**${attachmentPath}`, hold);
          }
        });
        assert.deepEqual(fixture.unexpected, []);
      } finally {
        await first.context.close();
        await second.context.close();
        await backend.close();
      }
    }, { httpRead: true, attachmentRead: true }),
);
