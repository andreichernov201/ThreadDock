const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const path = require("node:path");
const { createInterface } = require("node:readline");
const { test } = require("node:test");
const { device, hasNoPersistentSecrets, scope, timelinePath, withFixture } = require(
  "./support_private_vault_browser.cjs",
);

const secondScope = { ...scope, owner_id: 2, vault_id: "cee948e4ca87438fb396807ec7d33593" };

async function startReadServer(origin, owners) {
  const child = spawn(process.env.VAULT_PYTHON || "python3", ["-B", "-m", "tests.private_vault_read_fixture"], {
    cwd: path.resolve(__dirname, ".."),
    stdio: ["pipe", "pipe", "pipe"],
  });
  const reader = createInterface({ input: child.stdout });
  const exit = once(child, "close");
  let stderr = "";
  child.stderr.setEncoding("utf8").on("data", (chunk) => {
    stderr = (stderr + chunk).slice(-4096);
  });
  child.stdin.on("error", () => {});
  child.stdin.write(JSON.stringify({ origin, owners }) + "\n");
  let deadline;
  try {
    const [line] = await Promise.race([
      once(reader, "line"),
      exit.then(() => {
        throw new Error(stderr || "Local aiohttp fixture stopped");
      }),
      new Promise((_, reject) => {
        deadline = setTimeout(() => reject(new Error("Local aiohttp fixture did not start")), 35000);
      }),
    ]);
    const result = JSON.parse(line);
    return {
      ...result,
      async close() {
        child.stdin.end();
        const [status] = await exit;
        assert.equal(status, 0, stderr);
      },
    };
  } catch (error) {
    child.kill();
    await exit;
    throw error;
  } finally {
    clearTimeout(deadline);
    reader.close();
  }
}

async function makePublicRecipients(page) {
  await page.locator("#create").click();
  await page.locator("#status[data-result=created]").waitFor();
  await page.locator("#hide-code").click();
  return page.evaluate(() => recoveryFixture.publicRecipients());
}

function attachTimeline(page, context, session, { held = false } = {}) {
  return page.evaluate(async ({ context, session, held }) => {
    const { timelineHttp } = await import("/timeline_http.mjs");
    const httpPage = timelineHttp({ context, session });
    globalThis.readFixture = { release: null };
    return recoveryFixture.showTimeline(async ({ cursor }, signal) => {
      // Use one row per page to exercise a continuation on a two-record fixture.
      const result = await httpPage({ cursor, limit: 1 }, signal);
      if (!held) return result;
      return await new Promise((resolve) => {
        readFixture.release = () => resolve(result);
      });
    });
  }, { context, session, held });
}

async function load(page) {
  await page.locator("#timeline-next").click();
  await page.locator("#timeline-status[data-result=loaded]").waitFor({ state: "attached" });
}

test(
  "Chromium reads and searches actual authenticated ciphertext HTTP pages",
  { timeout: 90_000 },
  (t) =>
    withFixture(async (browser, fixture) => {
      const first = await device(browser, fixture);
      const second = await device(browser, fixture, undefined, secondScope);
      const [firstKey, secondKey] = await Promise.all([
        makePublicRecipients(first.page),
        makePublicRecipients(second.page),
      ]);
      const server = await startReadServer(fixture.origin, [
        { scope, recipients: firstKey },
        { scope: secondScope, recipients: secondKey },
      ]);
      try {
        fixture.bindTimeline(server.port);
        const submitted = [];
        first.page.on("request", (request) => {
          if (new URL(request.url()).pathname === timelinePath) {
            const values = request.postDataJSON();
            submitted.push({ keys: Object.keys(values).sort(), firstPage: values.cursor === null });
          }
        });

        await t.test("the adapter sends paging only; search and version details make no request", async () => {
          assert.ok(await attachTimeline(first.page, scope, server.sessions[0]));
          await load(first.page);
          assert.ok(await first.page.getByRole("button", { name: "Архив владельца 1" }).isVisible());
          await load(first.page);
          const search = first.page.locator("#timeline-search");
          await search.fill("архив владельца 1");
          await first.page.getByRole("button", { name: "Правка владельца 1" }).click();
          assert.equal(await first.page.locator("#timeline-details article").count(), 2);
          await search.fill("Архив владельца 2");
          assert.equal(await first.page.locator("#timeline-list > li").count(), 0);
          const fields = ["cursor", "init_data", "key_epoch", "limit", "protocol", "vault_id"];
          assert.deepEqual(submitted, [{ keys: fields, firstPage: true }, { keys: fields, firstPage: false }]);
          assert.ok(await hasNoPersistentSecrets(first.page));
        });

        await t.test("wrong active scope is refused and removes the local view", async () => {
          assert.ok(await attachTimeline(first.page, secondScope, server.sessions[0]));
          const denied = first.page.waitForResponse((response) =>
            new URL(response.url()).pathname === timelinePath && response.status() === 403
          );
          await first.page.locator("#timeline-next").click();
          await denied;
          await first.page.locator("#timeline").waitFor({ state: "hidden" });
          assert.equal(await first.page.evaluate(() => recoveryFixture.publicRecipients()), null);
        });

        await t.test("another account opens only its row and ignores an in-flight reply after local lock", async () => {
          assert.ok(await attachTimeline(second.page, secondScope, server.sessions[1]));
          await load(second.page);
          assert.ok(await second.page.getByRole("button", { name: "Архив владельца 2" }).isVisible());
          assert.equal(await second.page.getByRole("button", { name: /владельца 1/ }).count(), 0);
          assert.ok(await attachTimeline(second.page, secondScope, server.sessions[1], { held: true }));
          await second.page.locator("#timeline-next").click();
          await second.page.waitForFunction(() => Boolean(readFixture.release));
          await second.page.locator("#timeline-lock").click();
          await second.page.evaluate(() => readFixture.release());
          assert.ok(await second.page.locator("#timeline").isHidden());
          assert.equal(await second.page.locator("#timeline-list > li").count(), 0);
          assert.equal(await second.page.locator("#timeline-details article").count(), 0);
          assert.ok(await hasNoPersistentSecrets(second.page));
          assert.deepEqual(fixture.unexpected, []);
        });
      } finally {
        await first.context.close();
        await second.context.close();
        await server.close();
      }
    }, { httpRead: true }),
);
