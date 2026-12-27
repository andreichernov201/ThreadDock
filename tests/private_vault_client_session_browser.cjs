const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { test } = require("node:test");
const { device, withFixture } = require("./support_private_vault_browser.cjs");
const { startVaultHttpFixture } = require("./support_private_vault_http.cjs");

const prefix = "/api/private-vault/v2";
const search = "#timeline-search";

async function waitState(page, state) {
  await page.waitForFunction((wanted) => {
    const current = document.querySelector("#status").dataset.result;
    return current === wanted || current === "failed";
  }, state);
  assert.equal(
    await page.locator("#status").getAttribute("data-result"),
    state,
  );
}

function connect(page, ownerId, session, storageUnavailable = false) {
  return page.evaluate(
    ({ ownerId, session, storageUnavailable }) =>
      recoveryFixture.connectPaired({ ownerId, session, storageUnavailable }),
    { ownerId, session, storageUnavailable },
  );
}

function publicState(page) {
  return page.evaluate(() => recoveryFixture.pairedStatus());
}

async function makeBackup(page, outcome = "created") {
  await page.locator("#create").click();
  await waitState(page, outcome);
  const code = await page.locator("#recovery-code").textContent();
  assert.ok(
    /^[2-9A-HJ-NP-Z]{4}(?:-[2-9A-HJ-NP-Z]{4}){6}$/.test(code),
    "Invalid recovery code shape",
  );
  const pending = page.waitForEvent("download");
  await page.locator("#save").click();
  const backup = await fs.readFile(await (await pending).path());
  await page.locator("#hide-code").click();
  return { code, backup };
}

async function restore(page, { backup, code }) {
  await page.locator("#backup").setInputFiles({
    name: "recovery.age",
    mimeType: "application/octet-stream",
    buffer: backup,
  });
  await page.locator("#code").evaluate((input, value) => {
    input.value = value;
  }, code);
  await page.locator("#recover").click();
  await waitState(page, "restored");
  assert.ok(
    await page.locator("#code").evaluate((field) => field.value === ""),
    "The local code was not cleared",
  );
}

async function reload(page, ownerId, session) {
  await page.reload();
  await page.waitForFunction(() => globalThis.recoveryFixture);
  await connect(page, ownerId, session);
}

async function load(page) {
  await page.locator("#timeline-next").click();
  await page.locator("#timeline-status[data-result=loaded]").waitFor({
    state: "attached",
  });
}

function localDeviceCheck(page, context, recipients) {
  return page.evaluate(async ({ context, recipients }) => {
    const { createDeviceKeyStore, DEVICE_VAULT_DATABASE } = await import(
      "/device_keys.mjs"
    );
    const store = createDeviceKeyStore();
    const db = await new Promise((resolve, reject) => {
      const open = indexedDB.open(DEVICE_VAULT_DATABASE, 2);
      open.onsuccess = () => resolve(open.result);
      open.onerror = () => reject(open.error);
    });
    let row;
    let exportDenied = false;
    const swappedOwner = { ...context, owner_id: 3 };
    try {
      await new Promise((resolve, reject) => {
        const tx = db.transaction("keysets", "readwrite");
        const slots = tx.objectStore("keysets");
        const key = slots.index("by-owner").getKey(context.owner_id);
        key.onsuccess = () => {
          const get = slots.get(key.result);
          get.onsuccess = () => {
            row = get.result;
            // Moving the wrapped packet and its index must not move its authentication scope.
            slots.put({ ...row, owner: swappedOwner.owner_id }, [
              swappedOwner.owner_id,
              ...key.result.slice(1),
            ]);
          };
        };
        tx.oncomplete = resolve;
        tx.onerror = () => reject(tx.error);
      });
      try {
        await crypto.subtle.exportKey("raw", row.deviceKey);
      } catch {
        exportDenied = true;
      }
    } finally {
      db.close();
    }
    const ownerMismatch = await store.load({
      context: swappedOwner,
      recipients,
    });
    await store.forget(swappedOwner.owner_id);
    const epochMismatch = await store.load({
      context: { ...context, key_epoch: context.key_epoch + 1 },
      recipients,
    });
    const recipientMismatch = await store.load({
      context,
      recipients: { ...recipients, attachment: recipients.record },
    });
    return {
      slots: Object.keys(row).sort(),
      wrapped: row.sealed instanceof ArrayBuffer &&
        row.sealed.byteLength < 8192,
      nonExtractable: !row.deviceKey.extractable && exportDenied,
      ownerMismatch: ownerMismatch.status,
      epochMismatch: epochMismatch.status,
      recipientMismatch: recipientMismatch.status,
      noPlainStores: !localStorage.length && !sessionStorage.length &&
        !document.cookie &&
        (await caches.keys()).length === 0,
    };
  }, { context, recipients });
}

test(
  "paired client enrolls both keys, reopens on-device and restores independently",
  { timeout: 90_000 },
  (t) =>
    withFixture(async (browser, fixture) => {
      const first = await device(browser, fixture);
      const moved = await device(browser, fixture);
      const second = await device(browser, fixture);
      const server = await startVaultHttpFixture({
        origin: fixture.origin,
        owners: [1, 2],
        mode: "client-session",
      });
      try {
        fixture.bindTimeline(server.port);
        const requests = [];
        first.page.on("request", (request) => {
          const path = new URL(request.url()).pathname;
          if (path.startsWith(prefix)) requests.push(path);
        });
        const firstSession = server.sessions[0];
        const secondSession = server.sessions[1];
        let copy, pinned;

        await t.test("enrollment proves both keys but capture waits for its own click", async () => {
          await connect(first.page, 1, firstSession);
          await waitState(first.page, "enrollment-ready");
          copy = await makeBackup(first.page);
          pinned = await publicState(first.page);
          assert.equal(pinned.phase, "ready");
          assert.ok(pinned.remembered);
          assert.equal(pinned.capture, false);
          assert.ok(pinned.recipients.record.startsWith("hpke-x25519-v1:"));
          assert.ok(pinned.recipients.attachment.startsWith("age1pq1"));
          assert.equal(
            requests.filter((path) => path === prefix + "/capture").length,
            0,
          );
          await first.page.locator("#paired-capture").click();
          await waitState(first.page, "capture-on");
          assert.equal(
            requests.filter((path) => path === prefix + "/capture").length,
            1,
          );
          assert.deepEqual(await server.send({ op: "capture", owner_id: 1 }), {
            ok: true,
          });
          await load(first.page);
          await first.page.getByRole("button", {
            name: "Запись из парного сеанса",
          }).click();
          assert.equal(
            await first.page.locator("#timeline-details article").count(),
            1,
          );
          const beforeSearch = requests.length;
          await first.page.locator(search).fill("сЕАНСА");
          assert.equal(
            await first.page.locator("#timeline-list > li").count(),
            1,
          );
          await first.page.locator(search).fill("нет такой записи");
          assert.equal(requests.length, beforeSearch);
        });

        await t.test("same device reopens without a code, and storage is bound to the verified account", async () => {
          await reload(first.page, 1, firstSession);
          await waitState(first.page, "device-ready");
          assert.deepEqual(
            (await publicState(first.page)).recipients,
            pinned.recipients,
          );
          assert.ok(await first.page.locator("#recovery-code").isHidden());
          await load(first.page);
          assert.ok(
            await first.page.getByRole("button", {
              name: "Запись из парного сеанса",
            }).isVisible(),
          );
          const storage = await localDeviceCheck(
            first.page,
            pinned.context,
            pinned.recipients,
          );
          assert.deepEqual(storage, {
            slots: ["deviceKey", "format", "iv", "owner", "sealed"],
            wrapped: true,
            nonExtractable: true,
            ownerMismatch: "recover",
            epochMismatch: "missing",
            recipientMismatch: "missing",
            noPlainStores: true,
          });
        });

        await t.test("an independent context restores the same provisioned pair using one code", async () => {
          const { session } = await server.send({ op: "session", owner_id: 1 });
          await connect(moved.page, 1, session);
          await waitState(moved.page, "recovery-needed");
          await restore(moved.page, copy);
          assert.deepEqual(
            (await publicState(moved.page)).recipients,
            pinned.recipients,
          );
          assert.ok((await publicState(moved.page)).remembered);
          await load(moved.page);
          assert.ok(
            await moved.page.getByRole("button", {
              name: "Запись из парного сеанса",
            }).isVisible(),
          );
        });

        await t.test("failed storage has no plaintext fallback; lock and logout clear the opened device", async () => {
          const secondRoutes = [];
          second.page.on("request", (request) => secondRoutes.push(new URL(request.url()).pathname));
          await connect(second.page, 2, secondSession, true);
          await waitState(second.page, "enrollment-ready");
          const otherCopy = await makeBackup(second.page, "backup-required");
          assert.equal((await publicState(second.page)).context, null);
          await second.page.locator("#paired-copy-saved").click();
          await waitState(second.page, "created");
          assert.equal((await publicState(second.page)).remembered, false);
          assert.match(
            await second.page.locator("#status").textContent(),
            /понадобятся копия и код/,
          );
          assert.ok(
            await second.page.evaluate(async () => (await indexedDB.databases()).length === 0 && !localStorage.length),
          );
          await reload(second.page, 2, secondSession);
          await waitState(second.page, "recovery-needed");
          await restore(second.page, otherCopy);
          assert.ok((await publicState(second.page)).remembered);
          const ownState = await publicState(second.page);

          await second.page.locator("#timeline-lock").click();
          await waitState(second.page, "device-closed");
          await reload(second.page, 2, secondSession);
          await waitState(second.page, "device-locked");
          assert.ok(await second.page.locator("#timeline").isHidden());
          await second.page.locator("#paired-open").click();
          await waitState(second.page, "device-ready");
          assert.ok(await second.page.locator("#timeline").isVisible());

          const lockStarted = Promise.withResolvers();
          const releaseLock = Promise.withResolvers();
          await second.page.route("**/api/lock", async (route) => {
            lockStarted.resolve();
            await releaseLock.promise;
            await route.continue();
          });
          // Force a write failure after a normal device reopen, without modifying a key.
          await second.page.evaluate(() => {
            const transaction = IDBDatabase.prototype.transaction;
            IDBDatabase.prototype.transaction = function (
              stores,
              mode,
              options,
            ) {
              if (mode === "readwrite" && stores.includes("owner-locks")) {
                throw new DOMException(
                  "Synthetic write failure",
                  "QuotaExceededError",
                );
              }
              return transaction.call(this, stores, mode, options);
            };
          });
          await second.page.locator("#timeline-lock").click();
          await lockStarted.promise;
          assert.equal((await publicState(second.page)).phase, "locking");
          assert.ok(await second.page.locator("#paired-open").isDisabled());
          assert.ok(await second.page.locator("#timeline").isHidden());
          releaseLock.resolve();
          await waitState(second.page, "device-lock-failed");
          assert.match(
            await second.page.locator("#status").textContent(),
            /не сохранило блокировку/,
          );
          assert.ok(await second.page.locator("#paired-open").isEnabled());
          await second.page.unroute("**/api/lock");
          await second.page.reload();
          await second.page.waitForFunction(() => globalThis.recoveryFixture);
          await connect(second.page, 2, secondSession);
          await waitState(second.page, "device-ready");

          await second.page.locator("#paired-logout").click();
          await waitState(second.page, "signed-out");
          const stored = await second.page.evaluate(
            async ({ context, recipients }) => {
              const { createDeviceKeyStore } = await import("/device_keys.mjs");
              const result = await createDeviceKeyStore().load({
                context,
                recipients,
              });
              return result.status;
            },
            ownState,
          );
          assert.equal(stored, "missing");
          assert.ok(await second.page.locator("#timeline").isHidden());
          await reload(second.page, 2, secondSession);
          await waitState(second.page, "failed");
          assert.ok(await second.page.locator("#timeline").isHidden());
        });
        assert.deepEqual(fixture.unexpected, []);
      } finally {
        await first.context.close();
        await moved.context.close();
        await second.context.close();
        await server.close();
      }
    }, { paired: true }),
);

async function holdConfirmation(page, { discardReply = false } = {}) {
  const started = Promise.withResolvers(),
    proceed = Promise.withResolvers(),
    complete = Promise.withResolvers();
  await page.route("**/proof/confirm", async (route) => {
    try {
      started.resolve();
      await proceed.promise;
      const response = await route.fetch();
      complete.resolve(response.status());
      if (discardReply) {
        // The server accepted the proof, but this tab never sees the reply.
        await new Promise((resolve) => page.once("close", resolve));
      } else {
        await route.fulfill({ response });
      }
    } catch (error) {
      complete.reject(error);
    }
  });
  return {
    started: started.promise,
    proceed: proceed.resolve,
    complete: complete.promise,
  };
}

test(
  "two pending same-owner enrollments retain the server winner even if its tab loses the reply",
  { timeout: 60_000 },
  () =>
    withFixture(async (browser, fixture) => {
      const first = await device(browser, fixture);
      const second = await device(browser, fixture, undefined, undefined, first.context);
      const server = await startVaultHttpFixture({
        origin: fixture.origin,
        owners: [1],
        mode: "client-session",
      });
      try {
        fixture.bindTimeline(server.port);
        const firstSession = server.sessions[0];
        const { session: secondSession } = await server.send({
          op: "session",
          owner_id: 1,
        });
        assert.notEqual(firstSession.token, secondSession.token);
        await Promise.all([
          connect(first.page, 1, firstSession),
          connect(second.page, 1, secondSession),
        ]);
        await Promise.all([
          waitState(first.page, "enrollment-ready"),
          waitState(second.page, "enrollment-ready"),
        ]);

        const firstProof = await holdConfirmation(first.page, {
          discardReply: true,
        });
        const secondProof = await holdConfirmation(second.page);
        const watch = (page) =>
          page.waitForRequest((request) => new URL(request.url()).pathname === prefix + "/enrollment/begin");
        const proposedFirst = watch(first.page);
        await first.page.locator("#create").click();
        await firstProof.started;
        const winner = (await proposedFirst).postDataJSON().recipients;
        const proposedSecond = watch(second.page);
        await second.page.locator("#create").click();
        await secondProof.started;
        const loser = (await proposedSecond).postDataJSON().recipients;
        assert.notDeepEqual(winner, loser);

        firstProof.proceed();
        assert.equal(await firstProof.complete, 200);
        assert.ok(await first.page.locator("#recovery-code").isHidden());
        await first.page.close();
        secondProof.proceed();
        assert.equal(await secondProof.complete, 403);
        await waitState(second.page, "enrollment-pending");

        await reload(second.page, 1, secondSession);
        await waitState(second.page, "device-ready");
        assert.deepEqual((await publicState(second.page)).recipients, winner);
        assert.ok(await second.page.locator("#recovery-code").isHidden());

        await second.page.locator("#paired-logout").click();
        await waitState(second.page, "signed-out");
        const rows = await second.page.evaluate(async () => {
          const { DEVICE_VAULT_DATABASE } = await import("/device_keys.mjs");
          const db = await new Promise((resolve, reject) => {
            const request = indexedDB.open(DEVICE_VAULT_DATABASE);
            request.onsuccess = () => resolve(request.result);
            request.onerror = () => reject(request.error);
          });
          try {
            return await new Promise((resolve, reject) => {
              const request = db.transaction("keysets").objectStore("keysets")
                .index("by-owner").count(1);
              request.onsuccess = () => resolve(request.result);
              request.onerror = () => reject(request.error);
            });
          } finally {
            db.close();
          }
        });
        assert.equal(
          rows,
          0,
          "Forgetting the owner must clear both pending rows",
        );
        assert.deepEqual(fixture.unexpected, []);
      } finally {
        await first.context.close();
        await server.close();
      }
    }, { paired: true }),
);
