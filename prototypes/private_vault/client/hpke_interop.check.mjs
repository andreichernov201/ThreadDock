import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { createInterface } from "node:readline";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { Aes128Gcm, CipherSuite, DhkemX25519HkdfSha256, HkdfSha256 } from "@hpke/core";
import { generateIdentity } from "age-encryption";
import {
  exportRecordPrivateKey, generateRecordKey, importRecordPrivateKey, openHpkeChallenge, publicRecordKey, readHpkeMessage,
} from "./hpke_vault.mjs";
import { readMessage } from "./read_record.mjs";
import { ciphertextBytes } from "./vault_wire.mjs";

const root = fileURLToPath(new URL("../../..", import.meta.url));
const now = 1760000000;
const proofDenied = /Cannot confirm private vault key/;
const recordDenied = /Cannot open private vault record/;

async function nodeClient() {
  const keys = await Promise.all([generateRecordKey(), generateRecordKey()]);
  return {
    recipients: () => Promise.all(keys.map((key) => publicRecordKey(key.publicKey))),
    recover: async (index) => {
      const raw = await exportRecordPrivateKey(keys[index].privateKey);
      try {
        keys[index] = await importRecordPrivateKey(raw);
      } finally {
        raw.fill(0);
      }
      return publicRecordKey(keys[index].publicKey);
    },
    proof: (slot, wire, expected) => openHpkeChallenge({ keyPair: keys[slot], wire, expected, now }),
    record: (index, wire, expected, ownerId) => readHpkeMessage({
      keyPair: keys[index], ciphertext: ciphertextBytes(wire), expected, ownerId,
    }),
    keys,
  };
}

async function rehearse(client) {
  const fixture = spawn(
    process.env.VAULT_PYTHON || "python3",
    ["-B", "-m", "prototypes.private_vault.hpke_rehearsal"],
    { cwd: root, timeout: 15_000, stdio: ["pipe", "pipe", "pipe"] },
  );
  const exit = once(fixture, "close");
  let stderr = "";
  fixture.stderr.setEncoding("utf8").on("data", (chunk) => { stderr = (stderr + chunk).slice(-4096); });
  const reader = createInterface({ input: fixture.stdout });
  const lines = reader[Symbol.asyncIterator]();
  const send = (payload) => fixture.stdin.write(JSON.stringify(payload) + "\n");
  async function stage(kind) {
    const next = await lines.next();
    assert.equal(next.done, false, `HPKE fixture stopped before ${kind}`);
    const value = JSON.parse(next.value);
    assert.equal(value.kind, kind);
    return value.payload;
  }
  try {
    const recipients = await client.recipients();
    send(recipients);
    const challenges = await stage("enroll");
    const expected = (ownerId) => ({ owner_id: ownerId, key_epoch: 0, purpose: "enroll" });
    await assert.rejects(client.proof(1, challenges[0], expected(1)), proofDenied);
    const stale = { ...challenges[0], ref: { ...challenges[0].ref, consent_epoch: 1 } };
    await assert.rejects(client.proof(0, stale, expected(1)), proofDenied);
    send(await Promise.all(challenges.map((wire, index) => client.proof(index, wire, expected(index + 1)))));
    const recover = await stage("recover");
    const scope = { owner_id: 1, key_epoch: 1, purpose: "recover", vault_id: challenges[0].ref.vault_id };
    await assert.rejects(client.proof(0, recover, { ...scope, purpose: "enroll" }), proofDenied);
    assert.equal(await client.recover(0), recipients[0]);
    send(await client.proof(0, recover, scope));
    const records = await stage("records");
    fixture.stdin.end();
    const [status] = await exit;
    assert.equal(status, 0, stderr);
    for (const [index, wire] of records.entries()) {
      const ownerId = index + 1;
      const capture = await client.record(index, wire, wire.ref, ownerId);
      assert.equal(capture.payload.body, `Confidential fixture ${ownerId} — проверка`);
      assert.equal(capture.connection_id, `fixture-routing-${ownerId}`);
      assert.equal(capture.payload.media[0].file_id, `fixture-file-token-${ownerId}`);
    }
    await assert.rejects(client.record(1, records[0], records[0].ref, 1), recordDenied);
    return records;
  } catch (error) {
    fixture.kill();
    await exit;
    throw new Error(stderr || error.message, { cause: error });
  } finally {
    reader.close();
  }
}

test("RFC 9180 Appendix A.1.1: Web Crypto opens the published base-mode vector", async () => {
  const suite = new CipherSuite({ kem: new DhkemX25519HkdfSha256(), kdf: new HkdfSha256(), aead: new Aes128Gcm() });
  const hex = (value) => Uint8Array.from(Buffer.from(value, "hex"));
  // RFC 9180 Appendix A.1.1, sequence 0. This published test key is never enrolled.
  const receiver = await suite.kem.deserializePrivateKey(hex("4612c550263fc8ad58375df3f557aac531d26850903e55a9f23f21d8534e8ac8"));
  const info = hex("4f6465206f6e2061204772656369616e2055726e");
  const enc = hex("37fda3567bdbd628e88668c3c8d7e97d1d1253b6d4ea6d44c150f741f1bf4431");
  const ct = hex("f938558b5d72f1a23810b4be2ab4f84331acc02fc97babc53a52ae8218a355a96d8770ac83d07bea87e13c512a");
  const context = await suite.createRecipientContext({ recipientKey: receiver, enc, info });
  assert.deepEqual(new Uint8Array(await context.open(ct, hex("436f756e742d30"))),
    hex("4265617574792069732074727574682c20747275746820626561757479"));
});

test("PyCA and Node Web Crypto enroll two client keys and open their SQLite records", async (t) => {
  const client = await nodeClient();
  const [wire, other] = await rehearse(client);
  const input = { keyPair: client.keys[0], ciphertext: ciphertextBytes(wire), expected: wire.ref, ownerId: 1 };

  await t.test("substituted record context does not decrypt", async () => {
    for (const field of ["expires_at", "key_epoch", "consent_epoch"]) {
      await assert.rejects(readHpkeMessage({ ...input, expected: { ...input.expected, [field]: input.expected[field] + 1 } }), recordDenied);
    }
    await assert.rejects(readHpkeMessage({ ...input, expected: { ...input.expected, record_id: other.ref.record_id } }), recordDenied);
    await assert.rejects(readHpkeMessage({ ...input, expected: { ...input.expected, vault_id: other.ref.vault_id } }), recordDenied);
    await assert.rejects(readHpkeMessage({ ...input, ownerId: 2 }), recordDenied);
  });

  await t.test("wrong private key, damaged prefix, encapsulation and tag are rejected", async () => {
    await assert.rejects(readHpkeMessage({ ...input, keyPair: { ...client.keys[0], privateKey: client.keys[1].privateKey } }), recordDenied);
    for (const offset of [6, 9, input.ciphertext.length - 1]) {
      const corrupted = input.ciphertext.slice();
      corrupted[offset] ^= 1;
      await assert.rejects(readHpkeMessage({ ...input, ciphertext: corrupted }), recordDenied);
    }
    for (const bytes of [input.ciphertext.slice(0, -1), input.ciphertext.slice(0, 7), new Uint8Array(80 * 1024)]) {
      await assert.rejects(readHpkeMessage({ ...input, ciphertext: bytes }), recordDenied);
    }
  });

  await t.test("private key import refuses the wrong length", async () => {
    await assert.rejects(importRecordPrivateKey(new Uint8Array(31)), /Invalid private vault HPKE key/);
  });

  await t.test("the age reader does not accept or reroute an HPKE record", async () => {
    const identity = await generateIdentity();
    await assert.rejects(readMessage({ ...input, identity }), recordDenied);
    const agePrefix = new TextEncoder().encode("age-encryption.org/v1\n");
    await assert.rejects(readHpkeMessage({ ...input, ciphertext: agePrefix }), recordDenied);
  });
});

// A resolver serves only these fixtures and the two pinned dependency module trees.
// Route fulfillment is local; Chromium does not contact the network for this test.
const chromium = process.env.VAULT_CHROMIUM;
const playwright = process.env.VAULT_PLAYWRIGHT;
test("Chromium Web Crypto enrolls and opens PyCA-sealed records without sending private keys", { skip: !chromium }, async () => {
  const require = createRequire(import.meta.url);
  const { chromium: driver } = require(playwright || "playwright");
  const browser = await driver.launch({ executablePath: chromium });
  const origin = "http://localhost:37491";
  try {
    const page = await browser.newPage();
    const modules = new Set(["/hpke_vault.mjs", "/vault_format.mjs", "/vault_wire.mjs"]);
    await page.route("**/*", async (route) => {
      const url = new URL(route.request().url());
      if (url.origin !== origin || url.pathname.split("/").includes("..")) return route.abort();
      if (url.pathname === "/") {
        return route.fulfill({ contentType: "text/html", body: `<!doctype html><script type="importmap">${JSON.stringify({
          imports: { "@hpke/core": "/@hpke/core/esm/mod.js", "@hpke/common": "/@hpke/common/esm/mod.js" },
        })}</script>` });
      }
      let file;
      if (modules.has(url.pathname)) file = url.pathname.slice(1);
      else if (/^\/@hpke\/(core|common)\/esm\/[A-Za-z0-9_.\/-]+\.js$/.test(url.pathname)) file = "node_modules" + url.pathname;
      else return route.abort();
      return route.fulfill({ contentType: "text/javascript", body: await readFile(new URL(file, import.meta.url)) });
    });
    await page.goto(origin);
    const recipients = await page.evaluate(async () => {
      if (!isSecureContext) throw new Error("Web Crypto needs a secure context");
      const client = await import("/hpke_vault.mjs");
      const { ciphertextBytes } = await import("/vault_wire.mjs");
      const keys = await Promise.all([client.generateRecordKey(), client.generateRecordKey()]);
      globalThis.fixture = { client, ciphertextBytes, keys };
      return await Promise.all(keys.map((key) => client.publicRecordKey(key.publicKey)));
    });
    await rehearse({
      recipients: () => recipients,
      recover: (index) => page.evaluate(async (index) => {
        const { client, keys } = globalThis.fixture;
        const raw = await client.exportRecordPrivateKey(keys[index].privateKey);
        try {
          keys[index] = await client.importRecordPrivateKey(raw);
        } finally {
          raw.fill(0);
        }
        return client.publicRecordKey(keys[index].publicKey);
      }, index),
      proof: (index, wire, expected) => page.evaluate(({ index, wire, expected, now }) => {
        const { client, keys } = globalThis.fixture;
        return client.openHpkeChallenge({ keyPair: keys[index], wire, expected, now });
      }, { index, wire, expected, now }),
      record: (index, wire, expected, ownerId) => page.evaluate(({ index, wire, expected, ownerId }) => {
        const { client, keys, ciphertextBytes } = globalThis.fixture;
        return client.readHpkeMessage({ keyPair: keys[index], ciphertext: ciphertextBytes(wire), expected, ownerId });
      }, { index, wire, expected, ownerId }),
    });
  } finally {
    await browser.close();
  }
});
