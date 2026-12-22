const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const http = require("node:http");
const path = require("node:path");
const { test } = require("node:test");
const { chromium } = require("playwright");

const client = path.resolve(__dirname, "../prototypes/private_vault/client");
const vendor = {
  "@hpke/core": "/vendor/@hpke/core/esm/mod.js",
  "@hpke/common": "/vendor/@hpke/common/esm/mod.js",
  "age-encryption": "/vendor/age-encryption/dist/index.js",
  "@scure/base": "/vendor/@scure/base/index.js",
  "@noble/ciphers/": "/vendor/@noble/ciphers/",
  "@noble/curves/": "/vendor/@noble/curves/",
  "@noble/hashes/": "/vendor/@noble/hashes/",
  "@noble/post-quantum/": "/vendor/@noble/post-quantum/",
};
const localModules = new Set([
  "/browser/recovery.mjs",
  "/browser/timeline.mjs",
  "/timeline.mjs",
  "/timeline_entry.mjs",
  "/timeline_page.mjs",
  "/recovery.mjs",
  "/recovery_file.mjs",
  "/recovery_bundle.mjs",
  "/hpke_vault.mjs",
  "/read_attachment.mjs",
  "/envelope.mjs",
  "/vault_format.mjs",
  "/vault_wire.mjs",
]);
const scope = {
  owner_id: 1,
  vault_id: "79b07f147695460590114e019b31f4c7",
  key_epoch: 1,
};
const otherVault = "cee948e4ca87438fb396807ec7d33593";

function digest(value, format = "hex") {
  return createHash("sha256").update(value).digest(format);
}

async function startFixture() {
  const importMap = JSON.stringify({ imports: vendor });
  const html = (await fs.readFile(path.join(client, "browser/recovery.html"), "utf8"))
    .replace(
      "<!-- FIXTURE_IMPORT_MAP -->",
      `<script type="importmap">${importMap}</script>`,
    );
  const csp = `default-src 'none'; script-src 'self' 'sha256-${digest(importMap, "base64")}'; ` +
    "connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
  const unexpected = [];
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://fixture.invalid");
    res.setHeader("Content-Security-Policy", csp);
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("X-Content-Type-Options", "nosniff");
    if (req.method !== "GET" || url.search) {
      unexpected.push("non-static request");
      res.writeHead(404).end();
      return;
    }
    if (url.pathname === "/") {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" }).end(
        html,
      );
      return;
    }
    if (url.pathname === "/favicon.ico") {
      res.writeHead(204).end();
      return;
    }
    const vendorPath =
      /^\/vendor\/(?:age-encryption\/dist|@hpke\/(?:core|common)\/esm|@scure\/base|@noble\/(?:ciphers|curves|hashes|post-quantum))\/(?:[A-Za-z0-9_-]+\/)*[A-Za-z0-9_.-]+\.js$/
        .test(url.pathname);
    if (!localModules.has(url.pathname) && !vendorPath) {
      unexpected.push("unknown static request");
      res.writeHead(404).end();
      return;
    }
    const relative = vendorPath ? `node_modules/${url.pathname.slice("/vendor/".length)}` : url.pathname.slice(1);
    try {
      const bytes = await fs.readFile(path.join(client, relative));
      res.writeHead(200, { "Content-Type": "text/javascript" }).end(bytes);
    } catch {
      unexpected.push("static asset not found");
      res.writeHead(404).end();
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  return {
    server,
    unexpected,
    origin: `http://127.0.0.1:${server.address().port}`,
  };
}

async function device(browser, fixture, recipients, accountScope = scope) {
  const context = await browser.newContext({
    acceptDownloads: true,
    viewport: { width: 390, height: 844 },
  });
  const page = await context.newPage();
  page.setDefaultTimeout(7000);
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === fixture.origin) {
      return route.continue();
    }
    fixture.unexpected.push("remote request");
    return route.abort();
  });
  page.on("pageerror", () => fixture.unexpected.push("page error"));
  page.on("console", () => fixture.unexpected.push("browser console output"));
  await page.goto(fixture.origin);
  await page.waitForFunction(() => globalThis.recoveryFixture);
  const secure = await page.evaluate(() => isSecureContext && Boolean(crypto.subtle));
  assert.ok(secure, "Chromium did not provide a secure Web Crypto context");
  await setAccount(page, accountScope, recipients);
  return { context, page };
}

function setAccount(page, context, recipients) {
  return page.evaluate(
    ({ context, recipients }) => recoveryFixture.setAccount(context, recipients),
    { context, recipients },
  );
}

function pythonFixture(module, input, ...args) {
  // The sealer receives only public recipients and the synthetic account.
  const sealed = spawnSync(process.env.VAULT_PYTHON || "python3", ["-B", "-m", module, ...args], {
    cwd: path.resolve(__dirname, ".."),
    input: JSON.stringify(input) + "\n",
    timeout: 35000,
  });
  assert.equal(
    sealed.status,
    0,
    sealed.stderr?.toString() || sealed.error?.message || "Could not seal the synthetic vault fixtures",
  );
  return JSON.parse(sealed.stdout);
}

function serverCiphertexts(recipients) {
  const { kind, payload } = pythonFixture(
    "prototypes.private_vault.recovery_rehearsal",
    { scope, recipients },
    "--age",
    process.env.VAULT_AGE || "age",
  );
  assert.equal(kind, "ciphertexts");
  assert.equal(
    payload.record.ref.recipient_fingerprint,
    digest(recipients.record),
  );
  assert.equal(
    payload.attachment.ref.recipient_fingerprint,
    digest(recipients.attachment),
  );
  assert.notEqual(
    payload.record.ref.recipient_fingerprint,
    payload.attachment.ref.recipient_fingerprint,
  );
  return payload;
}

async function invalidBundles(page, backup, code, recipients) {
  // Mutate and reseal synthetic payloads in the test client, not the sealer.
  // This reaches binding checks after age has authenticated the outer file.
  const outputs = await page.evaluate(async ({ backup, code, recipients }) => {
    const { Decrypter, Encrypter } = await import("age-encryption");
    const { exportRecordPrivateKey, generateRecordKey } = await import(
      "/hpke_vault.mjs"
    );
    const decoder = new Decrypter();
    const passphrase = code.replaceAll("-", "");
    decoder.addPassphrase(passphrase);
    const clear = await decoder.decrypt(Uint8Array.from(backup));
    const valid = JSON.parse(new TextDecoder().decode(clear));
    clear.fill(0);
    const { context, keys } = valid;
    const { attachment, record } = keys;
    const randomKey = await generateRecordKey();
    const privateBytes = await exportRecordPrivateKey(randomKey.privateKey);

    const payloads = {
      "age-only predecessor": {
        format: "threaddock.private-vault.recovery.v2",
        context,
        identity: attachment.identity,
        recipient: recipients.attachment,
      },
      "missing record slot": { ...valid, keys: { attachment } },
      "swapped families": {
        ...valid,
        keys: {
          attachment: { ...attachment, family: record.family },
          record: { ...record, family: attachment.family },
        },
      },
      "changed key epoch": {
        ...valid,
        context: { ...context, key_epoch: context.key_epoch + 1 },
      },
      "changed attachment fingerprint": {
        ...valid,
        keys: {
          attachment: { ...attachment, fingerprint: record.fingerprint },
          record,
        },
      },
      "changed record fingerprint": {
        ...valid,
        keys: {
          attachment,
          record: { ...record, fingerprint: attachment.fingerprint },
        },
      },
      "replaced record private key": {
        ...valid,
        keys: {
          attachment,
          record: {
            ...record,
            private_key: btoa(String.fromCharCode(...privateBytes)),
          },
        },
      },
    };
    privateBytes.fill(0);
    const output = {};
    for (const [label, payload] of Object.entries(payloads)) {
      const cipher = new Encrypter();
      cipher.setScryptWorkFactor(15);
      cipher.setPassphrase(passphrase);
      const encoded = new TextEncoder().encode(JSON.stringify(payload));
      try {
        output[label] = Array.from(await cipher.encrypt(encoded));
      } finally {
        encoded.fill(0);
      }
    }
    return output;
  }, { backup: Array.from(backup), code, recipients });
  return Object.entries(outputs).map((
    [label, bytes],
  ) => [label, Buffer.from(bytes)]);
}

async function restore(page, backup, code, result) {
  await page.locator("#backup").setInputFiles({
    name: "recovery.age",
    mimeType: "application/octet-stream",
    buffer: backup,
  });
  await page.locator("#code").evaluate((input, value) => {
    input.value = value;
  }, code);
  await page.locator("#recover").click();
  await page.locator(`#status[data-result=${result}]`).waitFor();
  const cleared = await page.locator("#code").evaluate((input) => input.value === "");
  assert.ok(cleared, "The recovery code remained in the form");
}

function hasNoPersistentSecrets(page) {
  return page.evaluate(async () =>
    localStorage.length === 0 && sessionStorage.length === 0 &&
    !document.cookie &&
    (await indexedDB.databases()).length === 0 &&
    (await caches.keys()).length === 0
  );
}

async function withFixture(run) {
  const fixture = await startFixture();
  let browser;
  try {
    const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
    browser = await chromium.launch(executablePath ? { executablePath } : { channel: "chromium" });
    await run(browser, fixture);
  } finally {
    try {
      await browser?.close();
    } finally {
      await new Promise((resolve) => fixture.server.close(resolve));
    }
  }
}

test(
  "Chromium restores both private vault keys from one copy on a separate device",
  { timeout: 90_000 },
  (t) =>
    withFixture(async (browser, fixture) => {
      const first = await device(browser, fixture);
      await first.page.locator("#create").click();
      await first.page.locator("#status[data-result=created]").waitFor();
      const [code, recipients] = await Promise.all([
        first.page.locator("#recovery-code").textContent(),
        first.page.evaluate(() => recoveryFixture.publicRecipients()),
      ]);
      assert.ok(
        /^[2-9A-HJ-NP-Z]{4}(?:-[2-9A-HJ-NP-Z]{4}){6}$/.test(code),
        "Unexpected recovery code format",
      );
      assert.ok(recipients.attachment.startsWith("age1pq1"));
      assert.ok(recipients.record.startsWith("hpke-x25519-v1:"));
      const pending = first.page.waitForEvent("download");
      await first.page.locator("#save").click();
      const download = await pending;
      const backup = await fs.readFile(await download.path());
      assert.ok(
        backup.subarray(0, 40).toString().startsWith(
          "age-encryption.org/v1\n-> scrypt ",
        ),
      );
      assert.ok(
        !backup.includes(Buffer.from("AGE-SECRET-KEY-")) &&
          !backup.includes(Buffer.from('"private_key"')) &&
          !backup.includes(Buffer.from(code)) &&
          !backup.includes(Buffer.from(code.replaceAll("-", ""))),
        "A secret was found in the recovery file",
      );
      assert.ok(await hasNoPersistentSecrets(first.page));
      await first.page.locator("#hide-code").click();
      assert.ok(
        await first.page.locator("#recovery-code").evaluate((element) => element.hidden && !element.textContent),
      );
      await first.context.close();

      const second = await device(browser, fixture, recipients);
      const wires = serverCiphertexts(recipients);
      const currentRecipients = () => second.page.evaluate(() => recoveryFixture.publicRecipients());
      const openRecord = () =>
        second.page.evaluate(
          (wire) => recoveryFixture.readRecord(wire, wire.ref),
          wires.record,
        );
      const openAttachment = () =>
        second.page.evaluate(
          ({ attachment, record }) =>
            recoveryFixture.readAttachment(
              attachment,
              attachment.ref,
              record.ref.record_id,
            ),
          wires,
        );
      assert.equal(await currentRecipients(), null);
      assert.ok(
        await second.page.getByText("открыть архив не получится", {
          exact: false,
        }).isVisible(),
      );
      assert.equal(
        await openRecord(),
        null,
        "The second device started with the first device's record key",
      );
      assert.equal(
        await openAttachment(),
        null,
        "The second device started with the first device's attachment key",
      );

      await t.test("wrong code, changed ciphertext and wrong age profile stay locked", async () => {
        const wrongCode = (code[0] === "2" ? "3" : "2") + code.slice(1);
        await restore(second.page, backup, wrongCode, "failed");
        const damaged = Buffer.from(backup);
        damaged[damaged.length - 1] ^= 1;
        await restore(second.page, damaged, code, "failed");
        const otherProfile = Buffer.from(backup);
        const profile = otherProfile.indexOf(Buffer.from(" 15\n"));
        assert.ok(profile > 0);
        otherProfile.write(" 16\n", profile);
        await restore(second.page, otherProfile, code, "failed");
        assert.equal(await currentRecipients(), null);
      });

      await t.test("both public recipients and the account generation must match", async () => {
        const unrelated = await second.page.evaluate(async () => {
          const { generateIdentity, identityToRecipient } = await import(
            "age-encryption"
          );
          const { generateRecordKey, publicRecordKey } = await import(
            "/hpke_vault.mjs"
          );
          const key = await generateRecordKey();
          return {
            attachment: await identityToRecipient(await generateIdentity()),
            record: await publicRecordKey(key.publicKey),
          };
        });
        for (
          const account of [
            { context: { ...scope, owner_id: 2 }, recipients },
            { context: { ...scope, vault_id: otherVault }, recipients },
            { context: { ...scope, key_epoch: 2 }, recipients },
            {
              context: scope,
              recipients: { ...recipients, attachment: unrelated.attachment },
            },
            {
              context: scope,
              recipients: { ...recipients, record: unrelated.record },
            },
          ]
        ) {
          await setAccount(second.page, account.context, account.recipients);
          await restore(second.page, backup, code, "failed");
          assert.equal(await currentRecipients(), null);
        }
        await setAccount(second.page, scope, recipients);
      });

      await t.test("wrong families, authenticated metadata changes and the v2 format stay locked", async () => {
        for (
          const [label, invalid] of await invalidBundles(
            second.page,
            backup,
            code,
            recipients,
          )
        ) {
          await restore(second.page, invalid, code, "failed");
          assert.equal(await currentRecipients(), null, label);
        }
      });

      await t.test("one code recovers the PyCA HPKE record and the official age attachment", async () => {
        await restore(
          second.page,
          backup,
          code.toLowerCase().replaceAll("-", " "),
          "restored",
        );
        assert.deepEqual(await currentRecipients(), recipients);
        assert.equal(
          (await openRecord()).payload.body,
          "Confidential fixture 1 — проверка",
        );
        const result = await openAttachment();
        assert.equal(result.media.filename, "fixture.txt");
        assert.equal(result.media.parent_id, wires.record.ref.record_id);
        assert.equal(
          result.text,
          "Synthetic text attachment from the same vault.",
        );
        assert.ok(await hasNoPersistentSecrets(second.page));
        await second.context.close();
        assert.deepEqual(fixture.unexpected, []);
      });
    }),
);

const secondScope = { ...scope, owner_id: 2, vault_id: otherVault };
const fixtureNow = 1760000000;
const pageFormat = "threaddock.private-vault.timeline-page.v1";

function timelinePage(account, records, cursor = null, next_cursor = null) {
  return { format: pageFormat, ...account, cursor, next_cursor, records };
}

async function createFixtureKeys(page) {
  await page.locator("#create").click();
  await page.locator("#status[data-result=created]").waitFor();
  await page.locator("#hide-code").click();
  return page.evaluate(() => recoveryFixture.publicRecipients());
}

function prepareTimeline(page, pages) {
  return page.evaluate(({ pages, initialTime }) => {
    const records = new Map(pages.map((page) => [page.cursor, page]));
    const calls = [];
    let held, waiting, now = initialTime, aborted = 0;
    async function readPage(request, signal) {
      calls.push(request);
      const value = records.get(request.cursor);
      if (request.cursor !== held) return value;
      held = undefined;
      // The response can arrive even if the transport has seen cancellation.
      return await new Promise((resolve) => {
        signal.addEventListener("abort", () => {
          aborted++;
        }, { once: true });
        waiting = () => resolve(value);
      });
    }
    globalThis.timelineTransport = {
      hold(cursor) {
        held = cursor;
      },
      waiting() {
        return Boolean(waiting);
      },
      release() {
        waiting?.();
        waiting = undefined;
      },
      abortCount() {
        return aborted;
      },
      calls() {
        return calls;
      },
      clock(value) {
        now = value;
      },
    };
    return recoveryFixture.showTimeline(readPage, () => now);
  }, { pages, initialTime: fixtureNow });
}

async function loadTimelinePage(page, status = "loaded") {
  await page.locator("#timeline-next").click();
  await page.locator("#timeline-status[data-result=" + status + "]").waitFor({ state: "attached" });
}

function timelineRows(page) {
  return page.locator("#timeline-list > li");
}

test(
  "Chromium opens and searches bounded timelines locally in two independent accounts",
  { timeout: 90_000 },
  (t) =>
    withFixture(async (browser, fixture) => {
      const first = await device(browser, fixture);
      const second = await device(browser, fixture, undefined, secondScope);
      const [firstKeys, secondKeys] = await Promise.all([
        createFixtureKeys(first.page),
        createFixtureKeys(second.page),
      ]);
      const { kind, payload } = pythonFixture("prototypes.private_vault.timeline_rehearsal", [
        { scope, recipient: firstKeys.record },
        { scope: secondScope, recipient: secondKeys.record },
      ]);
      assert.equal(kind, "timeline");
      const { original, earlier, latest, route, chat, edit_only, other, wrong_key, unsupported, tampered } = payload;
      const damaged = Buffer.from(tampered.ciphertext, "base64");
      damaged[damaged.length - 1] ^= 1;
      const firstPages = [
        timelinePage(scope, [latest, wrong_key, other], null, "older"),
        timelinePage(scope, [
          earlier,
          original,
          route,
          chat,
          edit_only,
          {
            ...tampered,
            ciphertext: damaged.toString("base64"),
          },
          latest,
          unsupported,
          null,
        ], "older"),
      ];
      const secondPage = timelinePage(secondScope, [other, latest]);
      const search = first.page.locator("#timeline-search");
      const details = first.page.locator("#timeline-details");
      const message = () => first.page.getByRole("button", { name: /Правка бета/ });

      await t.test("newer edit survives older pages, search stays local, and metadata grants no actions", async () => {
        assert.ok(await prepareTimeline(first.page, firstPages));
        await loadTimelinePage(first.page);
        assert.equal(await timelineRows(first.page).count(), 1);
        await loadTimelinePage(first.page);
        assert.equal(await timelineRows(first.page).count(), 4);
        await message().click();
        assert.equal(await details.locator("article").count(), 3);
        assert.deepEqual(await details.locator("article > p:first-of-type").allTextContents(), [
          "Правка бета <img src=https://fixture.invalid/no>",
          "Прежняя правка гамма",
          "Исходный текст альфа",
        ]);
        assert.ok(await details.getByText("Защищённое, Исчезающее").isVisible());
        assert.ok(await details.getByText("synthetic-1.txt", { exact: true }).first().isVisible());
        assert.equal(await details.locator("a, img, [download]").count(), 0);
        assert.equal(await first.page.getByText("Эта строка не должна появиться").count(), 0);
        assert.ok(!(await details.textContent()).includes("fixture-file-token-"));
        await first.page.getByRole("button", { name: "Правка без исходного сообщения" }).click();
        assert.equal(await details.locator("article").count(), 1);
        await search.fill("ГАММА");
        assert.equal(await timelineRows(first.page).count(), 1);
        await search.fill("Запись второго");
        assert.equal(await timelineRows(first.page).count(), 0);
        assert.deepEqual(await first.page.evaluate(() => timelineTransport.calls()), [
          { cursor: null, limit: 32 },
          { cursor: "older", limit: 32 },
        ]);
        await first.page.evaluate((value) => timelineTransport.clock(value), fixtureNow + 60);
        await search.fill("");
        assert.equal(await timelineRows(first.page).count(), 0, "Expired versions remained in the local index");
        assert.equal(await details.locator("article").count(), 0);
      });

      await t.test("owner scope, page size and cursor limits refuse invalid input", async () => {
        for (
          const invalid of [
            timelinePage(scope, [latest]),
            timelinePage(secondScope, Array(33).fill(other)),
            timelinePage(secondScope, [{ ...other, ciphertext: "A".repeat(512 * 1024 + 4) }]),
            timelinePage(secondScope, [], null, "bad/path"),
          ]
        ) {
          assert.ok(await prepareTimeline(second.page, [invalid]));
          await loadTimelinePage(second.page, "unavailable");
          assert.equal(await timelineRows(second.page).count(), 0);
        }
        assert.ok(await prepareTimeline(second.page, [secondPage]));
        await loadTimelinePage(second.page);
        assert.equal(await timelineRows(second.page).count(), 1);
        assert.ok(await second.page.getByRole("button", { name: "Запись второго владельца" }).isVisible());
        assert.equal(await second.page.getByRole("button", { name: /Правка бета/ }).count(), 0);
      });

      await t.test("a new browsing window releases old plaintext before advancing", async () => {
        const cursor = (index) => index ? "page-" + index : null;
        const pages = Array.from(
          { length: 9 },
          (_, i) => timelinePage(secondScope, i === 0 ? [other] : [], cursor(i), i === 8 ? null : cursor(i + 1)),
        );
        assert.ok(await prepareTimeline(second.page, pages));
        for (let i = 0; i < 8; i++) await loadTimelinePage(second.page);
        assert.equal(await timelineRows(second.page).count(), 1);
        await second.page.getByRole("button", { name: "Загрузить следующую часть" }).click();
        await second.page.locator("#timeline-status[data-result=loaded]").waitFor({ state: "attached" });
        assert.equal(await timelineRows(second.page).count(), 0);
      });

      await t.test("cancel and lock discard views even if the old response arrives", async () => {
        assert.ok(await prepareTimeline(first.page, firstPages));
        const loadHeld = async () => {
          await loadTimelinePage(first.page);
          await search.fill("бета");
          await message().click();
          assert.equal(await details.locator("article").count(), 1);
          await first.page.evaluate(() => timelineTransport.hold("older"));
          await first.page.locator("#timeline-next").click();
          await first.page.waitForFunction(() => timelineTransport.waiting());
        };
        await loadHeld();
        await first.page.locator("#timeline-clear").click();
        assert.equal(await first.page.evaluate(() => timelineTransport.abortCount()), 1);
        await first.page.evaluate(() => timelineTransport.release());
        await first.page.locator("#timeline-status[data-result=cleared]").waitFor();
        assert.equal(await timelineRows(first.page).count(), 0);
        assert.equal(await details.locator("article").count(), 0);
        assert.equal(await search.inputValue(), "");
        await loadHeld();
        await first.page.locator("#timeline-lock").click();
        assert.equal(await first.page.evaluate(() => timelineTransport.abortCount()), 2);
        await first.page.evaluate(() => timelineTransport.release());
        assert.ok(await first.page.locator("#timeline").isHidden());
        assert.equal(await timelineRows(first.page).count(), 0);
        assert.equal(await details.locator("article").count(), 0);
        assert.equal(await first.page.evaluate(() => recoveryFixture.publicRecipients()), null);
        assert.ok(await hasNoPersistentSecrets(first.page));
        assert.ok(await hasNoPersistentSecrets(second.page));
        assert.deepEqual(fixture.unexpected, []);
      });
      await first.context.close();
      await second.context.close();
    }),
);
