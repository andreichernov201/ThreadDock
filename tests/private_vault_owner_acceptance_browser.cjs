const assert = require("node:assert/strict");
const { test } = require("node:test");
const { chromium } = require("playwright");

const EDIT = "Acceptance retained private edit";
const AUDIO = "Acceptance audio: client decrypts this caption";
const KEPT = "Acceptance retained after backup";
const DENIED = "Acceptance refused before consent";
const INITIAL = "Acceptance unedited private version";

function launchURL(fixture, initData) {
  return fixture.origin + "/private-vault#" + new URLSearchParams({ tgWebAppData: initData });
}

async function visible(page, selector) {
  await page.locator(selector).waitFor({ state: "visible", timeout: 30_000 });
}

async function contents(page, selector, text) {
  await page.waitForFunction(
    ({ selector, text }) => document.querySelector(selector)?.textContent.includes(text),
    { selector, text },
    { timeout: 30_000 },
  );
}
async function loadTimeline(page, expected, absent = []) {
  const next = page.locator("#timeline-next");
  if (!(await next.isEnabled())) await page.locator("#timeline-clear").click();
  await next.click();
  await page.locator("#timeline-status[data-result='loaded']").waitFor({ state: "attached", timeout: 30_000 });
  for (const text of expected) await contents(page, "#timeline-list", text);
  const items = await page.locator("#timeline-list").textContent();
  for (const text of absent) assert(!items.includes(text), text);
  assert.equal((await page.locator("#timeline-status").textContent()).trim(), "");
}

test("actual candidate page to Dispatcher, scoped browser audio, erasure and paused restore", async () => {
  const directory = process.env.VAULT_CANDIDATE_DIR;
  const manifest_sha256 = process.env.VAULT_CANDIDATE_SHA256;
  assert(directory && manifest_sha256, "Build and pin the candidate asset before running acceptance");
  const { startAcceptedApp } = await import("./support_private_vault_owner.mjs");
  const pilot = Boolean(process.env.VAULT_PILOT_PEER);
  const scoped = process.env.VAULT_ACCEPTANCE_DEFAULT_PRIVATE === "1";
  const fixture = await startAcceptedApp({
    attachments: true,
    audio_seconds: Number(process.env.VAULT_ACCEPTANCE_AUDIO_SECONDS ?? 2),
    candidate: { directory, manifest_sha256 },
    pilot,
    scoped,
  });
  let browser;
  try {
    browser = await chromium.launch({ executablePath: process.env.VAULT_CHROMIUM });
    const context = await browser.newContext({
      acceptDownloads: true,
      locale: "ru-RU",
      viewport: { width: 390, height: 844 },
    });
    const unexpected = [];
    context.on("request", (request) => {
      if (new URL(request.url()).origin !== fixture.origin) unexpected.push(request.url());
    });
    await context.route("**/*", (route) =>
      new URL(route.request().url()).origin === fixture.origin ? route.continue() : route.abort()
    );
    const owner = await context.newPage();
    const response = await owner.goto(launchURL(fixture, fixture.owner));
    assert.equal(response.status(), 200);
    assert.match(response.headers()["content-security-policy"], /script-src 'sha256-/);
    await visible(owner, "#vault-create");
    if (scoped) {
      assert.deepEqual(await owner.locator("#vault-scope-chats li").allTextContents(), ["120", "121", "122"]);
      assert.equal(await owner.locator("#vault-create").isEnabled(), false);
      await owner.locator("#vault-scope-confirm").check();
    }
    await owner.locator("#vault-create").click();
    await visible(owner, "#vault-status[data-result='ready'], #vault-copy-saved:not([hidden])");
    const save = owner.waitForEvent("download");
    await owner.locator("#vault-save").click();
    const downloaded = await save;
    assert.match(downloaded.suggestedFilename(), /recovery\.age$/);
    const recoveryCode = scoped ? await owner.locator("#vault-recovery-code").textContent() : undefined;
    if (await owner.locator("#vault-copy-saved").isVisible()) {
      await owner.locator("#vault-copy-saved").click();
    }
    await visible(owner, "#vault-status[data-result='ready']");
    await owner.locator("#vault-copy-hide").click();
    if (scoped) {
      const secondContext = await browser.newContext({ locale: "ru-RU" });
      try {
        await secondContext.route("**/*", (route) => new URL(route.request().url()).origin === fixture.origin ? route.continue() : route.abort());
        const second = await secondContext.newPage();
        await second.goto(launchURL(fixture, fixture.owner));
        await visible(second, "#vault-restore");
        await second.locator("#vault-backup").setInputFiles(await downloaded.path());
        await second.locator("#vault-code").fill(recoveryCode);
        await second.locator("#vault-restore button[type='submit']").click();
        await visible(second, "#vault-status[data-result='ready']");
        assert.equal(await second.locator("#vault-capture").isEnabled(), false);
        assert.deepEqual(await second.locator("#vault-scope-chats li").allTextContents(), ["120", "121", "122"]);
      } finally {
        await secondContext.close();
      }
      // Preserve the production account budget; independent client requests share it.
      await new Promise((resolve) => setTimeout(resolve, 12000));
      assert.equal(await owner.locator("#vault-capture").isEnabled(), false);
      await owner.locator("#vault-scope-confirm").check();
    }
    assert.deepEqual(await fixture.send({ step: "before-consent" }), { paused: true, legacy_rows: 1 });
    await owner.locator("#vault-retention").selectOption(String(fixture.retention));
    await owner.locator("#vault-capture").click();
    await visible(owner, "#vault-status[data-result='capture-on']");
    if (scoped) await new Promise((resolve) => setTimeout(resolve, 6000));

    const initial = await fixture.send({ step: "initial-context" });
    assert.equal(initial.retained_policy, true, "Browser acceptance needs the retained-history adapter");
    await loadTimeline(owner, [], [INITIAL]);
    const capture = await fixture.send({ step: "capture" });
    assert(capture.attachment);
    await loadTimeline(owner, [EDIT, KEPT], [DENIED]);
    await owner.locator("#timeline-search").fill(AUDIO);
    assert.equal(await owner.locator("#timeline-list button").count(), 1);
    await owner.locator("#timeline-list button").click();
    await contents(owner, "#timeline-details", "Удалено в Telegram");
    await owner.locator("#timeline-details").getByRole("button", { name: "Открыть fixture-vault-only.wav" }).click();
    const audible = owner.locator("#vault-media-body audio");
    await audible.waitFor({ state: "visible" });
    await owner.waitForFunction(() => {
      const player = document.querySelector("#vault-media-body audio");
      return player?.readyState >= 2 && player.duration > 1;
    }, null, { timeout: 30_000 });
    assert.match(await audible.getAttribute("src"), /^blob:/);
    assert.match(await audible.getAttribute("controlsList"), /nodownload/);
    await audible.evaluate((audio) => audio.play());
    await owner.waitForFunction(() => document.querySelector("#vault-media-body audio")?.currentTime > 0);
    await owner.locator("#vault-media button[type='submit']").click();
    await audible.waitFor({ state: "detached", timeout: 5000 });
    assert.equal(await audible.count(), 0);

    await fixture.send({ step: "erase-author" });
    if (scoped) await new Promise((resolve) => setTimeout(resolve, 6000));
    await loadTimeline(owner, [KEPT], [EDIT]);
    await fixture.send({ step: "expire" });
    await loadTimeline(owner, [KEPT], [EDIT, AUDIO]);
    await owner.locator("#timeline-search").fill(AUDIO);
    assert.equal(await owner.locator("#timeline-list button").count(), 0);
    const result = await fixture.send({ step: "restore" });
    assert.equal(result.paused, true);
    assert.equal(result.records, 2);
    assert.equal(result.obsolete_backup_refused, true);
    assert.deepEqual(unexpected, []);
    if (pilot) {
      const traffic = await fixture.send({ step: "pilot-result" });
      console.info("vault-pilot: " + JSON.stringify({ ...traffic, vault_audio_bytes: capture.media_bytes }));
    }
    await context.close();
  } finally {
    await browser?.close();
    await fixture.close();
  }
});
