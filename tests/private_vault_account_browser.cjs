const { test } = require("node:test");
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const { startVaultHttpFixture } = require("./support_private_vault_http.cjs");

test("Telegram account restores on a clean WebView with no file, prompt or shared browser storage", async () => {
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
    assert.equal(storage.size, 0);
  } finally {
    await browser.close();
    await server.close();
  }
});
