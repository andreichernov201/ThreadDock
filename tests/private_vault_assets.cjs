const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { test } = require("node:test");
const { chromium } = require("playwright");

const root = path.resolve(__dirname, "..");
const client = path.join(root, "prototypes/private_vault/client");
const asset = "vault-client.mjs";
const scope = {
  owner_id: 1,
  vault_id: "79b07f147695460590114e019b31f4c7",
  key_epoch: 1,
};

function sha256(bytes, encoding = "hex") {
  return createHash("sha256").update(bytes).digest(encoding);
}

function build(output) {
  return execFileSync("npm", [
    "run",
    "--prefix",
    client,
    "build:candidate",
    "--",
    output,
  ], {
    cwd: root,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
    timeout: 70000,
  });
}

async function serve(bytes, manifest, unexpected) {
  const html =
    '<!doctype html><meta charset="utf-8"><title>Vault asset check</title>' +
    `<script type="module" src="/${asset}" integrity="${
      manifest.files[asset].integrity
    }"></script>`;
  const server = http.createServer((request, response) => {
    response.setHeader(
      "Content-Security-Policy",
      manifest.content_security_policy,
    );
    response.setHeader("Cache-Control", "no-store");
    response.setHeader("X-Content-Type-Options", "nosniff");
    if (request.method === "GET" && request.url === "/") {
      response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" })
        .end(html);
    } else if (request.method === "GET" && request.url === `/${asset}`) {
      response.writeHead(200, { "Content-Type": "text/javascript" }).end(bytes);
    } else if (request.method === "GET" && request.url === "/favicon.ico") {
      response.writeHead(204).end();
    } else {
      unexpected.push("unlisted static request");
      response.writeHead(404).end();
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  return { origin: `http://127.0.0.1:${server.address().port}`, server };
}

async function device(browser, origin, unexpected) {
  const context = await browser.newContext();
  const page = await context.newPage();
  page.on("pageerror", () => unexpected.push("browser module error"));
  page.on("console", (event) => {
    if (event.type() === "error") unexpected.push("browser console error");
  });
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === origin) {
      return route.continue();
    }
    unexpected.push("off-origin request");
    return route.abort();
  });
  await page.goto(origin);
  return { context, page };
}

function sealTo(recipients) {
  const response = execFileSync(
    process.env.VAULT_PYTHON || "python3",
    [
      "-B",
      "-m",
      "prototypes.private_vault.recovery_rehearsal",
      "--age",
      process.env.VAULT_AGE || "age",
    ],
    {
      cwd: root,
      input: JSON.stringify({ scope, recipients }) + "\n",
      encoding: "utf8",
      stdio: ["pipe", "pipe", "pipe"],
      timeout: 35000,
    },
  );
  const { kind, payload } = JSON.parse(response);
  assert.equal(kind, "ciphertexts");
  return payload;
}

test(
  "the inactive Vault candidate rebuilds exactly and opens real ciphertext in Chromium",
  { timeout: 120000 },
  async (t) => {
    const tmp = await fs.mkdtemp(
      path.join(os.tmpdir(), "threaddock-vault-asset-test-"),
    );
    t.after(() => fs.rm(tmp, { recursive: true, force: true }));
    const firstBuild = path.join(tmp, "first");
    const secondBuild = path.join(tmp, "independent second");
    build(firstBuild);
    build(secondBuild);
    const files = [asset, "licenses.txt", "manifest.json"].sort();
    for (const dir of [firstBuild, secondBuild]) {
      assert.deepEqual(
        (await fs.readdir(dir)).sort(),
        files,
      );
    }
    for (const file of files) {
      assert.deepEqual(
        await fs.readFile(path.join(firstBuild, file)),
        await fs.readFile(path.join(secondBuild, file)),
      );
    }
    assert.throws(() => build(firstBuild), /already exists/);
    const rawManifest = await fs.readFile(
      path.join(firstBuild, "manifest.json"),
    );
    const manifest = JSON.parse(rawManifest);
    assert.equal(
      manifest.format,
      "threaddock.private-vault.browser-candidate.v1",
    );
    assert.equal(
      manifest.package_lock_sha256,
      sha256(await fs.readFile(path.join(client, "package-lock.json"))),
    );
    assert.ok(manifest.packages.some(({ name }) => name === "age-encryption"));
    assert.ok(manifest.packages.some(({ name }) => name === "@hpke/core"));
    assert.ok(!manifest.packages.some(({ name }) => name === "esbuild"));
    assert.match(
      manifest.content_security_policy,
      /(?:^|; )script-src 'self'; connect-src 'self';/,
    );
    for (const file of [asset, "licenses.txt"]) {
      const bytes = await fs.readFile(path.join(firstBuild, file));
      assert.deepEqual(manifest.files[file], {
        bytes: bytes.length,
        sha256: sha256(bytes),
        integrity: `sha256-${sha256(bytes, "base64")}`,
      });
    }
    const bytes = await fs.readFile(path.join(firstBuild, asset));
    assert.doesNotMatch(
      bytes.toString("utf8"),
      /recoveryFixture|sourceMappingURL=|\bimport\s*\(/u,
    );
    const unexpected = [];
    const { origin, server } = await serve(bytes, manifest, unexpected);
    t.after(() => new Promise((resolve) => server.close(resolve)));
    const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
    const browser = await chromium.launch(
      executablePath ? { executablePath } : {},
    );
    t.after(() => browser.close());

    const first = await device(browser, origin, unexpected);
    const wrapped = await first.page.evaluate(async (scope) => {
      const bundle = await import("/vault-client.mjs");
      const keys = {
        attachmentIdentity: await bundle.generateIdentity(),
        recordKeyPair: await bundle.generateRecordKey(),
      };
      const { backup, code, recipients } = await bundle.exportRecoveryBundle({
        keys,
        context: scope,
      });
      return { backup: Array.from(backup), code, recipients };
    }, scope);
    await first.context.close();
    const wires = sealTo(wrapped.recipients);
    const second = await device(browser, origin, unexpected);
    const result = await second.page.evaluate(
      async ({ wrapped, wires, scope }) => {
        const bundle = await import("/vault-client.mjs");
        const recovered = await bundle.importRecoveryBundle({
          ...wrapped,
          backup: Uint8Array.from(wrapped.backup),
          context: scope,
        });
        const keyStore = bundle.createDeviceKeyStore();
        const account = { context: scope, recipients: wrapped.recipients };
        const remembered = await keyStore.save({ ...account, keys: recovered });
        const { status, keys } = await bundle.createDeviceKeyStore().load(
          account,
        );
        const timeline = await bundle.openPrivateTimeline({
          context: scope,
          keyPair: keys.recordKeyPair,
          recordRecipient: wrapped.recipients.record,
          readPage: () => ({
            format: "threaddock.private-vault.timeline-page.v1",
            ...scope,
            cursor: null,
            next_cursor: null,
            records: [wires.record],
          }),
          now: () => 1760000000,
        });
        const loaded = await timeline.next();
        const search = timeline.search("confidential fixture");
        timeline.lock();
        const parts = [];
        const ciphertext = bundle.ciphertextBytes(wires.attachment);
        await bundle.readAttachment({
          identity: keys.attachmentIdentity,
          ciphertext: new Blob([ciphertext]).stream(),
          ciphertextSize: ciphertext.length,
          expected: wires.attachment.ref,
          ownerId: scope.owner_id,
          parentId: wires.record.ref.record_id,
          maxBytes: 1024,
          staging: new WritableStream({
            write(chunk) {
              parts.push(chunk);
            },
          }),
        });
        return {
          remembered,
          stored: status,
          paired: typeof bundle.createPairedVaultSession === "function" &&
            typeof bundle.openPairedChallenge === "function",
          attachmentClient: typeof bundle.openPrivateAttachment === "function",
          loaded: loaded.opened,
          body: search[0]?.latest.body,
          lockedResults: timeline.search().length,
          attachment: await new Blob(parts).text(),
        };
      },
      { wrapped, wires, scope },
    );
    assert.deepEqual(result, {
      remembered: true,
      stored: "ready",
      paired: true,
      attachmentClient: true,
      loaded: 1,
      body: "Confidential fixture 1 — проверка",
      lockedResults: 0,
      attachment: "Synthetic text attachment from the same vault.",
    });
    await second.context.close();
    assert.deepEqual(unexpected, []);
  },
);
