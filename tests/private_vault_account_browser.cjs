const { test } = require("node:test");
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const { startVaultHttpFixture } = require("./support_private_vault_http.cjs");

async function accountFixture() {
  const server = await startVaultHttpFixture({
    compiled: process.env.VAULT_CANDIDATE_DIR, manifest: process.env.VAULT_CANDIDATE_SHA256,
    age: process.env.VAULT_AGE, account: true,
  }, { module: "tests.private_vault_candidate_fixture" });
  const browser = await chromium.launch(process.env.VAULT_CHROMIUM
    ? { executablePath: process.env.VAULT_CHROMIUM }
    : { channel: "chromium" });
  const storage = new Map(), sent = [];
  async function open(width, beforeLaunch, extra = {}) {
    const page = await browser.newPage({ viewport: { width, height: 812 }, locale: "ru", ...extra });
    page.setDefaultTimeout(7500);
    page.on("request", (req) => sent.push(req.postData() || ""));
    await page.exposeFunction("bridge", ({ method, params }) => {
      if (method === "saveStorageValue") {
        assert.ok(params.value.length <= 4096);
        storage.set(params.key, params.value);
        return true;
      }
      if (method === "deleteStorageValues") {
        for (const key of params.keys) storage.delete(key);
        return true;
      }
      assert.equal(method, "getStorageValues");
      return Object.fromEntries(params.keys.map((key) => [key, storage.get(key)]));
    });
    await page.addInitScript(() => {
      window.TelegramWebviewProxy = {
        async postEvent(name, raw) {
          if (name !== "web_app_invoke_custom_method") return;
          const data = JSON.parse(raw);
          const result = await window.bridge(data);
          window.Telegram.WebView.receiveEvent("custom_method_invoked", { req_id: data.req_id, result });
        },
      };
    });
    await beforeLaunch?.(page);
    const { assertion } = await server.send({ op: "launch", owner: 41 });
    await page.goto(server.origin + "/#" + new URLSearchParams({ tgWebAppData: assertion }));
    return page;
  }
  async function screenshot(page, name) {
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (process.env.VAULT_SCREEN) await page.screenshot({path: process.env.VAULT_SCREEN + name + ".png"});
  }
  return { server, browser, storage, sent, open, screenshot };
}

function tab(page, key) {
  return page.locator('.vault-archive-shell .bottom-nav [data-view="' + key + '"]');
}

test("Telegram account restores on a clean WebView with no file, prompt or shared browser storage", async () => {
  const { server, browser, storage, sent, open, screenshot } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").waitFor();
    await screenshot(first, "create");
    for (const width of [320, 375, 420, 1080]) {
      await first.setViewportSize({width, height: 812});
      await screenshot(first, "create-" + width);
      const box = id => first.locator("#" + id).boundingBox();
      const primary = await box("vault-create"), remove = await box("privacy-remove");
      const card = await box("vault-access");
      assert.equal(remove.y - card.y - card.height, 16);
      for (const item of [remove, await box("vault-initial-mode"), await box("vault-retention")]) {
        assert.equal(item.x, primary.x);
        assert.equal(item.width, primary.width);
        assert.equal(item.height, primary.height);
      }
    }
    await first.setViewportSize({width: 375, height: 812});
    const statusBox = await first.locator("#vault-status").boundingBox();
    const headingBox = await first.locator(".topbar h1").first().boundingBox();
    const shield = await first.locator(".vault-symbol").boundingBox();
    assert.ok(Math.abs((shield.x + headingBox.x + headingBox.width) / 2 - (statusBox.x + statusBox.width/2)) < 2);
    await first.locator("#vault-create").click();
    await first.locator("#vault-status[data-result=ready]").waitFor({state:"attached"});
    assert.equal(storage.size, 1);
    assert.ok(await first.locator("#vault-copy").isHidden());
    assert.equal((await first.request.get(server.origin + "/api/messages")).status(), 404);
    await first.close();
    await server.send({ op: "capture", owner: 41 });
    const other = await open(1080);
    await other.getByRole("button", { name: /Synthetic candidate visible history/ }).waitFor();
    await screenshot(other, "desktop");
    await other.setViewportSize({width: 375, height: 812});
    await screenshot(other, "mobile");
    assert.equal(await other.locator(".vault-archive-shell .topbar button:visible").count(), 2);
    assert.equal(await other.locator('[data-mode="all"]').evaluate((el) => el.firstChild.nodeType), 3);
    assert.ok(await other.locator("#vault-restore").isHidden());
    assert.ok(await other.locator("#vault-create").isHidden());
    assert.ok(!sent.join("").includes([...storage.values()][0]));
    assert.ok(!sent.join("").includes("AGE-SECRET"));
    assert.deepEqual(await other.locator(".vault-archive-shell .bottom-nav button").allTextContents(),
      ["Лента", "Медиа", "Статистика", "Настройки"]);
    await other.getByRole("button", { name: "Поиск", exact: true }).click();
    await other.locator("#global-search").fill("Synthetic private attachment");
    assert.equal(await other.locator("#archive-vault-feed .event-row").count(), 1);
    await other.locator("#global-search").fill("missing-fixture");
    assert.equal(await other.locator("#archive-vault-feed .event-row").count(), 0);
    await other.locator("#global-search").fill("");
    await tab(other, "stats").click();
    await other.locator(".vault-stats .dashboard-overview").first().waitFor();
    await screenshot(other, "statistics");
    await tab(other, "gallery").click();
    assert.equal(await other.locator(".vault-gallery .media-preview:not([disabled])").count(), 1);
    await screenshot(other, "gallery");
    await other.locator(".vault-gallery .media-preview:not([disabled])").click();
    await other.waitForFunction(() => document.querySelector("#vault-media-body audio")?.readyState >= 1);
    await other.locator("#vault-media button").click();
    await other.locator("#vault-media-body audio").waitFor({ state: "detached" });
    await tab(other, "feed").click();
    const attachmentRow = other.getByRole("button", { name: /Synthetic private attachment/ });
    await attachmentRow.locator(".event-attachment-type svg").waitFor();
    await attachmentRow.click();
    await other.waitForFunction(() => document.querySelector("#archive-vault-details audio")?.readyState >= 1);
    const audio = await other.locator("#archive-vault-details audio").elementHandle();
    assert.ok(await audio.evaluate((node) => node.controls && node.paused));
    assert.ok(await other.locator("#vault-media").isHidden());
    await screenshot(other, "inline-audio");
    assert.equal(await other.locator("#archive-vault-details .attachment-title").count(), 0);
    assert.equal(await other.locator("#archive-vault-details .media-attachment").count(), 0);
    await other.locator("#archive-vault-details .record-toolbar button").click();
    assert.ok(await audio.evaluate((node) => node.paused && !node.hasAttribute("src")));
    await tab(other, "settings").click();
    await other.locator("#vault-notices").waitFor();
    await screenshot(other, "settings");
    assert.ok(await other.locator("#vault-auto_lock").isHidden());
    await other.setViewportSize({width: 1080, height: 812});
    await screenshot(other, "settings-desktop");
    await other.locator("#vault-erase").click();
    await other.locator("#vault-cancel").click();
    assert.equal(await other.locator("#vault-confirm").isVisible(), false);
    await other.locator("#vault-erase").click();
    await other.locator("#vault-approve").click();
    await other.locator("#vault-status[data-result=erased]").waitFor();
    assert.equal(await other.locator("#archive-vault-feed .event-row").count(), 0);
    assert.equal(await other.locator("#vault-settings").getAttribute("data-active"), "no");
    await other.close();
    storage.clear();
    const missing = await open(375);
    await missing.locator("#vault-status[data-result=failed]").waitFor();
    assert.ok(await missing.locator("#vault-create").isHidden());
    assert.ok(await missing.locator("#privacy-remove").isVisible());
    await missing.locator("#privacy-remove").click();
    await missing.locator("#privacy-dialog[open] #privacy-cancel").click();
    // Closing a native dialog dispatches its close event asynchronously.
    // Wait for that handler to restore the prior failure, not merely for
    // the already-visible button beneath the dialog.
    await missing.locator("#privacy-dialog").waitFor({state:"hidden"});
    await missing.locator("#vault-status[data-result=failed]").waitFor();
    assert.ok(await missing.locator("#vault-open").isVisible());
    assert.equal(storage.size, 0);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("returning to Telegram reopens an unlocked archive within the original signed session only", async () => {
  const { server, browser, open } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({op: "capture", owner: 41});
    let logins = 0;
    const page = await open(375, async page => {
      await page.clock.install();
      page.on("request", r => { if (new URL(r.url()).pathname === "/api/auth") logins++; });
    });
    const row = page.getByRole("button", {name: /Synthetic candidate visible history/});
    await row.waitFor();
    const visibility = hidden => page.evaluate(hidden => {
      Object.defineProperty(document, "hidden", { configurable: true, value: hidden });
      document.dispatchEvent(new Event("visibilitychange"));
    }, hidden);
    await page.getByRole("button", { name: "Поиск", exact: true }).click();
    await page.locator("#global-search").fill("Synthetic");
    const original = await row.elementHandle();
    await visibility(true);
    await row.waitFor({state: "hidden"});
    await page.clock.fastForward(60000);
    await visibility(false);
    await row.waitFor();
    assert.equal(await page.locator("#global-search").inputValue(), "Synthetic");
    assert.ok(await original.evaluate(node => node.isConnected));
    const transition = type => page.evaluate(type => window.dispatchEvent(new PageTransitionEvent(type, { persisted: true })), type);
    await transition("pagehide");
    await row.waitFor({state: "hidden"});
    await transition("pageshow");
    await row.waitFor();
    assert.ok(await original.evaluate(node => node.isConnected));
    await transition("pagehide");
    await page.clock.fastForward(301000);
    await transition("pageshow");
    await page.locator('#vault-status[data-result="entry"]').waitFor({state: "attached"});
    assert.equal(await row.count(), 0);
    assert.equal(logins, 1);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("optional PIN can be set, changed and removed without replacing Telegram keys", async () => {
  const { server, browser, storage, open, screenshot } = await accountFixture();
  async function save(page, next, current) {
    await tab(page, "settings").click();
    await page.locator(next ? "#archive-pin-edit" : "#archive-pin-remove").click();
    if (!current) await screenshot(page, "pin");
    if (current) await page.locator("#archive-pin-current").fill(current);
    if (next) {
      await page.locator("#archive-pin-new").fill(next);
      await page.locator("#archive-pin-repeat").fill(next);
    }
    await page.locator("#archive-pin-save").click();
    await page.locator("#archive-pin-edit").waitFor();
    assert.equal(await page.locator("#archive-pin-remove").isVisible(), Boolean(next));
    for (const id of ["current", "new", "repeat"]) {
      assert.equal(await page.locator("#archive-pin-" + id).inputValue(), "");
    }
  }
  try {
    const first = await open(320);
    await first.locator("#vault-create").click();
    await tab(first, "settings").waitFor();
    const before = [...storage];
    assert.equal(before.length, 1);
    await save(first, "246810");
    await first.locator("#vault-auto_lock").selectOption("900");
    await first.locator("#vault-auto_lock:enabled").waitFor();
    assert.equal(await first.locator("#vault-auto_lock").inputValue(), "900");

    await save(first, "135791", "246810");
    await first.close();
    const second = await open(1080);
    await second.locator("#vault-pin").fill("135791");
    await second.locator("#vault-unlock button").click();
    await tab(second, "settings").click();
    await second.locator("#archive-pin-edit").click();
    await screenshot(second, "pin-desktop");
    await second.locator("#archive-pin-current").fill("135791");
    await second.evaluate(() => window.dispatchEvent(new Event("pagehide")));
    await second.locator("#vault-pin").waitFor();
    assert.equal(await second.locator("#archive-pin-current").inputValue(), "");
    assert.ok(await second.locator(".vault-archive-shell").isHidden());
    assert.equal(await second.locator("#archive-vault-feed .event-row").count(), 0);
    await second.locator("#vault-pin").fill("135791");
    await second.locator("#vault-unlock button").click();
    await save(second, "", "135791");
    await second.close();
    const third = await open(375);
    await tab(third, "settings").click();
    await third.locator("#archive-pin-edit").waitFor();
    assert.ok(await third.locator("#vault-pin").isHidden());
    assert.ok(JSON.stringify([...storage]) === JSON.stringify(before), "PIN changes do not replace the synthetic account key");
  } finally {
    await browser.close();
    await server.close();
  }
});

test("Vault authorization binds Telegram, CSRF, revocation and concurrent PIN attempts to the owner", async () => {
  const { server, browser } = await accountFixture();
  try {
    const page = await browser.newPage();
    page.on("response", r => {if(r.status()>=400) console.log(r.status(),new URL(r.url()).pathname)});
    const post = (path, data, headers = {}) => page.request.post(server.origin + "/api/" + path, { data, headers });
    async function assertion(owner, options = {}) {
      return (await server.send({ op: "launch", owner, ...options })).assertion;
    }
    async function session(init_data) {
      const response = await post("auth", { init_data, include_session: true });
      assert.equal(response.status(), 200);
      const { token, csrf, session } = await response.json();
      assert.equal(session, undefined);
      return { Authorization: "Bearer " + token, "X-CSRF-Token": csrf };
    }
    const a = await assertion(41), b = await assertion(42);
    for (const opt of [{ age: 301 }, { legacy_only: true }]) {
      assert.equal((await post("auth", { init_data: await assertion(41, opt) })).status(), 401);
    }
    const owner = await session(a), stale = await session(a), other = await session(b);
    const activity = "private-vault/v2/activity";
    const ping = { protocol: "threaddock.account.activity.v1", init_data: a };
    assert.equal((await post(activity, ping, owner)).status(), 200);
    assert.equal((await post(activity, {...ping, init_data: b}, owner)).status(), 401);
    assert.equal((await post(activity, ping, other)).status(), 423);
    assert.equal((await post(activity, ping, {...owner, "X-CSRF-Token": ""})).status(), 403);
    const actions = "private-vault/v2/actions";
    const load = {protocol: "threaddock.account.actions.v1", init_data: a, section: "load", values: {}};
    assert.equal((await post(actions, load, {...owner, "X-CSRF-Token": ""})).status(), 403);
    assert.equal((await post(actions, {...load, init_data: b}, owner)).status(), 401);
    assert.equal((await post(actions, {...load, values: {owner_id: 42}}, owner)).status(), 400);
    assert.equal((await post(actions, load, other)).status(), 423);
    const pin = "private-vault/v2/pin";
    const body = { protocol: "threaddock.account.pin.v1", init_data: a, current_pin: "", new_pin: "156924" };
    assert.equal((await post(pin, body, { ...owner, "X-CSRF-Token": stale["X-CSRF-Token"] })).status(), 403);
    assert.equal((await post(pin, { ...body, init_data: b }, owner)).status(), 401);
    assert.equal((await post(pin, body, other)).status(), 423);
    assert.equal((await post(pin, body, owner)).status(), 200);
    assert.equal((await post("unlock", { pin: body.new_pin }, stale)).status(), 401);
    const locked = await session(a);
    const attempts = await Promise.all(Array.from({ length: 10 }, (_, i) =>
      i % 2 ? post(pin, { ...body, current_pin: "111111" }, owner) : post("unlock", { pin: "111111" }, locked)));
    assert.deepEqual(attempts.map((r) => r.status()).sort(), [403,403,403,403,403,429,429,429,429,429]);
    assert.equal((await post("unlock", { pin: body.new_pin }, await session(a))).status(), 429);
    assert.equal((await post("unlock", { pin: "463812" }, other)).status(), 200);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("exclude, include and remove only the authenticated account", async () => {
  const { server, browser, storage, open } = await accountFixture();
  try {
    const page = await open(375);
    await page.locator("#vault-create").click();
    await page.locator("#vault-status[data-result=ready]").waitFor({ state: "attached" });
    await page.close();
    await server.send({ op: "capture", owner: 41 });
    const other = await open(375);
    await other.getByRole("button", { name: /Synthetic candidate visible history/ }).click();
    await other.locator("#privacy-exclude").click();
    await other.locator("[id^=privacy-allow-]").click();
    await other.locator("[id^=privacy-allow-]").waitFor({state:"detached"});
    await other.locator("#privacy-remove").click();
    await other.locator("#privacy-cancel").click();
    assert.equal(storage.size, 1);
    await other.locator("#privacy-remove").click();
    await other.locator("#privacy-approve").click();
    await other.locator("#vault-status[data-result=deleted]").waitFor();
    await other.waitForTimeout(100);
    assert.equal(storage.size, 0);
    assert.equal(await other.locator("#archive-vault-feed .event-row").count(), 0);
    const fresh = await open(375);
    await fresh.locator("#vault-create").waitFor();
    assert.equal(storage.size, 0);
  } finally {
    await browser.close();
    await server.close();
  }
});


test("retention changes immediately without pausing or confirming", async () => {
  const { server, browser, open } = await accountFixture();
  try {
    const page = await open(375);
    await page.locator("#vault-create").click();
    await page.locator("#vault-status[data-result=ready]").waitFor({state:"attached"});
    await tab(page, "settings").click();
    await page.locator("#vault-retention").selectOption("604800");
    await page.locator("#vault-status[data-result=capture-on]").waitFor({state:"attached"});
    const clean = await open(375);
    await clean.locator("#vault-status[data-result=ready]").waitFor({state:"attached"});
    assert.equal(await clean.locator("#vault-retention").inputValue(), "604800");
    assert.equal(await clean.locator("#vault-settings").getAttribute("data-active"), "yes");
  } finally {
    await browser.close();
    await server.close();
  }
});

test("history transfer uses the signed account session and leaves new entries visible", async () => {
  const { server, browser, open } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "capture", owner: 41 });
    const page = await open(375, async (page) => {
      let started = false, checks = 0;
      await page.route("**/api/private-vault/v2/history-transfer/*", async (route) => {
        const request = route.request();
        const body = request.postDataJSON();
        assert.equal(body.protocol, "threaddock.private-vault.history-transfer.v1");
        assert.ok(body.init_data && request.headers().authorization && request.headers()["x-csrf-token"]);
        if (new URL(request.url()).pathname.endsWith("/start")) {
          assert.equal(body.action, "copy-history-with-previous-retention");
          assert.equal(started, false);
          started = true;
          return route.fulfill({ status: 202, json: { status: "queued" } });
        }
        if (!started) return route.fulfill({ json: { status: "pending", can_start: true } });
        return route.fulfill({ json: { status: ++checks === 1 ? "working" : "transferred", can_start: false } });
      });
    });
    const banner = page.locator("#vault-history-transfer");
    const start = banner.getByRole("button", { name: "Перенести старую историю" });
    await start.waitFor();
    await page.getByRole("button", { name: /Synthetic candidate visible history/ }).waitFor();
    await start.click();
    await page.locator('#vault-history-transfer[data-state="queued"]').waitFor();
    await page.locator('#vault-history-transfer[data-state="working"]').waitFor();
    await page.getByRole("button", { name: /Synthetic candidate visible history/ }).waitFor();
    await page.locator('#vault-history-transfer[data-state="transferred"]').waitFor({ state: "attached", timeout: 10000 });
    assert.ok(await banner.isHidden());
    assert.ok(!(await banner.textContent()).includes("перенесена"));
    await page.getByRole("button", { name: /Synthetic candidate visible history/ }).waitFor();
  } finally {
    await browser.close();
    await server.close();
  }
});

async function checkReturningPreview(page) {
  const still = page.locator('.media-preview[aria-label="sample.png"] img');
  await page.locator('.media-preview[aria-label="sample.png"]').scrollIntoViewIfNeeded();
  await still.waitFor();
  await still.evaluate(canvas => { window.originalStill = canvas; canvas.parentElement.style.transform = "translateY(2000px)"; });
  await page.waitForFunction(() => window.originalStill.getBoundingClientRect().top > innerHeight);
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await page.evaluate(() => { window.originalStill.parentElement.style.transform = ""; });
  assert.ok(await still.evaluate(canvas => canvas === window.originalStill && canvas.naturalWidth > 0));
}

test("encrypted photos, videos and voice notes open in the feed detail and release their URLs on close", async () => {
  const { server, browser, open, screenshot } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "inline-media", owner: 41 });
    const page = await open(320);
    const rows = page.locator("#archive-vault-feed .event-row");
    await rows.nth(2).waitFor();
    assert.equal(await rows.count(), 3);
    assert.deepEqual(await rows.locator(".event-attachment-type").allTextContents(),
      ["sample.webm", "sample.png", "sample.ogg"]);
    assert.equal(await rows.locator(".event-attachment-type svg").count(), 3);
    assert.equal(await rows.locator("video, audio, img").count(), 0);
    await page.setViewportSize({width: 390, height: 812});
    await screenshot(page, "attachments");
    await page.setViewportSize({width: 320, height: 812});
    await page.evaluate(() => {
      const revoke = URL.revokeObjectURL.bind(URL);
      window.revoked = new Set();
      URL.revokeObjectURL = (url) => { window.revoked.add(url); revoke(url); };
    });
    for (const [index, tag] of ["video", "img", "audio"].entries()) {
      await rows.nth(index).click();
      const selector = "#archive-vault-details .record-preview " + tag;
      await page.waitForFunction((selector) => {
        const node = document.querySelector(selector);
        if (node instanceof HTMLAudioElement) return node.readyState >= 1;
        return node && (node.naturalWidth || node.videoWidth) === 160;
      }, selector);
      const player = page.locator(selector);
      const url = await player.getAttribute("src");
      assert.ok(url.startsWith("blob:"));
      if (tag !== "img") assert.ok(await player.evaluate((node) => node.controls && node.paused));
      await screenshot(page, "inline-" + tag);
      await page.keyboard.press("Escape");
      await player.waitFor({state:"detached"});
      assert.ok(await page.evaluate((url) => window.revoked.has(url), url));
    }
    await tab(page, "gallery").click();
    await page.locator('.media-preview[aria-label="sample.png"] img').waitFor({timeout:10000});
    await screenshot(page, "previews");
    await checkReturningPreview(page);
    for (const [width, height] of [[390,812], [812,390], [1080,812], [320,812]]) {
      await page.setViewportSize({width,height});
      const tile = page.locator('.media-preview[aria-label="sample.png"]');
      await tile.scrollIntoViewIfNeeded();
      const frame = await tile.boundingBox();
      const preview = await tile.locator("img").boundingBox();
      assert.ok(Math.abs(frame.width - preview.width) <= 1 && Math.abs(frame.height - preview.height) <= 1);
      await screenshot(page, "previews-" + width);
    }
    await page.locator('.media-preview[aria-label="sample.png"]').click();
    await page.locator("#vault-media img").waitFor();
    await screenshot(page, "modal");
    const close = await page.locator("#vault-media button").boundingBox();
    const photo = await page.locator("#vault-media img").boundingBox();
    assert.ok(close.y >= photo.y + photo.height && Math.abs(close.x + close.width - photo.x - photo.width) <= 2);
    await page.locator("#vault-media button").click();
    await tab(page, "feed").click();
    assert.equal(await page.locator(".media-preview img:visible").count(), 0);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("the old feed projects real encrypted legacy events, order, chat filters and favorites", async () => {
  const { server, browser, open, screenshot } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "historical", owner: 41 });
    const page = await open(375);
    const rows = page.locator("#archive-vault-feed .event-row");
    await rows.nth(1).waitFor();
    assert.equal(await rows.count(), 2);
    await rows.first().getByText("Бот не получил содержимое сообщения.", { exact: true }).waitFor();
    assert.equal(await rows.first().locator(".event-text").innerText(), "Бот не получил содержимое сообщения.");
    assert.ok((await rows.first().innerText()).includes("After · @after"));
    await screenshot(page, "history-events");
    await page.setViewportSize({ width: 1080, height: 812 });
    await screenshot(page, "history-events-desktop");
    await rows.first().click();
    assert.equal(await page.locator("#archive-vault-details .record-content").innerText(), "Бот не получил содержимое сообщения.");
    assert.equal(await page.locator("#archive-vault-details .media-attachment").count(), 0);
    await page.locator("#archive-vault-details .record-toolbar button").click();
    await rows.nth(1).click();
    const details = page.locator("#archive-vault-details");
    await details.getByText("Before · @before").waitFor();
    await details.getByRole("heading", {name: "After · @after"}).waitFor();
    await details.locator(".record-toolbar button").click();
    await page.locator('.vault-archive-shell [data-mode="favorites"]').click();
    assert.equal(await rows.count(), 1);
    assert.equal(await rows.first().locator(".event-star").count(), 1);
    await page.locator('.vault-archive-shell [data-mode="profile"]').click();
    assert.equal(await rows.count(), 1);
    await page.getByRole("button", { name: "Фильтры", exact: true }).click();
    await page.locator("#archive-chat").selectOption("9123");
    await page.getByRole("button", { name: "Поиск", exact: true }).click();
    await page.locator("#global-search").fill("before");
    assert.equal(await rows.count(), 1);
    await page.locator("#global-search").fill("not-present");
    assert.equal(await rows.count(), 0);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("the complete signed feed sorts retained rows by event time, not encrypted cursor order", async () => {
  const count = process.env.VAULT_ACCEPTANCE_HISTORY_ROWS === "788" ? 788 : 275;
  const { server, browser, open, screenshot } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "multi-page-history", owner: 41, records: count });
    const dataRequests = [];
    const page = await open(375, async (page) => {
      await page.clock.install();
      page.on("request", (request) => {
        if (new URL(request.url()).pathname === "/api/private-vault/v2/timeline/page") {
          const { protocol, vault_id, key_epoch, cursor, limit, ...rest } = request.postDataJSON();
          assert.equal(typeof rest.init_data, "string");
          assert.deepEqual(Object.keys(rest), ["init_data"]);
          dataRequests.push({ protocol, vault_id, key_epoch, cursor, limit, at: Date.now() });
        }
      });
    });
    await page.getByRole("button", { name: "Поиск", exact: true }).click();
    await page.locator("#global-search").fill("Scoped history");
    const rows = page.locator("#archive-vault-feed .event-text");
    await rows.first().waitFor({timeout:30000});
    assert.ok(await rows.count() <= 64);
    const existing = await rows.first().elementHandle();
    for (let i=64; i<count; i+=64) {
      await page.waitForFunction(i => document.getElementById("vault-feed-extend") ||
        document.querySelectorAll("#archive-vault-feed .event-text").length > i, i);
      if (await rows.count() <= i) await page.evaluate(() => document.getElementById("vault-feed-extend")?.click());
      assert.ok(await existing.evaluate(node => node.isConnected));
    }
    await rows.nth(count - 1).waitFor({ timeout: count === 788 ? 90000 : 30000 });
    assert.equal(await rows.count(), count);
    const expected = Array.from({ length: count }, (_, index) => "Scoped history " + String(count - 1 - index).padStart(3, "0"));
    assert.deepEqual(await rows.allTextContents(), expected);
    assert.equal(dataRequests.length, Math.ceil(count / 192));
    if (count === 788) {
      const elapsed = dataRequests.at(-1).at - dataRequests[0].at;
      assert.ok(elapsed >= (dataRequests.length - 11) * 2600 - 750, "respects the owner read pacing budget");
    }
    await page.setViewportSize({ width: 320, height: 812 });
    await page.getByRole("button", { name: "Фильтры", exact: true }).click();
    await screenshot(page, "history-filters-320");
    await page.getByRole("button", { name: "Фильтры", exact: true }).click();
    await page.setViewportSize({ width: 375, height: 812 });
    await screenshot(page, "history-complete-" + count);
    await page.locator("#archive-vault-feed .event-row").first().click();
    const details = page.locator("#archive-vault-details");
    assert.equal(await details.locator(".version .removed code").innerText(), "Scoped history 000");
    assert.equal(await details.locator(".version").count(), 1);
    await details.locator(".record-toolbar button").click();
    await page.locator("#global-search").fill("Scoped history 000");
    assert.deepEqual(await rows.allTextContents(), ["Scoped history 000"]);
    await tab(page, "stats").click();
    // Provisional totals derived from the open feed may already match the
    // final values. Require the authoritative scan's completion first.
    await page.waitForFunction(() => {
      const note = document.querySelector(".vault-stats .insight-note");
      const scan = document.querySelector("#archive-vault-stats-all");
      return note?.textContent.includes("по всем доступным") && scan?.hidden;
    }, undefined, {timeout:60000});
    // The first and last records are two versions of one message.
    assert.equal(await page.locator('[data-statistics="messages"] .dashboard-metric strong').first().innerText(), String(count - 1));
    assert.equal(await page.locator('[data-statistics="archive"] .dashboard-metric strong').first().innerText(), "1");
    await page.clock.fastForward(301000);
    assert.ok(await page.locator(".vault-archive-shell").isHidden());
    assert.equal(await rows.count(), 0);
    assert.equal(await page.locator(".vault-stats .dashboard-metric").count(), 0);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("mixed feed uses yellow edit marks and saves Telegram notification preferences", async () => {
  const { server, browser, open, screenshot } = await accountFixture();
  try {
    const first = await open(390);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "feed-style", owner: 41 });
    const page = await open(390);
    const feed = page.locator("#archive-vault-feed");
    await feed.locator(".event-mark.edited").first().waitFor({ timeout: 5000 });
    assert.equal(await feed.locator(".event-row").count(), 5);
    assert.equal(await feed.locator(".event-mark.new").count(), 0);
    await screenshot(page, "mixed");
    assert.equal(await feed.locator(".event-mark.edited").first().evaluate(n => getComputedStyle(n).backgroundColor), "rgb(217, 154, 21)");
    assert.equal(await feed.locator(".event-mark.deleted").count(), 2);
    await feed.locator(".event-mark.edited").first().click();
    await page.locator("#archive-vault-details .version").first().waitFor();
    assert.equal(await page.locator(".version del").innerText(), "пятницу");
    assert.equal(await page.locator(".version ins").last().innerText(), "субботу");
    await screenshot(page, "edited");
    await page.locator("#archive-vault-details .record-toolbar button").click();
    await tab(page, "stats").click();
    assert.equal(await page.locator('[data-statistics="messages"] .dashboard-metric strong').first().innerText(), "5");
    assert.equal(await page.locator('[data-statistics="archive"] .dashboard-metric strong').innerText(), "5");
    assert.equal(await page.locator(".vault-stats input[type=range]").count(), 0);
    for (const width of [320,375,430,768,1080]) {
      await page.setViewportSize({width,height:812});
      const boxes = await page.locator(".stats-controls select").evaluateAll(nodes =>
        nodes.map(n => n.getBoundingClientRect().toJSON()));
      assert.equal(boxes.length,3);
      assert.ok(boxes.every(box => box.height === 44 && box.x >= 0 && box.right <= width));
      assert.ok(Math.abs(boxes[1].y-boxes[2].y)<1);
    }
    await page.setViewportSize({width:390,height:812});
    await page.locator("#stats-days").selectOption("7");
    assert.equal(await page.locator(".calendar-cell").count(), 7);
    await page.locator(".vault-columns").first().press("Home");
    assert.equal(await page.locator(".vault-plot-value strong").first().innerText(), "0");
    await page.locator(".vault-columns").first().press("End");
    assert.equal(await page.locator(".vault-plot-value strong").first().innerText(), "5");
    await page.locator(".dashboard-chats button").first().click();
    assert.equal(await page.locator('[data-statistics="messages"] .dashboard-metric strong').first().innerText(), "1");
    await page.locator(".stats-details summary").first().click();
    await page.locator(".insight-metric").first().waitFor();
    await tab(page, "settings").click();
    const card = page.locator("#vault-notices");
    const enabled = card.locator("input").first();
    assert.ok(await enabled.isChecked());
    await card.evaluate(n => n.scrollIntoView({block: "center"}));
    await screenshot(page, "notices");
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    await screenshot(page, "security");
    const pinButton = await page.locator("#archive-pin-edit").boundingBox();
    const pinLabel = await page.locator(".setting-card:has(#archive-pin-edit) h2").boundingBox();
    assert.ok(Math.abs(pinButton.x - pinLabel.x) < 2);
    assert.ok(await page.locator("#vault-auto_lock").isHidden());
    await enabled.uncheck();
    await card.locator("button").click();
    await card.locator(".setting-result:not(:empty)").waitFor();
    await page.close();
    const next = await open(390);
    await tab(next, "settings").click();
    assert.equal(await next.locator("#vault-notices input").first().isChecked(), false);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("standard mode requires confirmation, warms only ordinary rows and clears on return to Vault", async () => {
  const { server, browser, sent, open, screenshot } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-initial-mode").selectOption("vault");
    assert.match(await first.locator("#vault-mode-note").innerText(), /на устройстве/);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "capture", owner: 41 });
    const page = await open(390);
    await page.getByRole("button", { name: /Synthetic candidate visible history/ }).waitFor();
    await tab(page, "settings").click();
    const change = page.locator("#history-mode .setting-footer button");
    await change.click();
    await screenshot(page, "confirm");
    await page.locator(".history-confirm .subtle").click();
    assert.ok(!sent.some(body => body.includes("Synthetic candidate visible history")));
    await change.click();
    const cached = page.waitForResponse(r => r.url().endsWith("/timeline/cache"), {timeout:8000});
    await page.locator(".history-confirm .primary").click();
    assert.equal((await cached).status(), 200);
    assert.ok(!sent.some(body => body.includes("Synthetic candidate visible history")));
    await page.getByText("Вернуться в Vault", {exact:true}).waitFor();
    // The following visits are distinct WebView sessions. Do not retain a
    // previous page's polling/refresh jobs after its assertions are complete.
    await page.close();
    const responses = [];
    async function reopen(denyStartup = false) {
      const paths = ["/api/auth", "/api/private-vault/v2/status", "/api/private-vault/v2/account", "/api/private-vault/v2/timeline/page"];
      const denied = new Set(), accepted = new Set();
      function denyFirst(route, path) {
        if (!denyStartup || denied.has(path)) return false;
        denied.add(path);
        return route.fulfill({ status: 429, headers: { "Retry-After": "1" }, body: "" });
      }
      const view = await open(390, async p => {
        p.on("response", response => {
          const path = new URL(response.url()).pathname;
          if (paths.includes(path) && response.status() === 200) accepted.add(path);
        });
        if (denyStartup) for (const path of paths.slice(0, -1)) {
          await p.route("**" + path, route => denyFirst(route, path) || route.continue());
        }
        await p.route("**/timeline/page", async route => {
          const rejection = denyFirst(route, paths.at(-1));
          if (rejection) return rejection;
          const response = await route.fetch();
          if (response.status() === 200) responses.push(await response.json());
          await route.fulfill({response});
        });
      });
      await view.getByRole("button", {name:/Synthetic candidate visible history/}).waitFor({timeout:30000});
      if (denyStartup) {
        assert.deepEqual(denied, new Set(paths));
        assert.deepEqual(accepted, new Set(paths));
      }
      return view;
    }
    const warm = await reopen();
    assert.ok(Object.keys((await responses.at(-1)).ordinary.hits).length > 0);
    let attempts = 0;
    const damaged = await open(390, async p => p.route("**/timeline/page", async route => {
      attempts++;
      if (attempts > 1) return route.continue();
      const response = await route.fetch();
      const body = await response.json();
      for (const key of Object.keys(body.ordinary.hits)) body.ordinary.hits[key] = "damaged";
      return route.fulfill({response, json:body});
    }));
    await damaged.getByRole("button", {name:/Synthetic candidate visible history/}).waitFor();
    assert.equal(attempts,2);
    await damaged.unrouteAll({ behavior: "wait" });
    await damaged.close();
    await warm.bringToFront();
    await tab(warm, "settings").click();
    const returnToVault = warm.getByRole("button", {name:"Вернуться в Vault", exact:true});
    const isReturn = request => {
      if (new URL(request.url()).pathname !== "/api/private-vault/v2/actions") return false;
      const data = request.postDataJSON();
      return data.section === "history-mode" && data.values.mode === "vault";
    };
    let modeAttempts = 0, releaseRetry;
    const retryReady = new Promise(resolve => { releaseRetry = resolve; });
    await warm.route("**/api/private-vault/v2/actions", async route => {
      if (isReturn(route.request())) {
        if (++modeAttempts === 1) {
          return route.fulfill({ status: 429, headers: { "Retry-After": "1" }, body: "" });
        }
        await retryReady;
      }
      return route.continue();
    });
    const denied = warm.waitForResponse(response => isReturn(response.request()) && response.status() === 429);
    const changed = warm.waitForResponse(response => isReturn(response.request()) && response.status() !== 429, { timeout: 20000 });
    await returnToVault.click();
    await denied;
    try {
      assert.equal(await returnToVault.isDisabled(), true);
    } finally { releaseRetry(); }
    const result = await changed;
    assert.ok(modeAttempts >= 2);
    assert.equal(result.status(), 200, "the server must accept returning to Vault");
    assert.equal((await result.json()).ordinary, false);
    await warm.getByRole("button", {name:"Перейти в обычный режим", exact:true}).waitFor();
    // Let intercepted requests finish before disposing their APIResponse with
    // the WebView; background refreshes may already be fetching another page.
    await warm.unrouteAll({ behavior: "wait" });
    await warm.close();
    const reopened = await reopen(true);
    await reopened.unrouteAll({ behavior: "wait" });
    assert.equal((await responses.at(-1)).ordinary, undefined);
    await reopened.close();
  } finally {
    await browser.close();
    await server.close();
  }
});

test("historical photo preview is prepared once and reused by a new WebView", async () => {
  const { server, browser, open } = await accountFixture();
  try {
    const first = await open(375);
    assert.equal(await first.locator("#vault-initial-mode").inputValue(), "ordinary");
    assert.match(await first.locator("#vault-mode-note").innerText(), /15 минут/);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "inline-media", owner: 41 });
    const page = await open(390);
    await page.locator("#archive-vault-feed .event-row").nth(2).waitFor();
    await tab(page, "settings").click();
    await page.getByText("Вернуться в Vault", {exact:true}).waitFor();
    const warm = await open(390);
    await warm.locator("#archive-vault-feed .event-row").nth(2).waitFor();
    // The existing photo has no thumbnail. A denied read is not that
    // absence, and a denied prepare has not persisted a thumbnail yet.
    const photoId = "00000000007940008000000000000079";
    const previewPath = "/api/private-vault/v2/attachments/thumbnail";
    const denied = new Set(), previewStatuses = new Map();
    const photoPreview = request => request.postDataJSON()?.attachment_ref?.record_id === photoId;
    await warm.route(new RegExp(previewPath + "(?:/prepare)?$"), async route => {
      const request = route.request(), path = new URL(request.url()).pathname;
      if (photoPreview(request) && !denied.has(path)) {
        denied.add(path);
        await route.fulfill({ status: 429, headers: { "Retry-After": "1" } });
      } else await route.continue();
    });
    warm.on("response", response => {
      const path = new URL(response.url()).pathname;
      if (!path.startsWith(previewPath) || !photoPreview(response.request())) return;
      if (!previewStatuses.has(path)) previewStatuses.set(path, []);
      previewStatuses.get(path).push(response.status());
    });
    let transfers = 0, originalsAtFirstThumbnail;
    warm.on("request", r => {
      const path = new URL(r.url()).pathname;
      if (path === "/api/private-vault/v2/attachment") transfers++;
      if (path === "/api/private-vault/v2/attachments/thumbnail" && originalsAtFirstThumbnail === undefined) originalsAtFirstThumbnail = transfers;
    });
    const thumbnail = warm.waitForRequest(r => new URL(r.url()).pathname === "/api/private-vault/v2/attachments/thumbnail");
    const prepared = warm.waitForResponse(r => new URL(r.url()).pathname === previewPath + "/prepare" && r.status() === 204,
      { timeout: 15000 });
    await tab(warm, "gallery").click();
    await thumbnail;
    assert.equal(originalsAtFirstThumbnail, 0);
    await prepared;
    assert.deepEqual(previewStatuses.get(previewPath), [429, 204]);
    assert.deepEqual(previewStatuses.get(previewPath + "/prepare"), [429, 204]);
    await checkReturningPreview(warm);
    assert.equal(transfers, 1, "only the confirmed-missing small photo is fetched in background");
    assert.equal(await warm.locator('.media-preview[aria-label="sample.webm"] img').count(), 0);
    const reopened = await open(390);
    await reopened.locator("#archive-vault-feed .event-row").nth(2).waitFor();
    let coldOriginals = 0;
    reopened.on("request", r => { if (new URL(r.url()).pathname === "/api/private-vault/v2/attachment") coldOriginals++; });
    await tab(reopened, "gallery").click();
    await checkReturningPreview(reopened);
    assert.equal(coldOriginals, 0, "stored client-sealed preview works in a clean WebView");
  } finally {
    await browser.close();
    await server.close();
  }
});


test("prepared thumbnail does not fetch the original until opened", async () => {
  const { server, browser, open } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    const fixture = await server.send({ op: "prepared-thumbnail", owner: 41 });
    const page = await open(375);
    await tab(page, "feed").waitFor();
    await page.locator("#archive-vault-feed .event-row").first().waitFor();
    let originals = 0;
    page.on("request", r => { if (new URL(r.url()).pathname === "/api/private-vault/v2/attachment") originals++; });
    const responsePromise = page.waitForResponse(r => new URL(r.url()).pathname === "/api/private-vault/v2/attachments/thumbnail" && r.status() === 200);
    await tab(page, "gallery").click();
    const taken = await responsePromise;
    const ciphertext = await taken.body();
    assert.equal(ciphertext.length, fixture.sealed_bytes);
    assert.ok(ciphertext.length <= 16 * 1024);
    assert.equal(taken.headers()["content-type"], "application/octet-stream");
    assert.ok(ciphertext.subarray(0, 7).equals(Buffer.from("TDHPKE\x01")));
    await page.waitForFunction(() => document.querySelector('.media-preview[aria-label="prepared.png"] img')?.naturalWidth === 16);
    assert.equal(originals, 0);
    let attempts = 0;
    await page.route("**/api/private-vault/v2/attachment", async route => {
      if (++attempts === 1) await route.fulfill({ status: 429, headers: { "Retry-After": "1" } });
      else await route.continue();
    });
    const admitted = page.waitForResponse(r => new URL(r.url()).pathname === "/api/private-vault/v2/attachment" && r.status() === 200,
      { timeout: 15000 });
    await page.locator('.media-preview[aria-label="prepared.png"]').click();
    await admitted;
    await page.waitForFunction(() => document.querySelector("#vault-media img")?.naturalWidth === 320);
    assert.equal(originals, 2, "one denied request and one successful original transfer");
    await page.locator("#vault-media button").click();
    assert.equal(await page.locator('.media-preview[aria-label="prepared.png"] img').evaluate(img=>img.naturalWidth), 16);
    console.info(JSON.stringify({ sealedThumbnailBytes: fixture.sealed_bytes, originalBytes: fixture.original_bytes,
      thumbnailWidth:16, originalWidth:320, originalRequests:originals }));
  } finally { await browser.close(); await server.close(); }
});


test("statistics merge a late addition via delta and rescan after erasure", async () => {
  const { server, browser, open } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "multi-page-history", owner: 41, records: 275 });
    const page = await open(375);
    let pages = 0, deltas = 0;
    page.on("request", request => {
      const path = new URL(request.url()).pathname;
      if (path === "/api/private-vault/v2/timeline/page") pages++;
      if (path === "/api/private-vault/v2/timeline/delta") deltas++;
    });
    await page.locator("#archive-vault-feed .event-row").first().waitFor();
    const total = '[data-statistics="messages"] .dashboard-metric strong';
    async function count(expected) {
      await page.waitForFunction(({ selector, value }) => document.querySelector(selector)?.textContent === value &&
        document.querySelector(".vault-stats .insight-note")?.textContent.includes("по всем доступным"),
      { selector: total, value: String(expected) }, { timeout: 60000 });
    }
    await tab(page, "stats").click();
    await count(274);
    const initialPages = pages;
    await server.send({ op: "incremental-history", owner: 41 });
    await tab(page, "feed").click();
    await tab(page, "stats").click();
    await count(275);
    assert.ok(deltas > 0);
    assert.equal(pages, initialPages, "additions must not rescan the history");
    await server.send({ op: "erase-author", owner: 41 });
    await tab(page, "feed").click();
    await tab(page, "stats").click();
    await count(274);
    assert.ok(pages > initialPages, "erasure requires a fresh authoritative scan");
  } finally { await browser.close(); await server.close(); }
});

test("gallery offers labeled attachment deletion and keeps the remaining archive intact", async () => {
  const { server, browser, open, screenshot } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({ op: "prepared-thumbnail", owner: 41 });
    await server.send({ op: "inline-media", owner: 41 });
    const page = await open(320);
    const feed = page.locator("#archive-vault-feed");
    await feed.locator(".event-row").nth(3).waitFor();
    await feed.locator(".event-mark.edited").click();
    const details = page.locator("#archive-vault-details");
    assert.equal(await details.locator(".record-content .muted").innerText(), "Исходная версия не сохранена");
    assert.equal(await details.locator(".version").count(), 0);
    await details.locator(".record-toolbar button").click();
    await feed.locator(".event-mark.deleted").first().click();
    assert.equal(await details.locator(".version .muted").count(), 0);
    await details.locator(".record-toolbar button").click();
    await tab(page, "gallery").click();
    const photo = page.locator(".media-card").filter({ has: page.locator('.media-preview[aria-label="prepared.png"]') });
    const voice = page.locator(".media-card").filter({ has: page.locator('.media-preview[aria-label="sample.ogg"]') });
    const other = page.locator('.media-preview[aria-label="sample.webm"]');
    const erase = card => card.getByRole("button", { name: "Удалить вложение" });
    const dialog = page.locator("#vault-media-erase");
    const countRequests = [];
    page.on("request", request => {
      if (new URL(request.url()).pathname.includes("/erase-attachment/")) countRequests.push(request.url());
    });
    await erase(photo).waitFor();
    assert.equal(await erase(photo).getAttribute("aria-label"), "Удалить вложение");
    assert.ok(await erase(photo).isEnabled());
    assert.equal(await erase(photo).locator('svg[aria-hidden="true"]').count(), 1);
    const removal = await erase(photo).boundingBox();
    const cardBox = await photo.boundingBox();
    assert.ok(removal.height >= 44 && cardBox.x + cardBox.width - removal.x - removal.width <= 16);
    assert.ok(cardBox.y + cardBox.height - removal.y - removal.height <= 16);
    assert.equal(await photo.getByText("Сохранено", {exact:true}).count(), 0);
    await screenshot(page, "gallery-delete-320");
    await erase(photo).click();
    assert.match(await dialog.innerText(), /Текст и остальные записи сохранятся/);
    await dialog.getByRole("button", { name: "Отмена", exact: true }).click();
    assert.equal(countRequests.length, 0);
    await erase(photo).waitFor();
    async function remove(card, records) {
      const prepare = page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/erase-attachment/prepare"));
      const confirm = page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/erase-attachment/confirm"));
      await erase(card).click();
      await dialog.getByRole("button", { name: "Удалить", exact: true }).click();
      const plan = await prepare;
      assert.equal(plan.status(), 200);
      assert.equal((await plan.json()).records, records);
      assert.equal((await confirm).status(), 202);
      await card.waitFor({state:"detached"});
      await other.waitFor();
      assert.ok(await dialog.isHidden());
    }
    await remove(photo, 0);
    await remove(voice, 1);
    await tab(page, "feed").click();
    await feed.locator(".event-mark.edited").click();
    assert.match(await details.locator(".record-content").innerText(), /Вид с набережной/);
    await details.locator(".record-toolbar button").click();
    const reopened = await open(320);
    await reopened.locator("#archive-vault-feed .event-row").first().waitFor();
    await tab(reopened, "gallery").click();
    await reopened.locator('.media-preview[aria-label="sample.webm"]').waitFor();
    assert.equal(await reopened.locator('.media-preview[aria-label="prepared.png"], .media-preview[aria-label="sample.ogg"]').count(), 0);
    await screenshot(reopened, "gallery-after-deletion-320");
  } finally { await browser.close(); await server.close(); }
});

test("gallery previews cover their tiles, sensitive media share a label and identical edits omit history", async () => {
  const { server, browser, open, screenshot } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").click();
    await tab(first, "feed").waitFor();
    await first.close();
    await server.send({op:"visual-media",owner:41});
    await server.send({op:"prepared-thumbnail",owner:41});
    const page = await open(320, undefined, { isMobile: true, hasTouch: true, deviceScaleFactor: 2 });
    const touch = await page.context().newCDPSession(page);
    async function pinch(directions) {
      for (const distances of directions) {
        const points = distance => [{ x: 160 - distance, y: 260, id: 1 }, { x: 160 + distance, y: 260, id: 2 }];
        await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: points(distances[0]) });
        for (const distance of distances.slice(1)) {
          await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: points(distance) });
          await new Promise(resolve => setTimeout(resolve, 50));
        }
        await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
        await new Promise(resolve => setTimeout(resolve, 150));
        assert.equal(await page.evaluate(() => visualViewport.scale), 1);
      }
    }
    const meta = await page.locator('meta[name=viewport]').getAttribute("content");
    assert.match(meta, /minimum-scale=1, maximum-scale=1, user-scalable=no/);
    const feed = page.locator("#archive-vault-feed");
    await page.getByRole("button", {name:/Identical visible edit/}).click();
    const details = page.locator("#archive-vault-details");
    assert.equal(await details.locator(".version").count(), 0);
    await details.locator(".record-toolbar button").click();
    await page.locator('[data-mode="view_once"]').click();
    assert.match(await page.locator('[data-mode="view_once"]').innerText(), /View-once/);
    assert.equal(await feed.locator(".event-row").count(), 2);
    await tab(page,"gallery").click();
    const live = page.locator('.media-preview[aria-label="Live Photo"]');
    const still = page.locator('.media-preview[aria-label="prepared.png"]');
    await still.locator("img").waitFor();
    await page.waitForFunction(()=>document.querySelector('.media-preview[aria-label="prepared.png"]').classList.contains("has-preview"));
    for (const width of [320,375,430,1080]) {
      await page.setViewportSize({width,height:812});
      await still.scrollIntoViewIfNeeded();
      const image = await still.locator("img").boundingBox(), tile = await still.boundingBox();
      assert.ok(Math.abs(image.width-tile.width)<=1 && Math.abs(image.height-tile.height)<=1);
      assert.equal(await still.locator(":scope > svg").isVisible(), false);
      assert.equal(await still.locator("img").evaluate(el=>getComputedStyle(el).objectFit),"cover");
      await screenshot(page,"preview-fit-"+width);
    }
    for (const filename of ["protected.jpg","once.jpg"]) {
      const card = page.locator(".media-card").filter({has:page.locator(`.media-preview[aria-label="${filename}"]`)});
      assert.deepEqual(await card.locator(".media-tag").allTextContents(),["View-once"]);
      assert.equal(await card.locator(".media-preview img").count(),0);
    }
    await page.setViewportSize({width:320,height:450});
    await page.evaluate(() => window.scrollTo(0, 0));
    // A real one-finger scroll must remain available, unlike pinch zoom.
    await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{x:160,y:300,id:1}] });
    for (const y of [265, 225, 185, 140, 100]) {
      await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{x:160,y,id:1}] });
    }
    await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    await page.waitForFunction(() => window.scrollY > 0);
    await page.setViewportSize({width:320,height:812});
    await pinch([[30,40,50,60,70,80,90,100], [100,90,80,70,60,50,40,30]]);
    await live.click();
    const video = page.locator("#vault-media video");
    await video.waitFor({state:"attached"});
    assert.match(await video.getAttribute("poster"), /^blob:/);
    assert.ok(await video.evaluate(element => element.controls));
    await pinch([[30,40,50,60,70,80,90,100], [100,90,80,70,60,50,40,30]]);
    await page.waitForFunction(()=>{
      const v=document.querySelector("#vault-media video");
      return v?.readyState>=2 && v.videoWidth===160 && getComputedStyle(v).visibility==="visible";
    });
    assert.equal(await page.locator("#vault-media .archive-media-waiting").count(),0);
    assert.equal(await page.locator("#vault-media .archive-media-loading-still").count(),0);
    await screenshot(page,"live-photo-ready-320");
    await page.locator("#vault-media button").click();
    await live.locator("img").waitFor();
    assert.equal(await live.locator(":scope > svg").isVisible(),false);
    assert.ok(await live.locator(".media-preview-play").isVisible());
  } finally { await browser.close(); await server.close(); }
});
