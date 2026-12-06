const { chromium } = require("playwright");
const http = require("node:http");
const fs = require("node:fs/promises");
const path = require("node:path");
const assert = require("node:assert/strict");

(async () => {
    const { createArchiveFixture } = await import("./archive_fixture.mjs");
    const root = path.resolve("archive/web");
    const types = {
        ".html": "text/html",
        ".js": "text/javascript",
        ".css": "text/css",
        ".svg": "image/svg+xml",
        ".woff2": "font/woff2",
    };
    const server = http.createServer(async (req, res) => {
        const name = new URL(req.url, "http://localhost").pathname.replace(
            /^\/assets\//,
            "/",
        );
        const file = name === "/" ? "index.html" : name.slice(1);
        if (
            ![
                "index.html",
                "app.js",
                "style.css",
                "texts.js",
                "icon.svg",
                "onest-cyrillic.woff2",
                "onest-latin.woff2",
            ].includes(file)
        ) {
            res.writeHead(404).end();
            return;
        }
        try {
            res.writeHead(200, { "Content-Type": types[path.extname(file)] });
            res.end(await fs.readFile(path.join(root, file)));
        } catch {
            res.writeHead(500).end();
        }
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    let browser;
    try {
        browser = await chromium.launch({
            channel: "chromium",
            args: ["--disable-gpu"],
        });
        const page = await browser.newPage({
            viewport: { width: 390, height: 844 },
            timezoneId: "America/Los_Angeles",
        });
        const errors = [];
        page.on("pageerror", (error) => errors.push(error.message));
        await page.route("https://telegram.org/**", (route) => route.abort());
        const url = "http://127.0.0.1:" + server.address().port + "/";
        const guest = await browser.newPage();
        await guest.route("https://telegram.org/**", (route) => route.abort());
        await guest.goto(url + "?demo=1");
        await guest.getByRole("heading", { name: "ThreadDock" }).waitFor();
        assert.equal(await guest.locator(".event-row").count(), 0);
        assert.equal((await guest.request.get(url + "assets/demo.js")).status(), 404);
        await guest.close();
        const fixture = createArchiveFixture();
        await fixture.request("/api/settings", { body: { timezone_auto: true, enabled: false } });
        const requests = [];
        let failActivation = true;
        await page.addInitScript(() => {
            window.Telegram = { WebApp: { initData: "fixture", ready() {}, expand() {}, onEvent() {} } };
        });
        await page.route("**/api/**", async (route) => {
            const req = route.request();
            const pathname = new URL(req.url()).pathname;
            requests.push(pathname);
            if (pathname === "/api/settings" && req.postDataJSON()?.enabled === true &&
                req.postDataJSON()?.consent) {
                if (failActivation) {
                    failActivation = false;
                    return route.fulfill({ status: 500, json: { code: "unavailable" } });
                }
            }
            if (pathname.endsWith("/file")) {
                return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg"><rect width="100%" height="100%" fill="gray"/></svg>' });
            }
            return route.fulfill({ json: await fixture.request(req.url(), { method: req.method(), body: req.postDataJSON() }) });
        });
        async function screenshot(name, target = page) {
            const bytes = await target.screenshot();
            const directory = path.join(
                process.env.RUNNER_TEMP || ".deploy-work",
                "threaddock-ui",
            );
            await fs.mkdir(directory, { recursive: true });
            await fs.writeFile(path.join(directory, name + ".png"), bytes);
            if (process.env.UI_SCREENSHOT_LOG !== "1") return;
            const encoded = bytes.toString("hex").replace(
                /[0-9a-f]/g,
                (c) => String.fromCharCode(97 + parseInt(c, 16)),
            );
            for (let index = 0; index < encoded.length; index += 16000) {
                console.log(
                    "SCREENSHOT_CHUNK " +
                        JSON.stringify({
                            name,
                            data: encoded.slice(index, index + 16000),
                        }),
                );
            }
        }
        await page.goto(url + "?chat=99");
        const activation = page.locator("#activate-archive");
        await activation.waitFor();
        assert.deepEqual(requests, ["/api/auth", "/api/session"]);
        assert.equal(await activation.locator("input").count(), 0);
        assert.equal(await page.evaluate(async () => (await document.fonts.load("14px Onest", "архив ThreadDock")).length), 2);
        await screenshot("mobile-activation");
        const activate = activation.getByRole("button", { name: "Включить архив" });
        await activate.click();
        await activation.getByRole("alert").waitFor();
        assert.equal(requests.includes("/api/chats"), false);
        const enable = page.waitForRequest((req) => req.postDataJSON()?.consent === "archive-permitted-chats");
        await activation.getByRole("button", { name: "Попробовать ещё раз" }).click();
        assert.deepEqual((await enable).postDataJSON(), { enabled: true, paused: false, consent: "archive-permitted-chats" });
        await page.locator("#archive-chat").waitFor();
        assert.equal(await page.locator("#archive-chat").inputValue(), "1");
        assert.match(await page.locator("#archive-chat option:checked").innerText(), /@anna_demo/);
        await page.goto(url + "?demo=1");
        await page.locator(".event-row").first().waitFor();
        assert.equal(await activation.count(), 0);
        await page.locator('.bottom-nav [data-view="settings"]').click();
        const storage = page.locator("#storage-form");
        await storage.locator('input[name="enabled"]').uncheck();
        await storage.getByRole("button", { name: "Сохранить" }).click();
        await activation.waitFor();
        await page.reload();
        await activate.click();
        await page.locator(".event-row").first().waitFor();
        assert(await page.locator(".feed-day").count() > 0);
        assert.equal(await page.locator(".sidebar").isVisible(), false);
        assert(await page.locator(".bottom-nav").isVisible());
        await screenshot("mobile-feed");
        const navBounds = await page.locator(".bottom-nav").evaluate((el) => {
            const rect = el.getBoundingClientRect();
            return {
                top: rect.top,
                bottom: rect.bottom,
                height: innerHeight,
                position: getComputedStyle(el).position,
            };
        });
        console.log("UI_NAV_BOUNDS " + JSON.stringify(navBounds));
        assert(
            navBounds.top >= 0 && navBounds.top < navBounds.height - 40 &&
                navBounds.bottom <= navBounds.height + 1,
        );
        assert(
            await page.evaluate(() =>
                document.documentElement.scrollWidth <= innerWidth + 1
            ),
        );
        await page.locator('[data-action="filter"][data-mode="view_once"]').click();
        await page.locator(".event-row").first().click();
        await page.locator('dialog[open] .record-state').getByText("Одноразовые", { exact: true }).waitFor();
        await page.locator('.record-toolbar [data-action="close-modal"]').click();
        await page.locator('[data-action="filter"][data-mode="edited"]')
            .click();
        await page.locator(".event-row").first().click();
        await page.locator('dialog[open][data-view="record"]').waitFor();
        assert(await page.locator(".record-content").isVisible());
        assert(await page.locator(".version ins").count() > 0);
        assert(await page.locator(".version del").count() > 0);
        await screenshot("mobile-event");
        await page.locator('.record-toolbar [data-action="close-modal"]')
            .click();
        await page.locator('.bottom-nav [data-view="gallery"]').click();
        const deletedPreview = page.locator(`#preview-${"a".repeat(32)}`);
        await deletedPreview.waitFor();
        await page.locator('.bottom-nav [data-view="feed"]').click();
        const deleteEvent = page.locator('[data-action="delete-event"][data-id="8"]');
        await deleteEvent.click();
        const deleteEventForm = page.locator('dialog[open] #delete-form[data-kind="event"]');
        await deleteEventForm.waitFor();
        await deleteEventForm.locator('[data-action="close-modal"]').click();
        assert(await deleteEvent.isVisible());
        await deleteEvent.click();
        await screenshot("mobile-delete-event");
        const deletedEvent = page.waitForRequest((req) => req.url().endsWith("/api/events/8/delete"));
        await deleteEventForm.locator('button[type="submit"]').click();
        assert.deepEqual((await deletedEvent).postDataJSON(), { confirmation: "delete_event" });
        await page.getByText("Запись удалена из архива.", { exact: true }).waitFor();
        await deleteEvent.waitFor({ state: "detached" });
        await page.locator('.bottom-nav [data-view="gallery"]').click();
        await page.locator(".media-card").first().waitFor();
        assert.equal(await deletedPreview.count(), 0);
        await page.locator('.bottom-nav [data-view="stats"]').click();
        await page.locator(".heatmap").waitFor();
        await screenshot("mobile-statistics-ru");
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
        assert.equal(await page.locator(".statistics-section").count(), 5);
        assert.equal(await page.locator(".insight-metrics").count(), 2);
        assert.match(await page.locator('#stats-chat option[value="1"]').innerText(), /@anna_demo/);
        await page.locator("#stats-chat").selectOption("1");
        await page.locator("#stats-days").selectOption("7");
        const filteredStats = page.waitForRequest((req) => {
            const target = new URL(req.url());
            return target.pathname === "/api/stats" && target.searchParams.get("chat") === "1" &&
                target.searchParams.get("days") === "7";
        });
        const filterButton = page.locator('[data-action="stats-period"]');
        const previousButton = await filterButton.elementHandle();
        await filterButton.click();
        await filteredStats;
        await page.waitForFunction((button) => !button.isConnected, previousButton);
        await page.route("**/api/stats?**", async (route) => {
            const req = route.request();
            const query = new URL(req.url()).searchParams;
            const data = await fixture.request(req.url());
            if (query.has("date_start")) {
                data.sample_is_partial = true;
            } else if (query.get("days") === "90") {
                data.totals = { messages: 0, deleted: 0, edited: 0, outgoing: 0, favorites: 0 };
                data.activity = [];
                data.heatmap = Array.from({ length: 7 }, () => Array(24).fill(0));
            }
            await route.fulfill({ json: data });
        });
        await page.locator("#stats-start").fill("2026-03-08");
        await page.locator("#stats-end").fill("2026-03-08");
        const dated = page.waitForRequest((req) => new URL(req.url()).searchParams.get("date_start") === "2026-03-08");
        await page.locator('[data-action="stats-period"]').click();
        await dated;
        await page.getByText(/^Выборка/).waitFor();
        await page.locator("#stats-days").selectOption("90");
        assert.equal(await page.locator("#stats-start").inputValue(), "");
        await page.locator('[data-action="stats-period"]').click();
        await page.locator(".heatmap").waitFor({ state: "hidden" });
        assert(await page.getByText("Недостаточно данных", { exact: true }).count() >= 1);
        await page.locator("summary").filter({ hasText: "Как считаются показатели" }).click();
        assert(await page.locator(".stats-method").evaluate((el) => el.open));
        assert(await page.locator("#stats-chat").isVisible());
        assert.equal(await page.locator(".stat").count(), 4);
        await page.locator('.bottom-nav [data-view="settings"]').click();
        await page.getByText(/^Часовой пояс тихих часов — /).waitFor();
        assert.equal(await page.locator("#timezone-mode").inputValue(), "auto");
        assert.equal((await fixture.request("/api/session")).owner.timezone_name, "America/Los_Angeles");
        await page.locator('[data-action="delete-stats"]').click();
        await page.locator('dialog[open] #delete-form[data-kind="stats"]').waitFor();
        await page.getByRole("button", { name: "Отмена" }).click();
        await page.locator('[data-action="delete-history"]').click();
        const deleteHistory = page.locator('dialog[open] #delete-form[data-kind="history"]');
        await deleteHistory.waitFor();
        assert.equal(await deleteHistory.locator('input[name="confirmation"]').count(), 0);
        const deletion = page.waitForRequest((req) => req.url().endsWith("/api/history/delete"));
        await deleteHistory.locator('button[type="submit"]').click();
        assert.deepEqual((await deletion).postDataJSON(), { confirmation: "clear_history" });
        await page.getByText("История архива очищена.", { exact: true }).waitFor();
        await page.locator('.bottom-nav [data-view="feed"]').click();
        await page.getByText("Нет событий", { exact: true }).waitFor();
        await page.setViewportSize({ width: 1200, height: 900 });
        assert(
            await page.evaluate(() =>
                document.documentElement.scrollWidth <= innerWidth + 1
            ),
        );
        await page.locator('button[data-view="settings"]:visible').first().click();
        await page.locator("#language").selectOption("en");
        await page.getByText("How the archive works", { exact: true }).waitFor();
        assert.equal(await page.locator("html").getAttribute("lang"), "en");
        assert.equal(await page.title(), "ThreadDock Archive");
        assert.equal(await page.locator("#toast.show").count(), 0);
        await page.getByText("How the archive works", { exact: true }).click();
        assert(await page.locator("details.trigger-help").evaluate((el) => el.open));
        await page.evaluate(() => window.scrollTo(0, 0));
        await screenshot("desktop-settings-en");
        await page.reload();
        await page.locator('button[data-view="settings"]:visible').first().click();
        await page.getByText("How the archive works", { exact: true }).waitFor();
        assert.equal(await page.locator("#theme").count(), 0);
        await page.locator("#timezone-mode").selectOption("manual");
        await page.locator('[name="timezone_name"]').fill("America/New_York");
        const timezone = page.waitForRequest((req) => req.url().endsWith("/api/settings") && req.method() === "PATCH");
        await page.locator('#notification-form button').click();
        assert.equal((await timezone).postDataJSON().timezone_name, "America/New_York");
        await page.getByText(/^Quiet hours · /).waitFor();
        await page.reload();
        await page.locator('button[data-view="settings"]:visible').first().click();
        assert.equal(await page.locator('[name="timezone_name"]').inputValue(), "America/New_York");
        await page.locator('button[data-view="stats"]:visible').first().click();
        await page.getByRole("heading", { name: "Overview" }).waitFor();
        assert.equal(await page.getByText("DD/MM/YYYY", { exact: true }).count(), 2);
        assert.equal(await page.locator(".statistics-section").count(), 5);
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
        await screenshot("desktop-statistics-en");
        await page.locator('button[data-view="settings"]:visible').first().click();
        const exportButton = page.locator('.danger-card [data-action="export"]');
        let exportStatus = "done";
        let submits = 0;
        await page.route("**/api/export", async (route) => {
            submits++;
            await route.fulfill({ json: { task_id: 16 } });
        });
        await page.route("**/api/tasks/16", async (route) => {
            if (exportStatus === "pending") {
                exportStatus = "failed";
                return route.fulfill({ json: { status: "running" } });
            }
            return route.fulfill({
                json: { status: exportStatus, error_code: exportStatus === "failed" ? "export_incomplete" : null },
            });
        });
        async function sendExport() {
            await exportButton.click();
            await page.locator("#export-form button[type=submit]").click();
        }
        const completed = page.waitForResponse((response) => response.url().endsWith("/api/tasks/16"));
        await sendExport();
        await completed;
        assert.equal(await page.locator("#toast.show").count(), 0);
        exportStatus = "pending";
        await sendExport();
        await page.getByText("Preparing export…", { exact: true }).waitFor();
        await page.getByText("Only part of the export was sent. Check your private chat with the bot.", { exact: true }).waitFor();
        assert.equal(submits, 2);
        await page.setViewportSize({ width: 390, height: 844 });
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
        await page.evaluate(() => window.scrollTo(0, 0));
        await screenshot("mobile-settings-en");
        for (const [width, language] of [[390, "ru"], [1200, "en"]]) {
            const deletionPage = await browser.newPage({ viewport: { width, height: 900 } });
            deletionPage.on("pageerror", (error) => errors.push(error.message));
            await deletionPage.route("https://telegram.org/**", (route) => route.abort());
            await deletionPage.addInitScript(() => {
                window.Telegram = { WebApp: { initData: "fixture", ready() {}, expand() {}, onEvent() {} } };
            });
            const api = createArchiveFixture();
            await api.request("/api/settings", { body: { language } });
            const requests = [];
            let failNext = false;
            await deletionPage.route("**/api/**", async (route) => {
                const request = route.request();
                const path = new URL(request.url()).pathname;
                const body = request.postDataJSON();
                if (path.endsWith("/delete") || path === "/api/delete-me") {
                    requests.push(body);
                    if (failNext) {
                        failNext = false;
                        return route.fulfill({ status: 400, json: { code: "invalid_request", message_key: "invalid_details", error: "private diagnostic" } });
                    }
                }
                return route.fulfill({ json: await api.request(request.url(), { method: request.method(), body }) });
            });
            await deletionPage.goto(url);
            async function confirm(kind, confirmation, options = {}) {
                const form = deletionPage.locator(`#delete-form[data-kind="${kind}"]`);
                await form.waitFor();
                assert.equal(await form.locator('input[name="confirmation"]').count(), 0);
                assert.equal(/[А-Яа-яЁё]/u.test(await form.innerText()), language === "ru");
                if (kind === "chat") {
                    await form.locator('select[name="days"]').selectOption(String(options.days));
                    await form.locator('input[name="exclude"]').check();
                }
                const before = requests.length;
                await form.locator("button[type=submit]").click();
                await form.waitFor({ state: "hidden" });
                assert.equal(requests.length, before + 1);
                assert.deepEqual(requests.at(-1), { confirmation, ...options });
            }
            await deletionPage.locator(".event-row").first().click();
            await deletionPage.locator('[data-action="delete-message"]').click();
            failNext = true;
            await deletionPage.locator("#delete-form button[type=submit]").click();
            await deletionPage.locator("#modal-toast.show").waitFor();
            assert(!((await deletionPage.locator("#modal-toast").innerText()).includes("private diagnostic")));
            assert(await deletionPage.locator("#delete-form").isVisible());
            await confirm("message", "delete_message");
            if (width === 1200) {
                const event = deletionPage.locator('[data-action="delete-event"][data-id="4"]');
                await event.click();
                await screenshot("desktop-delete-event", deletionPage);
                await confirm("event", "delete_event");
                await event.waitFor({ state: "detached" });
            }
            await deletionPage.locator('[data-action="feed-filters"]').click();
            await deletionPage.locator("#archive-chat").selectOption("1");
            await deletionPage.locator('[data-action="chat-settings"]').click();
            await deletionPage.locator('[data-action="delete-chat"]').click();
            await confirm("chat", "delete_chat_history", { days: 3, exclude: true });
            await deletionPage.locator('button[data-view="settings"]:visible').first().click();
            await deletionPage.locator('[data-action="delete-stats"]').click();
            await confirm("stats", "reset_statistics");
            await deletionPage.locator('[data-action="delete-history"]').click();
            await confirm("history", "clear_history");
            await deletionPage.locator('[data-action="delete-all"]').click();
            await confirm("all", "delete_archive");
            await deletionPage.getByRole("heading", { name: "ThreadDock" }).waitFor();
            await deletionPage.close();
        }
        const noDeviceTimezone = await browser.newPage();
        await noDeviceTimezone.route("https://telegram.org/**", (route) => route.abort());
        await noDeviceTimezone.addInitScript(() => {
            window.Telegram = { WebApp: { initData: "fixture", ready() {}, expand() {}, onEvent() {} } };
            const resolvedOptions = Intl.DateTimeFormat.prototype.resolvedOptions;
            Intl.DateTimeFormat.prototype.resolvedOptions = function () {
                const { timeZone, ...options } = resolvedOptions.call(this);
                return options;
            };
        });
        const fallbackAPI = createArchiveFixture();
        await fallbackAPI.request("/api/settings", { body: { timezone_auto: true, timezone_name: "Europe/Moscow" } });
        let automaticUpdates = 0;
        await noDeviceTimezone.route("**/api/**", async (route) => {
            const req = route.request();
            if (req.method() === "PATCH") automaticUpdates++;
            return route.fulfill({ json: await fallbackAPI.request(req.url(), { method: req.method(), body: req.postDataJSON() }) });
        });
        await noDeviceTimezone.goto(url);
        await noDeviceTimezone.locator('button[data-view="settings"]:visible').first().click();
        await noDeviceTimezone.getByText(/^Часовой пояс тихих часов — /).waitFor();
        assert.equal(automaticUpdates, 0);
        assert.equal((await fallbackAPI.request("/api/session")).owner.timezone_name, "Europe/Moscow");
        await noDeviceTimezone.close();
        const sendPage = await browser.newPage({ viewport: { width: 390, height: 844 } });
        sendPage.on("pageerror", (error) => errors.push(error.message));
        await sendPage.route("https://telegram.org/**", (route) => route.abort());
        await sendPage.addInitScript(() => {
            window.Telegram = { WebApp: { initData: "fixture", ready() {}, expand() {}, onEvent() {} } };
        });
        const mediaId = "a".repeat(32);
        const media = {
            id: mediaId, kind: "photo", filename: "fixture.jpg", size: 123,
            chat_title: "Fixture", status: "ready", protected: 0, ephemeral: 1,
        };
        const confirmPath = `/api/media/${mediaId}/send/confirm`;
        const created = 1234567890.5;
        const responses = {
            "/api/auth": { token: "fixture", csrf: "fixture", locked: false, user: { id: 10 } },
            "/api/session": { owner: { enabled: 1, language: "ru" }, bot_username: "fixture_bot" },
            "/api/chats": { items: [] },
            "/api/events": { items: [], counts: {} },
            "/api/gallery": { items: [media] },
            [`/api/media/${mediaId}/send`]: { task_id: 14, status: "uncertain" },
            "/api/tasks/14": { id: 14, created_at: created, status: "uncertain" },
            [confirmPath]: { task_id: 15, status: "pending" },
            "/api/tasks/15": { id: 15, status: "done" },
        };
        let confirmations = 0;
        await sendPage.route("**/api/**", (route) => {
            const routePath = new URL(route.request().url()).pathname;
            if (routePath === confirmPath) confirmations++;
            return route.fulfill({ json: responses[routePath] || {} });
        });
        await sendPage.goto(url.split("?")[0]);
        await sendPage.locator('.bottom-nav [data-view="gallery"]').click();
        await sendPage.locator('[data-action="send-media"]').click();
        const confirmation = sendPage.locator('dialog[open] #send-retry-form');
        await confirmation.waitFor();
        await confirmation.locator('button[type="submit"]').click();
        assert.equal(confirmations, 0);
        await confirmation.locator('[name="checked_chat"]').check();
        const posted = sendPage.waitForRequest((req) => req.url().endsWith(confirmPath));
        await confirmation.locator('button[type="submit"]').click();
        assert.deepEqual((await posted).postDataJSON(), { task_id: 14, created_at: created, checked_chat: true });
        await confirmation.waitFor({ state: "hidden" });
        assert.equal(confirmations, 1);
        await sendPage.close();
        assert.deepEqual(errors, []);
        console.log("UI_CHECK_PASSED login, mobile and desktop, RU/EN, all deletions, export progress, confirmed media retry");
    } finally {
        try {
            await browser?.close();
        } finally {
            server.close();
        }
    }
})().catch((error) => {
    console.error(error);
    process.exitCode = 1;
});
