const { test } = require("node:test");
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const { startVaultHttpFixture } = require("./support_private_vault_http.cjs");

async function accountFixture() {
  const server = await startVaultHttpFixture({
    compiled: process.env.VAULT_CANDIDATE_DIR, manifest: process.env.VAULT_CANDIDATE_SHA256,
    age: process.env.VAULT_AGE, account: true,
  }, { module: "tests.private_vault_candidate_fixture" });
  const browser = await chromium.launch({ channel: "chromium" });
  const storage = new Map(), sent = [];
  async function open(width) {
    const page = await browser.newPage({ viewport: { width, height: 812 }, locale: "ru" });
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

test("Telegram account restores on a clean WebView with no file, prompt or shared browser storage", async () => {
  const { server, browser, storage, sent, open, screenshot } = await accountFixture();
  try {
    const first = await open(375);
    await first.locator("#vault-create").waitFor();
    await screenshot(first, "create");
    await first.locator("#vault-create").click();
    await first.locator("#vault-status[data-result=ready]").waitFor({state:"attached"});
    assert.equal(storage.size, 1);
    assert.ok(await first.locator("#vault-copy").isHidden());
    assert.equal((await first.request.get(server.origin + "/api/messages")).status(), 404);
    await first.close();
    await server.send({ op: "capture", owner: 41 });
    const other = await open(1080);
    await other.getByRole("button", { name: "Synthetic candidate visible history" }).waitFor();
    await screenshot(other, "desktop");
    await other.setViewportSize({width: 375, height: 812});
    await screenshot(other, "mobile");
    assert.ok(await other.locator("#vault-restore").isHidden());
    assert.ok(await other.locator("#vault-create").isHidden());
    assert.ok(!sent.join("").includes([...storage.values()][0]));
    assert.ok(!sent.join("").includes("AGE-SECRET"));
    await other.getByRole("button", { name: "Synthetic private attachment" }).click();
    await other.locator("#timeline-details button").first().click();
    await other.waitForFunction(() => document.querySelector("#vault-media-body audio")?.readyState >= 1);
    await other.locator("#vault-media button").click();
    await other.locator("#vault-erase").click();
    await other.locator("#vault-cancel").click();
    await other.getByRole("button", { name: "Synthetic candidate visible history" }).waitFor();
    await other.locator("#vault-erase").click();
    await other.locator("#vault-approve").click();
    await other.locator("#vault-status[data-result=erased]").waitFor();
    assert.equal(await other.locator("#timeline-list button").count(), 0);
    assert.equal(await other.locator("#vault-settings").getAttribute("data-active"), "no");
    await other.close();
    storage.clear();
    const missing = await open(375);
    await missing.locator("#vault-status[data-result=failed]").waitFor();
    assert.ok(await missing.locator("#vault-create").isHidden());
    assert.ok(await missing.locator("#privacy-remove").isVisible());
    assert.equal(storage.size, 0);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("optional PIN can be set, changed and removed without replacing Telegram keys", async () => {
  const { server, browser, storage, open, screenshot } = await accountFixture();
  async function save(page, next, current) {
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
    await first.locator("#archive-pin-edit").waitFor();
    const before = [...storage];
    await save(first, "246810");
    await save(first, "135791", "246810");
    await first.close();
    const second = await open(1080);
    await second.locator("#vault-pin").fill("135791");
    await second.locator("#vault-unlock button").click();
    await second.locator("#archive-pin-edit").click();
    await screenshot(second, "pin-desktop");
    await second.locator("#archive-pin-current").fill("135791");
    await second.evaluate(() => window.dispatchEvent(new Event("pagehide")));
    await second.locator("#vault-pin").waitFor();
    assert.equal(await second.locator("#archive-pin-current").inputValue(), "");
    assert.ok(await second.locator("#timeline").isHidden());
    await second.locator("#vault-pin").fill("135791");
    await second.locator("#vault-unlock button").click();
    await save(second, "", "135791");
    await second.close();
    const third = await open(375);
    await third.locator("#archive-pin-edit").waitFor();
    assert.ok(await third.locator("#vault-pin").isHidden());
    assert.deepEqual([...storage], before);
  } finally {
    await browser.close();
    await server.close();
  }
});

test("Vault authorization binds Telegram, CSRF, revocation and concurrent PIN attempts to the owner", async () => {
  const { server, browser } = await accountFixture();
  try {
    const page = await browser.newPage();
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
    await other.getByRole("button", { name: "Synthetic candidate visible history" }).click();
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
    assert.equal(await other.locator("#timeline-list button").count(), 0);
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
