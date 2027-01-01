const { chromium } = require("playwright");
const fs = require("node:fs/promises");
const path = require("node:path");
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const os = require("node:os");
const { startHttpFixture } = require("./support_private_vault_http.cjs");
const { mediaDeletionSmoke } = require("./archive_media_delete_ui.cjs");

(async () => {
    const { createArchiveFixture } = await import("./archive_fixture.mjs");
    const sampleDirectory = await fs.mkdtemp(path.join(os.tmpdir(), "td-playback-"));
    async function mediaSample(name, ...args) {
        const output = path.join(sampleDirectory, name);
        execFileSync("ffmpeg", ["-hide_banner", "-loglevel", "error", ...args, output], { timeout: 10000 });
        return fs.readFile(output);
    }
    let server, browser;
    try {
        server = await startHttpFixture({}, {
            module: "tests.legacy_ui_fixture",
            python: process.env.THREADDOCK_TEST_PYTHON || "python3",
        });
        browser = await chromium.launch({
            ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE
                ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE }
                : { channel: "chromium" }),
            args: ["--disable-gpu"],
        });
        const page = await browser.newPage({
            viewport: { width: 390, height: 844 },
            timezoneId: "America/Los_Angeles",
        });
        const errors = [];
        page.on("pageerror", (error) => errors.push(error.message));
        await page.route("https://telegram.org/**", (route) => route.abort());
        const url = server.origin + "/";
        const guest = await browser.newPage();
        await guest.route("https://telegram.org/**", (route) => route.abort());
        const home = await guest.goto(url + "?demo=1");
        assert.equal(home.status(), 200);
        const csp = home.headers()["content-security-policy"];
        assert.ok(csp, "Legacy archive response is missing its content security policy");
        const directives = csp.split(";").map((part) => part.trim());
        assert.ok(directives.includes("script-src 'self' https://telegram.org"));
        assert.ok(directives.includes("media-src 'self' blob:"));
        assert.ok(directives.includes("object-src 'none'"));
        await guest.getByRole("heading", { name: "ThreadDock" }).waitFor();
        assert.equal(await guest.locator(".event-row").count(), 0);
        assert.equal((await guest.request.get(url + "assets/demo.js")).status(), 404);
        assert.equal((await guest.request.get(url + "private-vault")).status(), 404);
        await guest.close();
        const fixture = createArchiveFixture();
        await fixture.request("/api/settings", { body: { timezone_auto: true, enabled: false } });
        const requests = [];
        let failActivation = true, chatsGate;
        await page.addInitScript(() => {
            window.Telegram = { WebApp: { initData: "fixture", ready() {}, expand() {}, onEvent() {} } };
        });
        await page.route("**/api/**", async (route) => {
            const req = route.request();
            const pathname = new URL(req.url()).pathname;
            requests.push(pathname);
            if (pathname === "/api/chats" && chatsGate) await chatsGate;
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
        assert.deepEqual(requests, ["/api/auth"]);
        assert.equal(await page.locator(".skeleton").count(), 0);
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
        // A selected conversation is resolved by the directory before its timeline is fetched.
        const photoEvent = page.locator('.event-row[data-id="8"]');
        const photoLabel = photoEvent.locator(".event-line strong");
        assert.equal(await photoLabel.textContent(), "Анна К. · @anna_demo");
        await page.goto(url + "?demo=1");
        await page.locator(".event-row").first().waitFor();
        assert.equal(await activation.count(), 0);
        await page.locator('.bottom-nav [data-view="settings"]').click();
        const storage = page.locator("#storage-form");
        await storage.locator('input[name="enabled"]').uncheck();
        await storage.getByRole("button", { name: "Сохранить" }).click();
        await activation.waitFor();
        await page.reload();
        // The unfiltered feed is independent: its first row must already contain the handle.
        const pendingChats = Promise.withResolvers();
        chatsGate = pendingChats.promise;
        await activate.click();
        try {
            assert.equal(await photoLabel.textContent(), "Анна К. · @anna_demo");
        } finally {
            pendingChats.resolve();
            chatsGate = undefined;
        }
        await page.locator(".event-row").first().waitFor();
        assert(await page.locator(".feed-day").count() > 0);
        assert.equal(await page.locator(".sidebar").isVisible(), false);
        assert(await page.locator(".bottom-nav").isVisible());
        await screenshot("mobile-feed");
        assert.equal(await page.locator(".archive-feed [data-action='delete-event']").count(), 0);
        assert.equal(await page.locator(".archive-feed .media-attachment, .archive-feed img").count(), 0);
        assert(await photoEvent.locator(".event-avatar .event-mark.edited").isVisible());
        assert.match(await photoEvent.locator(".event-line strong").innerText(), /@anna_demo/);
        const preview = photoEvent.locator(".event-text");
        assert.equal(await preview.evaluate((node) => getComputedStyle(node).whiteSpace), "nowrap");
        assert.equal(await photoEvent.locator(".event-text + .event-attachment-type").innerText(), "Фото");
        assert(await page.locator('.event-row[data-id="4"]').isVisible());
        assert.equal(await page.locator('.event-row[data-id="4"] .event-attachment-type').count(), 0);
        await page.setViewportSize({ width: 1200, height: 900 });
        await screenshot("desktop-feed");
        await page.setViewportSize({ width: 390, height: 844 });
        await page.locator('[data-action="feed-filters"]').click();
        const chatSelector = page.locator("#archive-chat");
        const previousSelector = await chatSelector.elementHandle();
        await chatSelector.selectOption("1");
        await page.waitForFunction((node) => !node.isConnected, previousSelector);
        await page.locator("#feed-start").fill("2000-01-01");
        await page.locator("#feed-end").fill("2099-12-31");
        await page.locator("#feed-period button[type=submit]").click();
        await page.locator('[data-action="clear-feed-dates"]').waitFor();
        const editsFilter = page.locator('[data-action="filter"][data-mode="edited"]');
        await editsFilter.click();
        await editsFilter.and(page.locator(".active")).waitFor();
        await page.locator('[data-action="feed-search"]').click();
        const searched = page.waitForRequest((req) => {
            const target = new URL(req.url());
            return target.pathname === "/api/events" && target.searchParams.get("chat") === "1" &&
                target.searchParams.get("kind") === "edited" && target.searchParams.get("q") === "Встречаемся" &&
                target.searchParams.get("date_start") === "2000-01-01";
        });
        await page.locator("#global-search").fill("Встречаемся");
        await searched;
        await page.locator(".event-row").first().getByText(/Встречаемся/).waitFor();
        await page.goto(url);
        await page.locator(".event-row").first().waitFor();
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
        await page.locator('dialog[open] .record-state').getByText("Однократный просмотр", { exact: true }).waitFor();
        await page.locator('.record-toolbar [data-action="close-modal"]').click();
        await page.locator('[data-action="filter"][data-mode="edited"]')
            .click();
        await page.locator(".event-row").first().click();
        await page.locator('dialog[open][data-view="record"]').waitFor();
        assert(await page.locator(".record-content").isVisible());
        const diff = page.locator(".version-diff");
        assert.deepEqual(await diff.locator(".diff-sign").allTextContents(), ["−", "+"]);
        assert.deepEqual(await diff.locator("code").allTextContents(), [
            "Встречаемся в 18:00?", "Встречаемся в 18:30?",
        ]);
        assert.equal(await diff.locator("del").innerText(), "18:00?");
        assert.equal(await diff.locator("ins").innerText(), "18:30?");
        await screenshot("mobile-event");
        await page.locator('.record-toolbar [data-action="close-modal"]')
            .click();
        await page.route("**/api/messages/3", async (route) => {
            const message = await fixture.request(route.request().url());
            const edited = message.versions.find((version) => version.edited);
            await route.fulfill({ json: {
                ...message,
                versions: [{
                    ...edited, has_previous: false, body: "Первая доступная версия",
                }, {
                    ...edited,
                    body: "Начало\nновая строка\nвторая строка\nКонец",
                    diff: [
                        { kind: "same", text: "Начало\n" },
                        { kind: "removed", text: "старая строка" },
                        { kind: "added", text: "новая строка\nвторая строка" },
                        { kind: "same", text: "\nКонец" },
                    ],
                }],
            } });
        }, { times: 1 });
        await page.setViewportSize({ width: 320, height: 844 });
        await page.locator('.event-row[data-id="8"]').click();
        await page.locator(".version-text").filter({ hasText: "Первая доступная версия" }).waitFor();
        assert.deepEqual(await diff.locator(".diff-sign").allTextContents(), ["", "−", "+", "+", ""]);
        assert.deepEqual(await diff.locator("code").allTextContents(), [
            "Начало", "старая строка", "новая строка", "вторая строка", "Конец",
        ]);
        assert(await diff.evaluate((element) => element.scrollWidth <= element.clientWidth + 1));
        await screenshot("layout-multiline-diff-320");
        await page.locator('.record-toolbar [data-action="close-modal"]').click();
        await page.setViewportSize({ width: 390, height: 844 });
        await page.locator('.bottom-nav [data-view="gallery"]').click();
        const deletedPreview = page.locator(`#preview-${"a".repeat(32)}`);
        await deletedPreview.waitFor();
        await page.locator('.bottom-nav [data-view="feed"]').click();
        const eventRow = page.locator('.event-row[data-id="8"]');
        await eventRow.click();
        const deleteEvent = page.locator('dialog[open] [data-action="delete-event"][data-id="8"]');
        await deleteEvent.click();
        const deleteEventForm = page.locator('dialog[open] #delete-form[data-kind="event"]');
        await deleteEventForm.waitFor();
        await deleteEventForm.locator('[data-action="close-modal"]').click();
        assert(await eventRow.isVisible());
        await eventRow.click();
        await deleteEvent.click();
        await screenshot("mobile-delete-event");
        const deletedEvent = page.waitForRequest((req) => req.url().endsWith("/api/events/8/delete"));
        await deleteEventForm.locator('button[type="submit"]').click();
        assert.deepEqual((await deletedEvent).postDataJSON(), { confirmation: "delete_event" });
        await page.getByText("Запись удалена из архива.", { exact: true }).waitFor();
        await eventRow.waitFor({ state: "detached" });
        await page.locator('.bottom-nav [data-view="gallery"]').click();
        await page.locator(".media-card").first().waitFor();
        assert.equal(await deletedPreview.count(), 0);
        await page.locator('.bottom-nav [data-view="stats"]').click();
        await page.locator(".dashboard-calendar").waitFor();
        await screenshot("mobile-statistics-ru");
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
        assert.equal(await page.locator(".dashboard-section").count(), 2);
        assert.equal(await page.locator(".dashboard-overview .dashboard-metric").count(), 5);
        await page.locator(".calendar-grid .calendar-cell").first().click();
        assert.match(await page.locator(".calendar-footer output").innerText(), /20 сообщ/);
        assert.match(await page.locator(".dashboard-metric small").first().innerText(), /\+2.*\+5/);
        assert(await page.locator(".dashboard-chats button").count() > 0);
        assert.match(await page.locator('#stats-chat option[value="1"]').innerText(), /@anna_demo/);
        await page.locator("#stats-chat").selectOption("1");
        await page.locator("#stats-days").selectOption("7");
        await page.locator("#stats-group").selectOption("hour");
        const filteredStats = page.waitForRequest((req) => {
            const target = new URL(req.url());
            return target.pathname === "/api/stats" && target.searchParams.get("chat") === "1" &&
                target.searchParams.get("days") === "7" && target.searchParams.get("group") === "hour";
        });
        const filterButton = page.locator('[data-action="stats-period"]');
        const previousButton = await filterButton.elementHandle();
        await filterButton.click();
        await filteredStats;
        await page.waitForFunction((button) => !button.isConnected, previousButton);
        await page.locator("#stats-days").selectOption("1");
        await page.locator("#stats-group").selectOption("week");
        const grouped = page.waitForRequest((req) => {
            const { searchParams } = new URL(req.url());
            return searchParams.get("days") === "1" && searchParams.get("group") === "week";
        });
        await filterButton.click();
        await grouped;
        await page.waitForFunction(() => document.querySelector("#stats-days")?.value === "1" &&
            !document.querySelector('[data-action="stats-period"]').disabled);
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
        await page.waitForFunction(() => !document.querySelector('[data-action="stats-period"]').disabled);
        await page.locator(".stats-details summary").click();
        await page.getByText(/^Выборка/).waitFor();
        await page.locator("#stats-days").selectOption("90");
        assert.equal(await page.locator("#stats-start").inputValue(), "");
        await page.locator('[data-action="stats-period"]').click();
        await page.getByText("Нет активности за этот период", { exact: true }).first().waitFor();
        await page.locator("summary").filter({ hasText: "Как считаются показатели" }).click();
        assert(await page.locator(".stats-method").evaluate((el) => el.open));
        assert(await page.locator("#stats-chat").isVisible());
        assert.equal(await page.locator(".dashboard-metric").count(), 5);
        await page.locator('.bottom-nav [data-view="settings"]').click();
        await page.getByText(/^Часовой пояс тихих часов: /).waitFor();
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
        await page.getByRole("heading", { name: "Message activity" }).waitFor();
        await page.getByRole("heading", { name: "Archive events" }).waitFor();
        assert.equal(await page.locator(".stats-date-field > span").first().innerText(), "Select");
        assert.equal(await page.locator(".dashboard-section").count(), 2);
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
            await deletionPage.goto(url + "?message=3");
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
            await deletionPage.locator('[data-action="delete-message"]').click();
            failNext = true;
            await deletionPage.locator("#delete-form button[type=submit]").click();
            await deletionPage.locator("#modal-toast.show").waitFor();
            assert(!((await deletionPage.locator("#modal-toast").innerText()).includes("private diagnostic")));
            assert(await deletionPage.locator("#delete-form").isVisible());
            await confirm("message", "delete_message");
            if (width === 1200) {
                await deletionPage.locator('.event-row[data-id="4"]').click();
                const event = deletionPage.locator('dialog[open] [data-action="delete-event"][data-id="4"]');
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
        await noDeviceTimezone.getByText(/^Часовой пояс тихих часов: /).waitFor();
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

        const layout = await browser.newPage({ viewport: { width: 320, height: 750 } });
        const playerRequests = [];
        layout.on("request", (req) => playerRequests.push(req.url()));
        layout.on("pageerror", (error) => errors.push(error.message));
        await layout.route("https://telegram.org/**", (route) => route.abort());
        await layout.addInitScript(() => {
            window.Telegram = { WebApp: { initData: "owner-a", ready() {}, expand() {}, onEvent() {} } };
            const revoke = URL.revokeObjectURL.bind(URL);
            const createURL = URL.createObjectURL.bind(URL);
            window.createdURLs = [];
            window.revoked = [];
            window.cspViolations = [];
            document.addEventListener("securitypolicyviolation", (event) => {
                window.cspViolations.push([event.violatedDirective, event.blockedURI]);
            });
            URL.createObjectURL = (blob) => {
                const url = createURL(blob);
                window.createdURLs.push(url);
                return url;
            };
            URL.revokeObjectURL = (url) => {
                window.revoked.push(url);
                revoke(url);
            };
        });
        const layoutApi = createArchiveFixture();
        const longName = "VeryLongSyntheticConversationName".repeat(4);
        const samples = await Promise.all([
            mediaSample("image.jpg", "-f", "lavfi", "-i", "testsrc2=size=128x72", "-frames:v", "1", "-threads", "1"),
            mediaSample("video.mp4", "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=15",
                "-t", "4", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", "-movflags", "+faststart"),
            mediaSample("voice.ogg", "-f", "lavfi", "-i", "sine=frequency=482", "-t", "4", "-c:a", "libopus"),
            mediaSample("circle.mp4", "-f", "lavfi", "-i", "testsrc2=size=128x128:rate=15",
                "-t", "4", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", "-movflags", "+faststart"),
            Buffer.from("%PDF-1.4\n% synthetic non-playable document\n"),
        ]);
        const kinds = ["photo", "video", "voice", "video_note", "document", "animation"];
        const types = ["image/jpeg", "video/mp4", "audio/ogg", "video/mp4", "application/pdf", "video/mp4"];
        samples.push(samples[1]);
        const testMedia = kinds.map((kind, i) => ({
            id: String(i).repeat(32), kind, mime_type: types[i], filename: kind + "-fixture." + ["jpg", "mp4", "ogg", "mp4", "pdf", "mp4"][i],
            size: samples[i].length, chat_title: longName, status: "ready",
            protected: kind === "video_note" ? 1 : 0, ephemeral: kind === "voice" ? 1 : 0,
        }));
        const expired = { ...testMedia[0], id: "f".repeat(32), filename: "expired-fixture.jpg", status: "remote", ephemeral: 1 };
        const large = { ...testMedia[1], id: "b".repeat(32), filename: "large-fixture.mp4", size: 129 * 1024 * 1024 };
        const broken = { ...testMedia[1], id: "c".repeat(32), filename: "broken-fixture.mp4" };
        const layoutRequests = [];
        const webp = Buffer.from("UklGRjYAAABXRUJQVlA4ICoAAACwAQCdASoQABAAAgA0JaACdLoABDAAAP7eEn/wQW1Hphx4f9x2Buu8QAA=", "base64");
        const farVideo = { ...testMedia[1], id: "9".repeat(32), filename: "offscreen.mp4" };
        const photos = ["portrait", "landscape"].map((shape, i) => ({
            ...testMedia[0], id: String(6 + i).repeat(32), filename: shape + ".svg", mime_type: "image/svg+xml",
        }));
        const gallery = [
            ...photos,
            testMedia[1],
            ...Array.from({ length: 24 }, (_, i) => ({
                ...testMedia[4], id: (100 + i).toString(16).padStart(32, "0"), filename: `fixture-${i}.pdf`,
            })),
            farVideo, large, broken,
        ];
        let holdStats, holdDetail, holdMedia, statsStarted, detailStarted, mediaStarted;
        const typedRecord = {
            id: 501, chat_id: 1, chat_title: longName, body: "Synthetic alpha record",
            sent_at: Math.floor(Date.now() / 1000), kind: "view_once", category: "view_once",
            media: [...testMedia, expired], versions: [],
        };
        await layout.route("**/api/**", async (route) => {
            const request = route.request();
            const target = new URL(request.url());
            const endpoint = target.pathname;
            layoutRequests.push(endpoint);
            const ownerB = request.headers().authorization === "Bearer owner-b";
            if (endpoint === "/api/auth") {
                const auth = await layoutApi.request(target, { body: request.postDataJSON() });
                return route.fulfill({ json: { ...auth, token: request.postDataJSON().init_data } });
            }
            if (endpoint === "/api/events" && !target.searchParams.get("compact")) {
                if (target.searchParams.get("kind") === "deleted") {
                    const cursor = target.searchParams.get("cursor");
                    if (cursor) assert.equal(target.searchParams.get("counts"), "0");
                    const length = cursor ? 1 : 16;
                    return route.fulfill({ json: {
                        items: Array.from({ length }, (_, i) => ({
                            ...typedRecord, id: cursor ? 884 : 900 - i, message_id: 501, kind: "deleted", category: "deleted",
                            occurred_at: typedRecord.sent_at, body: cursor ? "Last page fixture" : "First page fixture " + i,
                        })),
                        counts: cursor ? {} : { deleted: 17 },
                        next_cursor: cursor ? null : 885,
                        next_before: typedRecord.sent_at,
                    } });
                }
                return route.fulfill({ json: {
                    items: [{ ...typedRecord, id: 701, message_id: 501, media_kinds: kinds, body: ownerB ? "Synthetic bravo record" : typedRecord.body }],
                    counts: { view_once: 1 },
                } });
            }
            if (endpoint === "/api/messages/501") {
                if (holdDetail) {
                    detailStarted();
                    await holdDetail;
                }
                return route.fulfill({ json: typedRecord }).catch(() => {});
            }
            if (endpoint === "/api/gallery") {
                return route.fulfill({ json: { items: gallery } });
            }
            if (endpoint.endsWith("/preview")) {
                assert.match(request.headers().authorization, /^Bearer owner-[ab]$/);
                return route.fulfill({ contentType: "image/webp", body: webp }).catch(() => {});
            }
            if (endpoint.endsWith("/file")) {
                const photo = photos.find(({ id }) => endpoint === `/api/media/${id}/file`);
                if (photo) {
                    const [width, height] = photo === photos[0] ? [90, 240] : [240, 90];
                    return route.fulfill({
                        contentType: photo.mime_type,
                        body: `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}">
                            <rect width="100%" height="100%" fill="#253440" stroke="#87b7df" stroke-width="14"/>
                            <circle cx="50%" cy="50%" r="23" fill="#8fc7a5"/></svg>`,
                    });
                }
                const index = testMedia.findIndex(({ id }) => endpoint === `/api/media/${id}/file`);
                assert.match(request.headers().authorization, /^Bearer owner-[ab]$/);
                assert.equal(target.search, "");
                if (holdMedia && index === 1) {
                    mediaStarted();
                    await holdMedia;
                }
                const body = samples[index] || Buffer.from("synthetic unsupported codec");
                return route.fulfill({
                    contentType: index >= 0 ? testMedia[index].mime_type : broken.mime_type,
                    body,
                }).catch(() => {});
            }
            if (endpoint === "/api/stats" && holdStats) {
                statsStarted();
                await holdStats;
            }
            const result = await layoutApi.request(target, { method: request.method(), body: request.postDataJSON() });
            if (endpoint === "/api/chats") result.items[0].title = longName;
            return route.fulfill({ json: result }).catch(() => {});
        });
        await layout.goto(url);
        await layout.getByText("Synthetic alpha record", { exact: true }).waitFor();
        assert(!layoutRequests.includes("/api/session"));
        assert(!layoutRequests.includes("/api/stats"));
        assert.equal(await layout.locator(".archive-feed [data-action='delete-event'], .archive-feed .media-attachment").count(), 0);
        await layout.locator(".event-row").first().click();
        await layout.locator('dialog[open] .record-state.view_once').waitFor();
        assert.deepEqual(await layout.locator(".media-attachment[data-kind]").evaluateAll((nodes) => nodes.map((node) => node.dataset.kind)), [...kinds, "photo"]);
        await screenshot("layout-typed-attachments-320", layout);
        await layout.locator(`[data-id="${expired.id}"]`).click();
        await layout.locator('dialog [data-action="send-media"]').waitFor();
        assert(!layoutRequests.includes(`/api/media/${expired.id}/file`));
        await layout.locator('dialog button[data-action="close-modal"]').click();
        const firstVideo = testMedia[1];
        const videoFilePath = `/api/media/${firstVideo.id}/file`;
        let releaseMedia;
        holdMedia = new Promise((resolve) => { releaseMedia = resolve; });
        const startingMedia = new Promise((resolve) => { mediaStarted = resolve; });
        await layout.locator(".event-row").first().click();
        await layout.locator(`[data-id="${firstVideo.id}"]`).click();
        await startingMedia;
        const cancelledMedia = layout.waitForEvent("requestfailed", {
            predicate: (request) => new URL(request.url()).pathname === videoFilePath,
        });
        await layout.locator('dialog button[data-action="close-modal"]').click();
        await cancelledMedia;
        releaseMedia();
        holdMedia = null;
        assert.equal(await layout.locator("dialog video").count(), 0);

        const previewSelectors = ["img.full-media", "video.archive-av", "audio.archive-av", "video.archive-av", "a[download]", "video.archive-av"];
        for (const [i, file] of testMedia.entries()) {
            await layout.locator(".event-row").first().click();
            await layout.locator(`[data-id="${file.id}"]`).click();
            const preview = layout.locator("dialog " + previewSelectors[i]);
            await preview.waitFor({ state: i === 2 ? "attached" : "visible" });
            assert(await layout.locator('dialog [data-action="send-media"]').isVisible());
            await layout.locator("dialog [download]:visible").waitFor();
            if (file.protected || file.ephemeral) {
                assert(await layout.getByText(file.protected ? "Защищённое вложение" : "Исчезающее вложение", { exact: true }).isVisible());
            }
            if (file.mime_type.startsWith("video/") || file.mime_type.startsWith("audio/")) {
                await layout.waitForFunction(() => document.querySelector("dialog .archive-av")?.readyState >= 1);
                const stage = layout.locator('dialog [data-playback="videojs"]');
                await stage.waitFor();
                const button = stage.locator("media-play-button:visible").first();
                await button.waitFor();
                const localURL = await preview.getAttribute("src");
                assert(localURL.startsWith(`blob:${new URL(url).origin}/`));
                if (file.kind === "video_note") {
                    assert(await preview.evaluate((element) => element.playsInline &&
                        getComputedStyle(element).clipPath.startsWith("circle(")));
                    await screenshot("layout-circle-player-320", layout);
                }
                await button.click();
                await layout.waitForFunction(() => document.querySelector("dialog .archive-av")?.currentTime > 0.1);
                assert(!(await preview.evaluate((element) => element.paused)));
                const instance = await preview.elementHandle();
                await layout.locator('dialog button[data-action="close-modal"]').click();
                assert(await instance.evaluate((element) => element.paused && !element.hasAttribute("src")));
                assert(await layout.evaluate((resource) => window.revoked.includes(resource), localURL));
            } else {
                await layout.locator('dialog button[data-action="close-modal"]').click();
            }
        }
        assert.equal(playerRequests.filter((u) => u.endsWith("/assets/videojs-10.9.0.js")).length, 1);
        assert(playerRequests.every((u) => u.startsWith(url) || u.startsWith("blob:") || u.startsWith("https://telegram.org/")));
        assert.deepEqual(await layout.evaluate(() => window.cspViolations), []);

        async function checkGalleryPreviews() {
            for (const photo of photos) {
                const image = layout.locator(`#preview-${photo.id} img`);
                const result = await image.evaluate(async (img) => {
                    await img.decode();
                    const preview = img.parentElement;
                    return {
                        portrait: img.naturalHeight > img.naturalWidth,
                        fit: getComputedStyle(img).objectFit,
                        fullWidth: img.clientWidth === preview.clientWidth && preview.clientWidth === preview.parentElement.clientWidth,
                        fullHeight: img.clientHeight === preview.clientHeight,
                    };
                });
                assert.deepEqual(result, { portrait: photo === photos[0], fit: "contain", fullWidth: true, fullHeight: true });
            }
            const info = layout.locator(".media-info").first();
            assert((await info.textContent()).includes(longName));
            assert(await info.evaluate((node) => node.scrollWidth <= node.clientWidth), "Gallery metadata overflows its card");
            const icon = layout.locator('.media-preview[data-kind="document"] .icon').first();
            assert(await icon.evaluate((svg) => {
                const bounds = svg.getBoundingClientRect();
                const preview = svg.parentElement.getBoundingClientRect();
                return bounds.width > 0 && bounds.height > 0 &&
                    Math.abs(bounds.left + bounds.right - preview.left - preview.right) < 1 &&
                    Math.abs(bounds.top + bounds.bottom - preview.top - preview.bottom) < 1;
            }), "Gallery fallback icon is not centered");
        }
        await layout.locator('.bottom-nav [data-view="gallery"]').click();
        await layout.locator(`#preview-${firstVideo.id} img`).waitFor();
        await checkGalleryPreviews();
        await screenshot("layout-gallery-video-preview-320", layout);
        assert(!layoutRequests.includes(`/api/media/${farVideo.id}/preview`));
        await layout.locator(`#preview-${farVideo.id}`).scrollIntoViewIfNeeded();
        await layout.locator(`#preview-${farVideo.id} img`).waitFor();
        assert(!layoutRequests.includes(`/api/media/${farVideo.id}/file`));
        await layout.setViewportSize({ width: 1200, height: 750 });
        await layout.evaluate(() => scrollTo({ top: 0, behavior: "instant" }));
        await layout.waitForFunction((id) => {
            const image = document.querySelector(`#preview-${id} img`);
            const box = image?.getBoundingClientRect();
            return box && box.height > 0 && box.top >= 0 && box.bottom < innerHeight && image.complete;
        }, firstVideo.id);
        await layout.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
        await checkGalleryPreviews();
        await screenshot("layout-gallery-video-preview-1200", layout);
        for (const [file, text] of [
            [broken, "Этот формат не открывается в Mini App."],
            [large, "Файл слишком большой для просмотра здесь."],
        ]) {
            await layout.locator(`#preview-${file.id}`).click();
            await layout.getByText(text, { exact: true }).waitFor();
            await layout.locator('dialog button[data-action="close-modal"]').click();
        }
        assert(!layoutRequests.includes(`/api/media/${large.id}/file`));
        await layout.locator('.bottom-nav [data-view="feed"]').click();
        await layout.getByText("Synthetic alpha record", { exact: true }).waitFor();
        await layout.setViewportSize({ width: 320, height: 750 });

        let releaseStats;
        holdStats = new Promise((resolve) => { releaseStats = resolve; });
        const startingStats = new Promise((resolve) => { statsStarted = resolve; });
        await layout.locator('.bottom-nav [data-view="stats"]').click();
        await startingStats;
        await layout.locator(".skeleton-stats").waitFor();
        const cancelled = layout.waitForEvent("requestfailed", {
            predicate: (request) => new URL(request.url()).pathname === "/api/stats",
        });
        await layout.locator('.bottom-nav [data-view="feed"]').click();
        await cancelled;
        releaseStats();
        holdStats = null;
        await layout.getByText("Synthetic alpha record", { exact: true }).waitFor();
        assert.equal(await layout.locator(".statistics-section").count(), 0);

        await layout.locator('.filter[data-mode="deleted"]').click();
        await layout.getByText("First page fixture 0", { exact: true }).waitFor();
        const firstRow = await layout.locator(".event-row").first().elementHandle();
        await layout.locator("#more-sentinel").scrollIntoViewIfNeeded();
        await layout.getByText("Last page fixture", { exact: true }).waitFor();
        assert(await firstRow.evaluate((element) => element.isConnected));
        assert.equal(await layout.locator(".feed-day").count(), 1);
        assert.equal(await layout.locator(".filter[data-mode=deleted] span").innerText(), "17");
        await layout.locator('.filter[data-mode="all"]').click();
        await layout.getByText("Synthetic alpha record", { exact: true }).waitFor();

        await layout.evaluate(() => {
            document.documentElement.style.setProperty("--tg-safe-area-inset-top", "15px");
            document.documentElement.style.setProperty("--tg-content-safe-area-inset-top", "22px");
            document.documentElement.style.setProperty("--tg-content-safe-area-inset-bottom", "24px");
        });
        for (const width of [320, 360, 375, 390, 430, 768, 1024, 1200]) {
            await layout.setViewportSize({ width, height: 750 });
            for (const tab of ["settings", "gallery", "stats", "feed"]) {
                await layout.locator(`.bottom-nav [data-view="${tab}"]`).click();
                await layout.locator(".skeleton").waitFor({ state: "hidden" });
                assert(await layout.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${tab} overflows at ${width}px`);
                if (tab === "stats") {
                    assert.equal(await layout.locator(".dashboard-section").count(), 2);
                    assert(await layout.locator("#stats-group").isVisible());
                    assert(await layout.locator(".dashboard-calendar").isVisible());
                }
                if (tab === "settings") {
                    const controls = layout.locator(".danger-card .setting-footer > button");
                    assert.equal(await controls.count(), 3);
                    for (const button of await controls.all()) {
                        assert(await button.evaluate((element) => {
                            const rect = element.getBoundingClientRect();
                            const card = element.closest(".danger-card").getBoundingClientRect();
                            return rect.left >= card.left && rect.right <= card.right && rect.height >= 38;
                        }), `data controls overflow at ${width}px`);
                    }
                    if ([320, 768, 1200].includes(width)) {
                        await controls.last().scrollIntoViewIfNeeded();
                        await screenshot("layout-settings-" + width, layout);
                    }
                }
            }
        }
        await layout.setViewportSize({ width: 320, height: 750 });
        await layout.locator('.bottom-nav [data-view="settings"]').click();
        await layout.locator('[data-action="pin"]').click();
        await layout.locator('input[name="new_pin"]').focus();
        await layout.evaluate(() => {
            Object.defineProperty(window.visualViewport, "height", { value: 355, configurable: true });
            window.visualViewport.dispatchEvent(new Event("resize"));
        });
        assert(await layout.locator("dialog[open]").evaluate((element) => element.getBoundingClientRect().bottom <= 355));
        assert.equal(await layout.locator(".bottom-nav").isVisible(), false);
        await layout.locator('input[name="confirm_pin"]').scrollIntoViewIfNeeded();
        await layout.keyboard.press("Escape");
        await layout.evaluate(() => {
            delete window.visualViewport.height;
            window.visualViewport.dispatchEvent(new Event("resize"));
        });
        await layout.locator('.bottom-nav [data-view="feed"]').click();
        await layout.getByText("Synthetic alpha record", { exact: true }).waitFor();
        let releaseDetail;
        holdDetail = new Promise((resolve) => { releaseDetail = resolve; });
        const startingDetail = new Promise((resolve) => { detailStarted = resolve; });
        await layout.locator(".event-row").first().click();
        await startingDetail;
        await layout.evaluate(() => {
            window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true }));
            window.Telegram.WebApp.initData = "owner-b";
            window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
        });
        releaseDetail();
        await layout.getByText("Synthetic bravo record", { exact: true }).waitFor();
        assert.equal(await layout.getByText("Synthetic alpha record", { exact: true }).count(), 0);
        assert.equal(await layout.locator("dialog[open]").count(), 0);
        assert(await layout.evaluate((minimum) =>
            window.createdURLs.length >= minimum && window.createdURLs.every((url) => window.revoked.includes(url)), kinds.length));
        await layout.close();

        // Simulate an older browser or a missing optional bundle. The archive stays playable.
        const native = await browser.newPage({ viewport: { width: 390, height: 844 } });
        native.on("pageerror", (error) => errors.push(error.message));
        await native.route("https://telegram.org/**", (route) => route.abort());
        await native.route("**/assets/videojs-10.9.0.js", (route) => route.abort());
        await native.addInitScript(() => {
            window.Telegram = { WebApp: { initData: "fixture", ready() {}, expand() {}, onEvent() {} } };
            const revoke = URL.revokeObjectURL.bind(URL);
            window.lockRevoked = [];
            URL.revokeObjectURL = (url) => {
                window.lockRevoked.push(url);
                revoke(url);
            };
        });
        await native.route("**/api/**", async (route) => {
            const request = route.request();
            const target = new URL(request.url());
            if (target.pathname === "/api/gallery") return route.fulfill({ json: { items: [testMedia[1]] } });
            if (target.pathname.endsWith("/preview")) return route.fulfill({ contentType: "image/webp", body: webp });
            if (target.pathname.endsWith("/file")) {
                assert.match(request.headers().authorization, /^Bearer /);
                return route.fulfill({ contentType: "video/mp4", body: samples[1] });
            }
            const json = await layoutApi.request(target, { method: request.method(), body: request.postDataJSON() });
            if (target.pathname === "/api/auth") {
                json.session.owner = { ...json.session.owner, has_pin: true, auto_lock: 300 };
            }
            return route.fulfill({ json });
        });
        await native.goto(url);
        await native.locator('.bottom-nav [data-view="gallery"]').click();
        await native.locator(`#preview-${firstVideo.id}`).click();
        const nativeVideo = native.locator('dialog [data-playback="native"] video[controls]');
        await nativeVideo.waitFor();
        await native.waitForFunction(() => document.querySelector("dialog video")?.readyState >= 1);
        const active = await nativeVideo.elementHandle();
        const activeURL = await nativeVideo.getAttribute("src");
        await active.evaluate(async (element) => {
            element.muted = true;
            await element.play();
        });
        await native.evaluate(() => {
            Object.defineProperty(document, "hidden", { value: true, configurable: true });
            document.dispatchEvent(new Event("visibilitychange"));
        });
        await native.locator("#unlock-form").waitFor();
        assert(await active.evaluate((element) => element.paused && !element.hasAttribute("src") && !element.isConnected));
        assert(await native.evaluate((resource) => window.lockRevoked.includes(resource), activeURL));
        assert.equal(await native.locator("dialog[open]").count(), 0);
        await native.close();

        const states = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: "reduce" });
        states.on("pageerror", (error) => errors.push(error.message));
        await states.route("https://telegram.org/**", (route) => route.abort());
        await states.addInitScript(() => {
            window.Telegram = { WebApp: { initData: "fixture", ready() {}, expand() {}, onEvent() {} } };
        });
        const stateApi = createArchiveFixture();
        let releaseAuth, failAuth = true, failFeed = true, failSave = true, profileDeleted = false;
        const authGate = new Promise((resolve) => { releaseAuth = resolve; });
        const profile = {
            id: 76, kind: "profile", category: "profile", chat_id: 1, chat_title: "Анна", username: "",
            occurred_at: Math.floor(Date.now() / 1000), payload: { before: { title: "Анна" }, after: { title: "Анна С." } },
        };
        await states.route("**/api/**", async (route) => {
            const req = route.request();
            const target = new URL(req.url());
            const endpoint = target.pathname;
            if (endpoint === "/api/auth" && failAuth) {
                failAuth = false;
                await authGate;
                return route.fulfill({ status: 503, json: { code: "internal" } });
            }
            if (endpoint === "/api/events" && failFeed) {
                failFeed = false;
                return route.fulfill({ status: 503, json: { code: "internal" } });
            }
            if (endpoint === "/api/settings" && req.postDataJSON()?.notify_enabled !== undefined && failSave) {
                failSave = false;
                return route.fulfill({ status: 503, body: "Temporary failure" });
            }
            if (endpoint === "/api/events/76/delete") {
                assert.deepEqual(req.postDataJSON(), { confirmation: "delete_event" });
                profileDeleted = true;
                return route.fulfill({ json: { ok: true, vault_pending: 0, vault_manual: 0 } });
            }
            if (endpoint === "/api/events") {
                const items = target.searchParams.get("q") || profileDeleted ? [] : [profile];
                return route.fulfill({ json: { items, counts: {}, next_cursor: null } });
            }
            const json = await stateApi.request(target, { method: req.method(), body: req.postDataJSON() });
            if (endpoint === "/api/auth") json.session.connections = [];
            if (endpoint === "/api/session") json.connections = [];
            return route.fulfill({ json });
        });
        await states.goto(url);
        await states.locator(".skeleton[role=status]").waitFor();
        releaseAuth();
        await states.locator('[data-action="retry-login"]').click();
        await states.locator('[data-state="load-error"]').waitFor();
        assert(await states.locator('.bottom-nav [aria-current=page]').isVisible());
        await screenshot("mobile-load-error", states);
        await states.locator('[data-action="retry-view"]').click();
        await states.locator(".event-row").waitFor();
        await states.getByText("Telegram Business ещё не подключён", { exact: true }).waitFor();
        await screenshot("mobile-disconnected", states);
        await states.keyboard.press("Control+k");
        assert(await states.locator("#global-search").evaluate((node) => node === document.activeElement));
        await states.locator("#global-search").fill("Тестовый поиск без совпадений");
        await states.locator('[data-state="no-results"]').waitFor();
        await states.getByText("Попробуйте другое слово или измените фильтр.", { exact: true }).waitFor();
        await screenshot("mobile-no-results", states);
        await states.locator('[data-action="clear-search"]').click();
        const profileRow = states.locator('.event-row[data-id="76"]');
        assert.equal(await profileRow.locator(".event-line strong").textContent(), "Анна");
        await profileRow.click();
        await states.locator("dialog[open]").getByText("Анна С.", { exact: true }).waitFor();
        const removeProfile = states.locator('dialog[open] [data-action="delete-event"]');
        await removeProfile.click();
        await states.locator('#delete-form button[type=submit]').click();
        await states.locator('[data-state="empty"]').waitFor();
        assert.equal(await profileRow.count(), 0);
        await screenshot("mobile-empty", states);
        await states.locator('.bottom-nav [data-view="settings"]').click();
        const notifications = states.locator("#notification-form");
        await notifications.locator('input[name="notify_enabled"]').uncheck();
        await notifications.getByRole("button", { name: "Сохранить" }).click();
        const saveError = notifications.getByRole("alert");
        await saveError.waitFor();
        assert(await notifications.getByRole("button", { name: "Сохранить" }).isEnabled());
        assert.equal(await notifications.locator('input[name="notify_enabled"]').isChecked(), false);
        await saveError.scrollIntoViewIfNeeded();
        await screenshot("mobile-save-error", states);
        for (const selector of ["#notification-form .description", "#notification-form button.primary", "#notification-form .form-error"]) {
            const contrast = await states.locator(selector).first().evaluate((element) => {
                const channels = (color) => color.match(/[\d.]+/g).map(Number);
                const luminance = (rgb) => rgb.slice(0, 3).reduce((total, value, i) => {
                    const component = value / 255;
                    return total + [0.2126, 0.7152, 0.0722][i] *
                        (component <= 0.04045 ? component / 12.92 : ((component + 0.055) / 1.055) ** 2.4);
                }, 0);
                let surface = element;
                while (surface && channels(getComputedStyle(surface).backgroundColor)[3] === 0) surface = surface.parentElement;
                const a = luminance(channels(getComputedStyle(element).color));
                const b = luminance(channels(getComputedStyle(surface).backgroundColor));
                return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
            });
            assert(contrast >= 4.5, `${selector} contrast was ${contrast.toFixed(2)}:1`);
        }
        await notifications.getByRole("button", { name: "Сохранить" }).click();
        await states.getByText("Настройки сохранены", { exact: true }).waitFor();
        assert.equal(await states.locator("#notification-form [role=alert]:visible").count(), 0);
        await states.locator('.bottom-nav [data-view="stats"]').click();
        const cells = states.locator(".calendar-grid button");
        await cells.first().focus();
        await states.keyboard.press("ArrowRight");
        assert.equal(await cells.nth(7).evaluate((node) => node === document.activeElement && node.tabIndex === 0), true);
        assert.equal(await cells.first().evaluate((node) => node.tabIndex), -1);
        await states.keyboard.press("Enter");
        assert.equal(await cells.nth(7).getAttribute("aria-pressed"), "true");
        assert(await cells.nth(7).evaluate((node) => node.getBoundingClientRect().width >= 24 &&
            node.getBoundingClientRect().height >= 24 && getComputedStyle(node).outlineStyle !== "none"));
        assert(await states.locator(".top-actions .icon-button").first().evaluate((node) => {
            const rect = node.getBoundingClientRect();
            return rect.width >= 44 && rect.height >= 44;
        }));
        await screenshot("mobile-calendar-keyboard", states);
        await states.close();
        await mediaDeletionSmoke(browser, url, samples[1], screenshot, errors);
        assert.deepEqual(errors, []);
        console.log("UI_CHECK_PASSED 320–1200px, keyboard and contrast, event details, media playback and deletion, recovery states, session isolation");
    } finally {
        try {
            await browser?.close();
        } finally {
            try {
                await server?.close();
            } finally {
                await fs.rm(sampleDirectory, { recursive: true, force: true });
            }
        }
    }
})().catch((error) => {
    console.error(error);
    process.exitCode = 1;
});
