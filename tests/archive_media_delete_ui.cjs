const assert = require("node:assert/strict");

// The Mini App is served by the real archive HTTP fixture. Only the data and
// mutation responses below are synthetic; server-side ownership is tested in Python.
async function mediaDeletionSmoke(browser, url, video, screenshot, errors) {
    const { createArchiveFixture } = await import("./archive_fixture.mjs");
    const fallback = createArchiveFixture();
    const page = await browser.newPage({ viewport: { width: 320, height: 750 } });
    page.on("pageerror", (error) => errors.push(error.message));
    try {
        await page.route("https://telegram.org/**", (route) => route.abort());
        await page.addInitScript(() => {
            window.Telegram = { WebApp: { initData: "deletion-fixture", ready() {}, expand() {}, onEvent() {} } };
            const revoke = URL.revokeObjectURL.bind(URL);
            window.deletedPlayerURLs = [];
            URL.revokeObjectURL = (url) => {
                window.deletedPlayerURLs.push(url);
                revoke(url);
            };
        });

        const single = { id: "a".repeat(32), filename: "video-only.mp4", kind: "video", mime_type: "video/mp4",
            status: "ready", size: video.length, chat_title: "Synthetic chat" };
        const remoteFile = { ...single, id: "b".repeat(32), filename: "remote.pdf", kind: "document",
            mime_type: "application/pdf", status: "remote" };
        const retained = { ...single, id: "c".repeat(32), filename: "retained.mp4" };
        const records = new Map([
            [801, { body: "", media: [single] }],
            [802, { body: "Текст остаётся в архиве", media: [remoteFile, retained] }],
        ]);
        const stamp = Math.floor(Date.now() / 1000);
        const record = (id, fields) => ({
            id, chat_id: 1, chat_title: "Synthetic chat", sent_at: stamp, occurred_at: stamp, kind: "deleted",
            category: "deleted", versions: [], ...fields,
        });
        const confirmations = [];
        let rejectFirst = true;
        let waitForDeletion;
        await page.route("**/api/**", async (route) => {
            const req = route.request();
            const endpoint = new URL(req.url()).pathname;
            const detail = endpoint.match(/^\/api\/messages\/(\d+)$/);
            const deleting = endpoint.match(/^\/api\/media\/([a-f0-9]{32})\/delete$/);
            if (deleting) {
                confirmations.push(deleting[1]);
                assert.equal(req.method(), "POST");
                assert.equal(req.headers()["x-csrf-token"], "fixture-only");
                assert.deepEqual(req.postDataJSON(), { confirmation: "delete_media" });
                if (rejectFirst) {
                    rejectFirst = false;
                    return route.fulfill({ json: { ok: false, events_removed: 0 } });
                }
                if (waitForDeletion) await waitForDeletion;
                const target = [...records].find(([, fields]) => fields.media.some(({ id }) => id === deleting[1]));
                assert.ok(target, "must delete only an existing attachment");
                const [id, fields] = target;
                fields.media = fields.media.filter((item) => item.id !== deleting[1]);
                const empty = !fields.body && fields.media.length === 0;
                if (empty) records.delete(id);
                return route.fulfill({ json: { ok: true, events_removed: Number(empty) } });
            }
            if (endpoint === "/api/gallery") {
                return route.fulfill({ json: { items: [...records.values()].flatMap(({ media }) => media) } });
            }
            if (endpoint === "/api/events") {
                return route.fulfill({ json: { items: [...records].map(([id, fields]) => ({
                    ...record(id + 100, fields), message_id: id, media_kinds: fields.media.map(({ kind }) => kind),
                })) } });
            }
            if (detail && records.has(Number(detail[1]))) {
                const id = Number(detail[1]);
                return route.fulfill({ json: record(id, records.get(id)) });
            }
            if (endpoint.endsWith("/preview")) return route.fulfill({ status: 204 });
            if (endpoint.endsWith("/file")) return route.fulfill({ contentType: "video/mp4", body: video });
            return route.fulfill({ json: await fallback.request(req.url(), { method: req.method(), body: req.postDataJSON() }) });
        });

        await page.goto(url);
        const galleryTab = page.locator('.bottom-nav [data-view="gallery"]');
        await galleryTab.click();
        const destroy = (item) => page.getByRole("button", { name: `Удалить вложение: ${item.filename}`, exact: true });
        const confirm = page.locator('dialog[open] #delete-form[data-kind="media"]');
        const videoCard = page.locator(".media-card").filter({ has: page.locator(`#preview-${single.id}`) });
        await videoCard.locator('[data-action="send-media"]').waitFor();
        await destroy(single).click();
        await confirm.getByText(/Переписка в Telegram не изменится/).waitFor();
        assert(await confirm.getByRole("button", { name: "Отмена" }).evaluate((node) => node === document.activeElement));
        await screenshot("mobile-media-delete-confirmation", page);
        await page.keyboard.press("Enter"); // keyboard defaults to Cancel, not Delete
        await confirm.waitFor({ state: "hidden" });
        assert.deepEqual(confirmations, []);
        assert(await videoCard.isVisible());

        // A failed mutation keeps the attachment visible and never claims success.
        await destroy(single).click();
        await confirm.getByRole("button", { name: "Удалить вложение", exact: true }).click();
        await page.locator("#modal-toast.show").waitFor();
        assert(await confirm.isVisible());
        assert.deepEqual(confirmations, [single.id]);
        await confirm.getByRole("button", { name: "Отмена" }).click();
        assert(await videoCard.isVisible());

        await page.locator(`#preview-${single.id}`).click();
        const player = page.locator('dialog[open][data-view="media"]');
        const download = player.getByRole("link", { name: "Скачать" });
        await download.waitFor();
        await player.locator("video.archive-av").waitFor();
        const blob = await download.getAttribute("href");
        assert(blob.startsWith("blob:"));
        await player.getByRole("button", { name: `Удалить вложение: ${single.filename}` }).click();
        const releaseDeletion = Promise.withResolvers();
        waitForDeletion = releaseDeletion.promise;
        try {
            await confirm.getByRole("button", { name: "Удалить вложение", exact: true }).click();
            await confirm.and(page.locator('[aria-busy="true"]')).waitFor();
            await page.keyboard.press("Escape");
            assert(await confirm.isVisible());
            assert(await confirm.getByRole("button", { name: "Отмена" }).isDisabled());
        } finally {
            releaseDeletion.resolve();
            waitForDeletion = undefined;
        }
        await page.getByText("Вложение и пустое событие удалены из архива.", { exact: true }).waitFor();
        await videoCard.waitFor({ state: "detached" });
        assert(await page.evaluate((href) => window.deletedPlayerURLs.includes(href), blob));
        assert.equal(await page.locator("dialog[open] video.archive-av").count(), 0);
        assert.equal(await page.locator("dialog[open] a[data-media-download]").count(), 0);
        assert(await destroy(retained).isVisible());

        const feedTab = page.locator('.bottom-nav [data-view="feed"]');
        await feedTab.click();
        const mixed = page.locator('.event-row[data-id="902"]');
        await mixed.waitFor();
        assert.equal(await page.locator('.event-row[data-id="901"]').count(), 0);
        await mixed.click();
        await destroy(remoteFile).click(); // remote/unplayable is still an owner-scoped attachment
        await confirm.getByRole("button", { name: "Удалить вложение", exact: true }).click();
        await page.getByText("Вложение удалено из архива.", { exact: true }).waitFor();
        await mixed.click();
        await page.locator(".record-content").getByText("Текст остаётся в архиве", { exact: true }).waitFor();
        assert(await destroy(retained).isVisible());
        assert.equal(await destroy(remoteFile).count(), 0);
        assert.deepEqual(confirmations, [single.id, single.id, remoteFile.id]);
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
    } finally {
        await page.close();
    }
}

exports.mediaDeletionSmoke = mediaDeletionSmoke;
