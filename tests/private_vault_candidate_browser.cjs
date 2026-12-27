const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { setTimeout: delay } = require("node:timers/promises");
const { test } = require("node:test");
const { chromium } = require("playwright");
const { startVaultHttpFixture } = require("./support_private_vault_http.cjs");

const paths = {
  page: "/private-vault",
  bundle: "/private-vault/assets/vault-client.mjs",
  auth: "/api/auth",
  timeline: "/api/private-vault/v2/timeline/page",
  attachment: "/api/private-vault/v2/attachment",
  capture: "/api/private-vault/v2/capture",
};
const textMarker = "Synthetic candidate visible history";
const erasedMarker = "Synthetic candidate erased history";
const mediaLabel = "Synthetic private attachment";
const mediaFile = "synthetic-private-placeholder.wav";

function url(server, assertion) {
  return server.origin + paths.page + (assertion ? "#" + new URLSearchParams({ tgWebAppData: assertion }) : "");
}

async function state(page, expected) {
  await page.waitForFunction((wanted) => {
    const status = document.querySelector("#vault-status").dataset.result;
    return status === wanted || status === "failed" || status === "waiting";
  }, expected);
  assert.equal(await page.locator("#vault-status").getAttribute("data-result"), expected);
}

async function load(page) {
  await page.locator("#timeline-next").click();
  await page.locator("#timeline-status[data-result=loaded]").waitFor({ state: "attached" });
}

async function startDevice(browser, server, viewport, wire, unexpected) {
  const context = await browser.newContext({ viewport, acceptDownloads: true });
  const page = await context.newPage();
  page.setDefaultTimeout(13_000);
  // Only test instrumentation; the compiled module has no test APIs or stored credentials.
  await page.addInitScript(() => {
    const revoke = URL.revokeObjectURL;
    globalThis.revokedURLs = [];
    URL.revokeObjectURL = (href) => {
      globalThis.revokedURLs.push(href);
      revoke.call(URL, href);
    };
  });
  await page.route("**/*", (route) => {
    const link = new URL(route.request().url());
    if (link.origin === server.origin) return route.continue();
    unexpected.push("non-local request");
    return route.abort();
  });
  page.on("pageerror", () => unexpected.push("page JS error"));
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/api/")) wire.push({ path, data: request.postData() });
  });
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    if (!/^Failed to load resource: the server responded with a status of (?:400|401|403|423)\b/.test(message.text())) {
      unexpected.push("unexpected browser console error");
    }
  });
  return { context, page };
}

async function openMedia(page) {
  await page.getByRole("button", { name: mediaLabel }).click();
  const response = page.waitForResponse((response) => new URL(response.url()).pathname === paths.attachment);
  await page.getByRole("button", { name: "Открыть " + mediaFile }).click();
  const streaming = await response;
  assert.equal(streaming.status(), 200);
  assert.equal(streaming.headers()["content-type"], "application/octet-stream");
  assert.equal(streaming.headers()["cache-control"], "no-store");
  await page.waitForFunction(() => document.querySelector("#vault-media-body audio")?.readyState >= 1);
  // The actual browser decoder recognizes the test waveform in the verified Blob.
  const media = page.locator("#vault-media-body audio");
  const metadata = await media.evaluate((audio) => ({
    url: audio.src,
    duration: audio.duration,
    noDownload: audio.controlsList.contains("nodownload"),
  }));
  assert.ok(metadata.url.startsWith("blob:"));
  assert.equal(metadata.duration, 2);
  assert.equal(metadata.noDownload, true);
  await page.locator("#vault-media button").click();
  await page.locator("#vault-media").waitFor({ state: "hidden" });
  // The dialog hides before its queued close event removes the player.
  await media.waitFor({ state: "detached", timeout: 5000 });
  assert.equal(await media.count(), 0);
  assert.ok(await page.evaluate((href) => globalThis.revokedURLs.includes(href), metadata.url));
}

async function enter(server, page, owner, extra) {
  const { assertion } = await server.send({ op: "launch", owner, ...extra });
  if (page.url().startsWith(server.origin + paths.page)) await page.goto("about:blank");
  await page.goto(url(server, assertion));
  return assertion;
}

async function withCandidate(run) {
  const compiled = process.env.VAULT_CANDIDATE_DIR, manifest = process.env.VAULT_CANDIDATE_SHA256;
  assert.ok(compiled && manifest && process.env.VAULT_AGE, "Build and pin the candidate first; see its guide");
  const server = await startVaultHttpFixture(
    { compiled, manifest, age: process.env.VAULT_AGE },
    { module: "tests.private_vault_candidate_fixture" },
  );
  const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
  let browser;
  try {
    browser = await chromium.launch(executablePath ? { executablePath } : { channel: "chromium" });
    return await run(server, browser);
  } finally {
    await browser?.close();
    await server.close();
  }
}

test("actual optional Vault page uses the pinned bundle, signed accounts and local archive playback", {
  timeout: 180_000,
}, (t) =>
  withCandidate(async (server, browser) => {
    const unexpected = [], wire = [];
    const mobile = await startDevice(browser, server, { width: 390, height: 844 }, wire, unexpected);
    const desktop = await startDevice(browser, server, { width: 1200, height: 900 }, wire, unexpected);
    const page = mobile.page;
    let code, backup, timelineCall;
    await t.test("the optional route pins matching SRI and adds nothing to the archive home", async () => {
      const [legacy, pageResponse, receipt, bundle, rejected] = await Promise.all([
        fetch(server.origin + "/"),
        fetch(server.origin + paths.page),
        fetch(server.origin + "/private-vault/assets/manifest.json"),
        fetch(server.origin + paths.bundle),
        fetch(server.origin + "/assets/private-vault.html"),
      ]);
      assert.equal(legacy.status, 200);
      assert.ok(!(await legacy.text()).includes("data-private-vault-candidate"));
      assert.equal(rejected.status, 404);
      const sri = (await receipt.json()).files["vault-client.mjs"].integrity;
      assert.ok((await pageResponse.text()).includes('integrity="' + sri + '"'));
      const csp = pageResponse.headers.get("content-security-policy");
      assert.equal(
        csp,
        `default-src 'none'; script-src '${sri}'; ` +
          "style-src 'self'; font-src 'self'; img-src 'self' blob:; media-src blob:; " +
          "connect-src 'self'; worker-src 'none'; object-src 'none'; base-uri 'none'; " +
          "form-action 'none'; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
      );
      assert.equal(pageResponse.headers.get("cache-control"), "no-store");
      assert.equal(bundle.headers.get("content-type"), "text/javascript");
      await page.goto(url(server));
      await state(page, "entry");
      assert.equal(wire.length, 0);
    });

    await t.test("the real archive auth and both fresh vault proofs run before separate consent", async () => {
      await enter(server, page, 41);
      await state(page, "empty");
      await page.locator("#vault-create").click();
      await state(page, "ready");
      const captureCalls = () => wire.filter((request) => request.path === paths.capture).length;
      assert.equal(captureCalls(), 0);
      code = await page.locator("#vault-recovery-code").textContent();
      assert.ok(/^[A-HJ-NP-Z2-9]{4}(?:-[A-HJ-NP-Z2-9]{4}){6}$/.test(code));
      const saved = page.waitForEvent("download");
      await page.locator("#vault-save").click();
      backup = await fs.readFile(await (await saved).path());
      assert.ok(backup.subarray(0, 20).toString().startsWith("age-encryption.org/"));
      await page.locator("#vault-copy-hide").click();
      assert.equal(await page.locator("#vault-recovery-code").textContent(), "");
      await page.locator("#vault-capture").click();
      await state(page, "capture-on");
      assert.equal(captureCalls(), 1);
      assert.deepEqual(await server.send({ op: "capture", owner: 41 }), { ok: true });
      const incoming = page.waitForRequest((request) => new URL(request.url()).pathname === paths.timeline);
      await load(page);
      timelineCall = (await incoming).postDataJSON();
      assert.ok(await page.getByRole("button", { name: textMarker }).isVisible());
      assert.ok(await page.getByRole("button", { name: erasedMarker }).isVisible());
      const before = wire.length;
      await page.locator("#timeline-search").fill("VISIBLE HISTORY");
      assert.equal(await page.locator("#timeline-list > li").count(), 1);
      assert.equal(wire.length, before, "Search is local");
      await page.locator("#timeline-search").fill("");
      await openMedia(page);
      // The recovery and file holder are available without overflow on a narrow WebView.
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    });

    await t.test("the same device reloads and the other device restores the same visible history", async () => {
      // The shared production admission replenishes one owner request every five seconds.
      await delay(5100);
      await page.reload();
      await state(page, "ready");
      assert.ok(await page.locator("#vault-copy").isHidden());
      await enter(server, desktop.page, 41);
      await state(desktop.page, "recover");
      await desktop.page.locator("#vault-backup").setInputFiles({
        name: "local.age",
        mimeType: "application/octet-stream",
        buffer: backup,
      });
      // Synthetic code never appears in a request.
      await desktop.page.locator("#vault-code").evaluate((field, value) => {
        field.value = value;
      }, code);
      await desktop.page.locator("#vault-restore button").click();
      await state(desktop.page, "ready");
      assert.equal(await desktop.page.locator("#vault-code").inputValue(), "");
      await load(desktop.page);
      assert.ok(await desktop.page.getByRole("button", { name: textMarker }).isVisible());
      await desktop.page.locator("#vault-capture").click();
      await state(desktop.page, "capture-paused");
    });

    await t.test("local lock clears contents and erasure refresh does not restore deleted history", async () => {
      const active = desktop.page;
      await active.locator("#timeline-lock").click();
      await state(active, "locked");
      assert.ok(await active.locator("#timeline").isHidden());
      assert.equal(await active.locator("#timeline-list > li").count(), 0);
      await delay(5100);
      await active.reload();
      await state(active, "device-locked");
      await delay(5100);
      await active.locator("#vault-open").click();
      await state(active, "ready");
      assert.deepEqual(await server.send({ op: "erase-author", owner: 41 }), { ok: true });
      await delay(5100);
      await load(active);
      assert.equal(await active.getByRole("button", { name: erasedMarker }).count(), 0);
      assert.ok(await active.getByRole("button", { name: textMarker }).isVisible());
      assert.deepEqual(await server.send({ op: "revoke", owner: 41 }), { ok: true });
      await active.locator("#timeline-clear").click();
      await active.locator("#timeline-next").click();
      await state(active, "entry");
      assert.equal(await active.locator("#timeline-list > li").count(), 0);
    });

    await t.test("optional PIN, another account and stale or legacy-only assertions cannot open the owner data", async () => {
      const active = desktop.page;
      const auth = active.waitForResponse((response) => new URL(response.url()).pathname === paths.auth);
      const assertion = await enter(server, active, 42);
      const credentials = await (await auth).json();
      await state(active, "pin");
      assert.ok(await active.locator("#timeline").isHidden());
      await active.locator("#vault-pin").fill("463812");
      await active.locator("#vault-unlock button").click();
      await state(active, "empty");
      const denied = await active.evaluate(async ({ path, token, csrf, data }) => {
        const response = await fetch(path, {
          method: "POST",
          headers: { Authorization: "Bearer " + token, "X-CSRF-Token": csrf, "Content-Type": "application/json" },
          body: JSON.stringify(data),
        });
        return response.status;
      }, {
        path: paths.timeline,
        token: credentials.token,
        csrf: credentials.csrf,
        data: { ...timelineCall, init_data: assertion },
      });
      assert.equal(denied, 403);
      await enter(server, active, 41, { age: 301 });
      await state(active, "entry");
      await enter(server, active, 42, { legacy_only: true });
      await state(active, "pin");
      await active.locator("#vault-pin").fill("463812");
      await active.locator("#vault-unlock button").click();
      await state(active, "entry");
      assert.equal(await active.locator("#timeline-list > li").count(), 0);
      assert.ok(
        await active.evaluate(async () =>
          !localStorage.length && !sessionStorage.length && !document.cookie && (await caches.keys()).length === 0
        ),
      );
    });

    for (const { data } of wire) {
      assert.ok(
        ![code, textMarker, erasedMarker, mediaFile, "VISIBLE HISTORY"].filter(Boolean).some(
          (secret) => data?.includes(secret),
        ),
        "Local archive data was sent over HTTP",
      );
    }
    assert.deepEqual(unexpected, []);
  }));

test("an HTTP 423 clears the recovery copy before reopening the same PIN session", {
  timeout: 45_000,
}, () =>
  withCandidate(async (server, browser) => {
    const wire = [], unexpected = [];
    const { page, context } = await startDevice(browser, server, { width: 390, height: 844 }, wire, unexpected);
    const auth = page.waitForResponse((response) => new URL(response.url()).pathname === paths.auth);
    await enter(server, page, 42);
    const { token, csrf } = await (await auth).json();
    await state(page, "pin");
    await page.locator("#vault-pin").fill("463812");
    await page.locator("#vault-unlock button").click();
    await state(page, "empty");

    await page.locator("#vault-create").click();
    await state(page, "ready");
    const recovery = page.locator("#vault-copy");
    const code = await page.locator("#vault-recovery-code").textContent();
    const copy = await page.locator("#vault-save").getAttribute("href");
    assert.ok(await recovery.isVisible());
    assert.ok(code.length > 0 && copy.startsWith("blob:"));
    await page.locator("#timeline-search").fill("Clear this local search");

    // The actual archive lock revokes proof scope but not the bearer session.
    const locked = await context.request.post(server.origin + "/api/lock", {
      headers: { Authorization: "Bearer " + token, "X-CSRF-Token": csrf, Origin: server.origin },
      data: {},
    });
    assert.equal(locked.status(), 200);
    const denied = page.waitForResponse((response) => new URL(response.url()).pathname === paths.capture);
    await page.locator("#vault-capture").click();
    assert.equal((await denied).status(), 423);
    await state(page, "pin");
    assert.ok(await recovery.isHidden());
    assert.equal(await page.locator("#vault-recovery-code").textContent(), "");
    assert.equal(await page.locator("#vault-save").getAttribute("href"), null);
    assert.ok(await page.evaluate((href) => globalThis.revokedURLs.includes(href), copy));
    assert.ok(await page.locator("#timeline").isHidden());
    assert.equal(await page.locator("#timeline-search").inputValue(), "");
    assert.equal(await page.locator("#vault-pin").inputValue(), "");

    const reopened = page.waitForRequest((request) => new URL(request.url()).pathname === "/api/unlock");
    await page.locator("#vault-pin").fill("463812");
    await page.locator("#vault-unlock button").click();
    const headers = await (await reopened).allHeaders();
    assert.ok(headers.authorization === "Bearer " + token && headers["x-csrf-token"] === csrf);
    await state(page, "ready");
    assert.ok(await recovery.isHidden());
    assert.ok(await page.locator("#timeline").isVisible());
    assert.equal(await page.locator("#vault-capture").textContent(), "Включить сохранение");
    assert.equal(wire.filter((item) => item.path === paths.auth).length, 1);
    assert.ok(!wire.some((item) => item.data?.includes(code)), "Recovery code reached the network");
    assert.deepEqual(unexpected, []);
  }));
