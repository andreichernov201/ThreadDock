const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");

const timelinePath = "/api/private-vault/v2/timeline/page";
const attachmentPath = "/api/private-vault/v2/attachment";

const pairedPaths = new Set([
  timelinePath,
  "/api/private-vault/v2/status",
  "/api/private-vault/v2/enrollment/begin",
  "/api/private-vault/v2/recovery/begin",
  "/api/private-vault/v2/proof/confirm",
  "/api/private-vault/v2/capture",
  "/api/lock",
  "/api/logout",
]);

function proxyCiphertext(req, res, port, route, unexpected) {
  // Fixed localhost endpoint for the test. No raw request body or session is logged.
  const allowed = [
    "authorization",
    "x-csrf-token",
    "content-type",
    "content-length",
    "origin",
  ];
  const headers = Object.fromEntries(
    allowed.map((name) => [name, req.headers[name]]).filter(([, value]) =>
      typeof value === "string"
    ),
  );
  const upstream = http.request({
    hostname: "127.0.0.1",
    port,
    path: route,
    method: "POST",
    headers,
  }, (response) => {
    const received = {
      "Content-Type": response.headers["content-type"] ?? "application/json",
      "Cache-Control": response.headers["cache-control"] ?? "no-store",
    };
    if (response.headers["content-length"]) {
      received["Content-Length"] = response.headers["content-length"];
    }
    res.writeHead(response.statusCode, received);
    response.once("aborted", () => res.destroy());
    response.pipe(res);
  });
  upstream.on("error", () => {
    if (res.destroyed || req.destroyed) return;
    unexpected.push("local ciphertext request failed");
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
  "/device_keys.mjs",
  "/paired_http.mjs",
  "/paired_proof.mjs",
  "/paired_proof_wire.mjs",
  "/paired_session.mjs",
  "/private_keyset.mjs",
  "/vault_http.mjs",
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
  "/attachment_http.mjs",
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

async function startFixture({ httpRead, paired, attachmentRead }) {
  const routes = new Set(paired ? pairedPaths : httpRead ? [timelinePath] : []);
  if (attachmentRead) routes.add(attachmentPath);
  const importMap = JSON.stringify({ imports: vendor });
  const html = (await fs.readFile(path.join(client, "browser/recovery.html"), "utf8"))
    .replace(
      "<!-- FIXTURE_IMPORT_MAP -->",
      `<script type="importmap">${importMap}</script>`,
    );
  const csp = `default-src 'none'; script-src 'self' 'sha256-${digest(importMap, "base64")}'; ` +
    "connect-src " + (routes.size ? "'self'" : "'none'") + "; " +
    (attachmentRead ? "media-src blob:; " : "") +
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
  const unexpected = [];
  let timelinePort;
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://fixture.invalid");
    res.setHeader("Content-Security-Policy", csp);
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("X-Content-Type-Options", "nosniff");
    if (
      timelinePort && routes.has(url.pathname) && req.method === "POST" &&
      !url.search
    ) {
      proxyCiphertext(req, res, timelinePort, url.pathname, unexpected);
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
    routes,
    attachmentRead,
    bindTimeline(port) {
      if (
        !routes.size || !Number.isSafeInteger(port) || port < 1 || port > 65535
      ) {
        throw new Error("Invalid local service");
      }
      timelinePort = port;
    },
    origin: `http://127.0.0.1:${server.address().port}`,
  };
}

async function device(
  browser,
  fixture,
  recipients,
  accountScope = scope,
  existingContext,
) {
  const context = existingContext ?? await browser.newContext({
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
      message.type() === "error" &&
      [...fixture.routes].some((route) => message.location().url === fixture.origin + route) &&
      /^Failed to load resource: the server responded with a status of (?:401|403|423)(?: \([A-Za-z ]+\))?$/
        .test(
          message.text(),
        )
    ) return;
    if (
      fixture.attachmentRead && message.type() === "error" &&
      message.location().url === fixture.origin + attachmentPath &&
      message.text() === "Failed to load resource: net::ERR_ABORTED"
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

async function withFixture(run, { httpRead = false, paired = false, attachmentRead = false } = {}) {
  const fixture = await startFixture({ httpRead, paired, attachmentRead });
  let browser;
  try {
    const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
    browser = await chromium.launch(
      executablePath ? { executablePath } : { channel: "chromium" },
    );
    await run(browser, fixture);
  } finally {
    try {
      await browser?.close();
    } finally {
      await new Promise((resolve) => fixture.server.close(resolve));
    }
  }
}

module.exports = {
  attachmentPath,
  device,
  digest,
  hasNoPersistentSecrets,
  scope,
  setAccount,
  timelinePath,
  withFixture,
};
