import assert from "node:assert/strict";
import { test } from "node:test";
import { metricIndex, metrics, period } from "./browser/archive_metrics.mjs";
import { archiveData, matchingEvents } from "./browser/archive_data.mjs";
import { timelineVersion } from "./timeline_entry.mjs";

const now = new Date(2026, 1, 7, 13);
const t = +now / 1000;
const filter = { days: 7, group: "day", chat: 0 };
function version(id, time, outgoing, body, update = 1, chat = 17) {
    return timelineVersion(
        {
            vault_id: "8f21c6ff32e447099cd605813a6852aa",
            record_id: id + "-" + update,
            expires_at: t + 300,
        },
        {
            connection_id: "example",
            source_chat_id: chat,
            title: "Synthetic chat",
            telegram_id: id,
            sent_at: time,
            changed_at: time + update,
            outgoing,
            edited_update: update > 1,
            captured_from_reply: false,
            update_id: update,
            payload: {
                body,
                media: [],
                protected: false,
                ephemeral: false,
                temporary_kind: null,
            },
        },
    ).view;
}

test("edits, repeated pages and deletions preserve one observation per message", () => {
    const index = metricIndex();
    const groups = new Map([
        ["a", { versions: [version(1, t, false, "example example", 2)] }],
        ["b", { versions: [version(2, t + 20, true, "😀")] }],
        ["c", { versions: [version(3, t + 80, false, "https://example.org")] }],
        ["d", { versions: [version(4, t - 7 * 86400, false, "prior")] }],
        ["e", { versions: [version(5, t, true, "elsewhere", 1, 20)] }],
    ]);
    const events = ["new", "edited", "deleted"].map((kind) => ({
        id: kind,
        group_id: "a",
        kind,
        category: kind,
        chat: 17,
        occurred_at: t + 60,
    }));
    const gallery = [{
        version: groups.get("a").versions[0],
        attachment: { attachment_id: "file", kind: "photo" },
        available: true,
    }];
    for (const deadline of [t + 20, t + 60]) {
        assert.ok(index.collect({ groups, events, gallery }, deadline));
    }
    index.collect({
        groups: new Map([["other", {
            versions: [version(1, t, false, "old")],
        }]]),
        events: [],
        gallery: [],
    }, t + 30);
    const data = index.result(true);
    assert.equal(data.expires, t + 20);
    assert.equal(data.messages.size, 5);
    assert.ok(!JSON.stringify([...data.messages]).includes("example example"));
    const result = metrics(data, { ...filter, chat: 17 }, groups, now);
    assert.equal(result.prior.total, 1);
    assert.equal(result.current.total, 3);
    assert.equal(result.current.events, 2);
    assert.deepEqual(result.series.map((s) => s.incoming + s.outgoing), [
        0,
        0,
        0,
        0,
        0,
        0,
        3,
    ]);
    assert.equal(result.series.at(-1).outgoing, 1);
    assert.equal(result.content.characters, 35);
    assert.equal(result.content.links, 1);
    assert.equal(result.content.media.get("photo"), 1);
    assert.equal(result.content.words.get("example"), 2);
    assert.equal(result.content.delays[1], 1);
    assert.deepEqual(result.replies.all, { count: 2, median: 40, p90: 60 });
    assert.equal(metrics(data, filter, new Map(), now).content.partial, true);
});

test("calendar ranges include the final day and preserve local boundaries across a clock change", () => {
    const previous = process.env.TZ;
    try {
        process.env.TZ = "America/New_York";
        const dates = { from: "2026-03-07", to: "2026-03-09" };
        const { start, end, previous: prior } = period(dates);
        assert.equal(end - start, 71 * 3600);
        assert.equal(start - prior, 72 * 3600);
        assert.equal(
            metrics(
                metricIndex().result(true),
                { ...dates, group: "day" },
                new Map(),
            ).series.length,
            3,
        );
        for (const to of ["", "2026-03-06", "2026-02-31", "2027-03-08"]) {
            assert.equal(period({ ...dates, to }), null);
        }
    } finally {
        if (previous === undefined) delete process.env.TZ;
        else process.env.TZ = previous;
    }
});

test("equal-second feed uses Telegram update order across the combined display category", () => {
    const versions = [version(1, t, false, "x", 1), version(2, t - 1, true, "y", 2)];
    const events = ["protected_media", "reply_media", "view_once"].map((kind, i) => ({
        id: String(i), group_id: "g", kind, occurred_at: t, version: versions[i % 2],
    }));
    const data = archiveData({ snapshot: () => [{ id: "g", versions }], events: () => events });
    assert.deepEqual(matchingEvents(data.events, { mode: "view_once" }).map(e => e.id), ["1", "0", "2"]);
    assert.equal(data.events[0].kind, "reply_media");
});

test("full statistics do not stop at the old 32768 limit", () => {
    const expectedSizes = new Set([32767, 32768, 32769, 50000, 100000]);
    const stats = metricIndex();
    let rows = [], events = [], gallery = [];
    function flush() {
        const groups = new Map(rows.map(v => [v.id, { versions: [v] }]));
        assert.equal(stats.collect({ groups, events, gallery }, t + 300), true);
        rows = []; events = []; gallery = [];
    }
    let outgoing = 0, edits = 0, photos = 0;
    for (let i = 1; i <= 100000; i++) {
        const v = version(i, t, i % 2 === 0, "synthetic", 1 + Number(i % 3 === 0));
        rows.push(v);
        outgoing += Number(v.outgoing);
        if (i % 3 === 0) {
            edits++;
            events.push({ id: "edit:" + i, group_id: v.id, category: "edited", kind: "edited", chat: 17, occurred_at: t });
        }
        if (i % 2 === 0) {
            photos++;
            gallery.push({ version: v, attachment: { attachment_id: "photo:" + i, kind: "photo" }, available: true });
        }
        if (rows.length >= 1000 || expectedSizes.has(i)) flush();
        if (expectedSizes.has(i)) {
            const index = stats.result(true);
            const report = metrics(index, filter, new Map(), now);
            assert.equal(index.messages.size, i);
            assert.equal(report.current.total, i);
            assert.equal(report.current.outgoing, outgoing);
            assert.equal(report.current.incoming, i - outgoing);
            assert.equal(report.current.events, edits);
            assert.equal(report.content.media.get("photo"), photos);
        }
    }
});

test("deletion keeps its update order while displaying a prior revision", () => {
    const original = version(1, t, false, "before", 1);
    function revision(id, update, deleted) {
        return timelineVersion({ vault_id: "8f21c6ff32e447099cd605813a6852aa", record_id: String(update), expires_at: null }, {
            connection_id: "example", source_chat_id: 17, telegram_id: id, sent_at: t,
            changed_at: t + 10, title: "Synthetic chat", outgoing: false,
            edited_update: !deleted, deleted_update: deleted, captured_from_reply: false, update_id: update,
            payload: { body: "", media: [], protected: false, ephemeral: false, temporary_kind: null },
        }).view;
    }
    const deletion = revision(1, 100, true), edit = revision(2, 99, false);
    const data = archiveData({ snapshot: () => [{ id: "a", versions: [deletion, original] }, { id: "b", versions: [edit] }],
        events: () => [{ id: "delete", group_id: "a", occurred_at: t + 10, kind: "deleted", version: deletion },
            { id: "edit", group_id: "b", occurred_at: t + 10, kind: "edited", version: edit }] });
    assert.deepEqual(data.events.map(row => row.id), ["delete", "edit"]);
    assert.equal(data.events[0].version, original);
});

test("additive statistics merge agrees with a full scan for late history, edit, deletion and saved child replay", () => {
    const original = version(1, t - 10, false, "old", 1), edit = version(1, t - 10, false, "new version https://example.test", 2);
    const other = version(2, t - 100, true, "peer", 1), late = version(3, t - 7 * 86400, false, "older import", 1);
    const event = (id, kind, group_id, occurred_at) => ({ id, kind, category: kind, group_id, chat: 17, occurred_at });
    const file = (version, saved, available = saved) => ({ version, saved, available, attachment: { attachment_id: "child", kind: "document" } });
    const base = metricIndex();
    base.collect({ groups: new Map([["original", {versions: [original]}], ["other", {versions: [other]}]]), events: [],
        gallery: [file(original, false)] }, t + 300);
    const delta = metricIndex(base.result(true));
    delta.collect({ groups: new Map([["edit", {versions: [edit]}], ["late", {versions: [late]}]]),
        events: [event("edit-1", "edited", "edit", t - 8), event("delete-1", "deleted", "edit", t - 4)],
        gallery: [file(original, true, false)] }, t + 250);
    // Parent replay after media completion must not count its body or event twice.
    delta.collect({ groups: new Map([["replayed", {versions: [original]}]]), events: [], gallery: [file(original, true, false)] }, t + 250);
    const full = metricIndex();
    full.collect({ groups: new Map([["merged", {versions: [edit, original]}], ["other", {versions: [other]}], ["late", {versions: [late]}]]),
        events: [event("edit-1", "edited", "merged", t - 8), event("delete-1", "deleted", "merged", t - 4)],
        gallery: [file(original, true, false)] }, t + 250);
    for (const field of ["messages", "activity", "deletions", "files"]) assert.deepEqual(delta.result(true)[field], full.result(true)[field]);
    assert.deepEqual(metrics(delta.result(true), filter, new Map(), now), metrics(full.result(true), filter, new Map(), now));
    assert.equal(base.result(true).files.size, 0);
    assert.equal(delta.result(true).files.size, 1);
});
