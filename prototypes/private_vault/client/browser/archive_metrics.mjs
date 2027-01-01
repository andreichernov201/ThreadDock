import { reportingKey, sourceChat } from "../timeline_entry.mjs";
import { calendarKey } from "./archive_data.mjs";

const wordLimit = 32768;
function newer(a, b) {
    if (!b || a.changed !== b.changed) return !b || a.changed > b.changed;
    const imported = Number(a.position !== null) - Number(b.position !== null);
    if (imported) return imported < 0;
    if (a.position !== b.position) return a.position < b.position;
    if (a.fromReply !== b.fromReply) return !a.fromReply;
    if (a.order !== b.order) return a.order > b.order;
    if (a.edited !== b.edited) return a.edited;
    return a.id < b.id;
}

// Full scans cross bounded decryption windows. Retain numeric observations
// and grouping keys only. Never cache bodies, words, filenames or chat names.
export function metricIndex(seed) {
    const messages = new Map(seed?.messages),
        activity = new Map(seed?.activity),
        deletions = new Map(seed?.deletions),
        files = new Map(seed?.files);
    let expires = seed?.expires ?? Infinity;
    function collect(data, deadline) {
        expires = Math.min(expires, deadline);
        const groupKeys = new Map();
        for (const [group, { versions }] of data.groups ?? []) {
            const first = versions[0];
            if (!first || first.historical_event) continue;
            const key = reportingKey(first)?.message ?? group;
            groupKeys.set(group, key);
            const v = versions.find((item) => item.kind !== "deleted");
            if (!v) continue;
            const facts = reportingKey(v);
            const row = {
                id: v.id,
                time: v.sent_at,
                chat: sourceChat(v),
                outgoing: v.outgoing,
                changed: v.changed_at,
                position: facts?.position ?? v.legacy_source?.position ?? null,
                fromReply: Boolean(facts?.fromReply),
                order: facts?.order ?? 0,
                edited: v.kind === "edit",
                reply: Boolean(facts?.reply),
                length: 0,
                link: false,
            };
            if (!newer(row, messages.get(key))) continue;
            for (const _ of v.body) row.length++;
            row.link = /(?:https?:\/\/|www\.)\S+/iu.test(v.body);
            messages.set(key, row);
        }
        for (const event of [...data.events, ...(data.keywords ?? [])]) {
            if (event.category === "new") continue;
            const time = event.occurred_at;
            if (!activity.has(event.id)) activity.set(event.id, {
                time,
                chat: event.chat,
                kind: event.category,
            });
            const key = groupKeys.get(event.group_id);
            if (key && event.kind === "deleted") {
                deletions.set(
                    key,
                    Math.min(time, deletions.get(key) ?? Infinity),
                );
            }
        }
        for (const row of data.gallery) {
            if (!(row.saved ?? row.available)) continue;
            const id = row.attachment.attachment_id ?? row.attachment.id ??
                row.version.id + ":" + row.index;
            if (files.has(id)) continue;
            files.set(id, {
                time: row.version.sent_at,
                chat: sourceChat(row.version),
                kind: row.attachment.kind,
            });
        }
        return true;
    }
    return {
        collect,
        result: (complete) => ({
            complete,
            expires,
            messages,
            activity,
            deletions,
            files,
        }),
    };
}

function midnight(date, delta = 0) {
    return new Date(
        date.getFullYear(),
        date.getMonth(),
        date.getDate() + delta,
    );
}
const seconds = (date) => date.getTime() / 1000;
const day = (date) => calendarKey(seconds(date));
const civil = (date) =>
    Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86400000;
export function period({ days, from, to }, now = new Date()) {
    if (!from && !to && days === 1) {
        const end = seconds(now);
        return { start: end - 86400, end, previous: end - 172800 };
    }
    const first = from ? new Date(from + "T00:00:00") : midnight(now, 1 - days);
    const last = to ? new Date(to + "T00:00:00") : midnight(now);
    const count = civil(last) - civil(first) + 1;
    if (
        Boolean(from) !== Boolean(to) || !(count >= 1 && count <= 366) ||
        (from && (day(first) !== from || day(last) !== to))
    ) return null;
    return {
        start: seconds(first),
        end: seconds(midnight(last, 1)),
        previous: seconds(midnight(first, -count)),
    };
}

function bucket(date, group) {
    if (group === "hour") {
        return date.getTime() -
            (date.getMinutes() * 60 + date.getSeconds()) * 1000 -
            date.getMilliseconds();
    }
    return +midnight(date, group === "week" ? -(date.getDay() + 6) % 7 : 0);
}
function range(start, end, group) {
    const slots = new Map();
    for (let t = bucket(new Date(start * 1000), group); t < end * 1000;) {
        slots.set(t, { time: t, incoming: 0, outgoing: 0, events: 0 });
        t = group === "hour"
            ? t + 3600000
            : +midnight(new Date(t), group === "week" ? 7 : 1);
    }
    return slots;
}
const add = (map, key) => map.set(key, (map.get(key) ?? 0) + 1);
function distribution(values) {
    const n = values.length;
    values.sort((a, b) => a - b);
    return {
        count: n,
        median: n ? (values[(n - 1) >> 1] + values[n >> 1]) / 2 : null,
        p90: n ? values[Math.ceil(n * 0.9) - 1] : null,
    };
}
function counters() {
    return {
        total: 0,
        incoming: 0,
        outgoing: 0,
        chats: new Map(),
        events: 0,
        kinds: new Map(),
    };
}
export function metrics(index, filter, visible, now) {
    const bounds = period(filter, now);
    if (!bounds) return null;
    const { start, end, previous } = bounds;
    const current = counters(), prior = counters();
    const series = range(start, end, filter.group),
        calendar = range(start, end, "day");
    const content = {
        characters: 0,
        longest: 0,
        links: 0,
        replies: 0,
        media: new Map(),
        words: new Map(),
        delays: [0, 0, 0, 0, 0],
    };
    const rows = [], deleted = new Set(), chats = new Set();
    function target(row) {
        if (row.chat) chats.add(row.chat);
        if (
            (filter.chat && row.chat !== filter.chat) || row.time < previous ||
            row.time >= end
        ) return null;
        return row.time >= start ? current : prior;
    }
    for (const [key, row] of index.messages) {
        const counts = target(row);
        if (!counts) continue;
        const direction = row.outgoing ? "outgoing" : "incoming";
        counts.total++;
        counts[direction]++;
        if (!counts.chats.has(row.chat)) {
            counts.chats.set(row.chat, { total: 0, incoming: 0, outgoing: 0 });
        }
        const chat = counts.chats.get(row.chat);
        chat.total++;
        chat[direction]++;
        if (counts !== current) continue;
        const date = new Date(row.time * 1000);
        series.get(bucket(date, filter.group))[direction]++;
        calendar.get(+midnight(date))[direction]++;
        rows.push(row);
        content.characters += row.length;
        content.longest = Math.max(content.longest, row.length);
        content.links += Number(row.link);
        content.replies += Number(row.reply);
        const delay = index.deletions.get(key) - row.time;
        if (delay >= 0) {
            content.delays[
                [60, 3600, 86400, 604800, Infinity].findIndex((x) => delay < x)
            ]++;
            deleted.add(row.id);
        }
    }
    for (const event of index.activity.values()) {
        const counts = target(event);
        if (!counts) continue;
        counts.events++;
        add(counts.kinds, event.kind);
        if (counts === current) {
            series.get(bucket(new Date(event.time * 1000), filter.group))
                .events++;
        }
    }
    for (const file of index.files.values()) {
        if (target(file) === current) add(content.media, file.kind);
    }
    // Words are computed only for the currently unlocked page window.
    let sampled = 0;
    for (const { versions } of visible.values()) {
        for (const v of versions) {
            if (!deleted.has(v.id)) continue;
            sampled++;
            for (const [word] of v.body.matchAll(/\p{L}{4,}/gu)) {
                if (word.length <= 80 && content.words.size < wordLimit) {
                    add(content.words, word.toLowerCase());
                }
            }
        }
    }
    content.partial = sampled < deleted.size || content.words.size >= wordLimit;
    const last = new Map(), incoming = [], outgoing = [];
    for (
        const row of rows.sort((a, b) => a.time - b.time || a.order - b.order)
    ) {
        const before = last.get(row.chat);
        last.set(row.chat, row);
        if (!before || before.outgoing === row.outgoing) continue;
        const elapsed = row.time - before.time;
        if (elapsed > 0 && elapsed < 86400) {
            (row.outgoing ? outgoing : incoming).push(elapsed);
        }
    }
    const replies = {
        incoming: distribution(incoming),
        outgoing: distribution(outgoing),
        all: distribution([...incoming, ...outgoing]),
    };
    return {
        current,
        prior,
        series: [...series.values()],
        calendar: [...calendar.values()],
        content,
        replies,
        chats,
    };
}
