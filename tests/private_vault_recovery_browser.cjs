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

async function device(browser, fixture, recipients) {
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
  await setAccount(page, scope, recipients);
  return { context, page };
}

function setAccount(page, context, recipients) {
  return page.evaluate(
    ({ context, recipients }) => recoveryFixture.setAccount(context, recipients),
    { context, recipients },
  );
}

function serverCiphertexts(recipients) {
  // The sealer receives only public recipients and the synthetic account.
  const sealed = spawnSync(process.env.VAULT_PYTHON || "python3", [
    "-B",
    "-m",
    "prototypes.private_vault.recovery_rehearsal",
    "--age",
    process.env.VAULT_AGE || "age",
  ], {
    cwd: path.resolve(__dirname, ".."),
    input: JSON.stringify({ scope, recipients }) + "\n",
    timeout: 35000,
  });
  assert.equal(
    sealed.status,
    0,
    sealed.stderr?.toString() || sealed.error?.message ||
      "Could not seal the synthetic vault fixtures",
  );
  const { kind, payload } = JSON.parse(sealed.stdout);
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
        keys: { attachment: record, record: attachment },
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

test(
  "Chromium restores both private vault keys from one copy on a separate device",
  { timeout: 90_000 },
  async (t) => {
    const fixture = await startFixture();
    let browser;
    try {
      const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
      browser = await chromium.launch(
        executablePath ? { executablePath } : { channel: "chromium" },
      );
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
    } finally {
      try {
        await browser?.close();
      } finally {
        await new Promise((resolve) => fixture.server.close(resolve));
      }
    }
  },
);
