const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");

const timelinePath = "/api/private-vault/v2/timeline/page";

function proxyTimeline(req, res, port, unexpected) {
  // Fixed localhost endpoint for the test. No raw request body or session is logged.
  const allowed = ["authorization", "x-csrf-token", "content-type", "content-length", "origin"];
  const headers = Object.fromEntries(
    allowed.map((name) => [name, req.headers[name]]).filter(([, value]) => typeof value === "string"),
  );
  const upstream = http.request({
    hostname: "127.0.0.1",
    port,
    path: timelinePath,
    method: "POST",
    headers,
  }, (response) => {
    res.writeHead(response.statusCode, {
      "Content-Type": response.headers["content-type"] ?? "application/json",
      "Cache-Control": response.headers["cache-control"] ?? "no-store",
    });
    response.pipe(res);
  });
  upstream.on("error", () => {
    if (res.destroyed || req.destroyed) return;
    unexpected.push("local timeline request failed");
    if (!res.headersSent) res.writeHead(502);
    res.end();
  });
  res.once("close", () => {
    if (!res.writableEnded) upstream.destroy();
  });
  req.pipe(upstream);
}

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
  "/timeline_http.mjs",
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
function digest(value, format = "hex") {
  return createHash("sha256").update(value).digest(format);
}

async function startFixture(httpRead) {
  const importMap = JSON.stringify({ imports: vendor });
  const html = (await fs.readFile(path.join(client, "browser/recovery.html"), "utf8"))
    .replace(
      "<!-- FIXTURE_IMPORT_MAP -->",
      `<script type="importmap">${importMap}</script>`,
    );
  const csp = `default-src 'none'; script-src 'self' 'sha256-${digest(importMap, "base64")}'; ` +
    "connect-src " + (httpRead ? "'self'" : "'none'") + "; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
  const unexpected = [];
  let timelinePort;
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://fixture.invalid");
    res.setHeader("Content-Security-Policy", csp);
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("X-Content-Type-Options", "nosniff");
    if (httpRead && timelinePort && url.pathname === timelinePath && req.method === "POST" && !url.search) {
      proxyTimeline(req, res, timelinePort, unexpected);
      return;
    }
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
    httpRead,
    bindTimeline(port) {
      if (!httpRead || !Number.isSafeInteger(port) || port < 1 || port > 65535) {
        throw new Error("Invalid local service");
      }
      timelinePort = port;
    },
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
  page.on("console", (message) => {
    // Chromium reports our deliberately denied HTTP request even if app JS is silent.
    if (
      fixture.httpRead && message.type() === "error" &&
      message.location().url === fixture.origin + timelinePath &&
      /^Failed to load resource: the server responded with a status of 403(?: \(Forbidden\))?$/.test(message.text())
    ) return;
    fixture.unexpected.push("browser console output");
  });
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

function hasNoPersistentSecrets(page) {
  return page.evaluate(async () =>
    localStorage.length === 0 && sessionStorage.length === 0 &&
    !document.cookie &&
    (await indexedDB.databases()).length === 0 &&
    (await caches.keys()).length === 0
  );
}

async function withFixture(run, { httpRead = false } = {}) {
  const fixture = await startFixture(httpRead);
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

module.exports = { device, digest, hasNoPersistentSecrets, scope, setAccount, timelinePath, withFixture };
