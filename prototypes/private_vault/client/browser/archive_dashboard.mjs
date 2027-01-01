import { metrics, period } from "./archive_metrics.mjs";

export const defaultFilters = () => ({
    days: 30,
    group: "day",
    chat: 0,
    from: "",
    to: "",
});
function node(tag, name, text) {
    const part = document.createElement(tag);
    if (name) part.className = name;
    if (text != null) part.textContent = text;
    return part;
}
function block(title, ...children) {
    const part = node("section", "panel dashboard-panel");
    part.append(node("h3", "", title), ...children);
    return part;
}
function fold(title, ...children) {
    const part = node("details", "panel trigger-help stats-details");
    part.append(node("summary", "", title), ...children);
    return part;
}
const count = (row) => row.incoming + row.outgoing;
const dateFormat = (lang, hourly = false) =>
    new Intl.DateTimeFormat(lang, {
        day: "numeric",
        month: "short",
        ...(hourly && { hour: "2-digit", minute: "2-digit" }),
    });

function controls(c, filter, names, apply, lang) {
    const form = node("form", "panel stats-controls");
    function field(key, label, options, value) {
        const row = node("label", "field", label);
        if (key === "group") row.classList.add("stats-group-field");
        const input = node(options ? "select" : "input");
        input.id = "stats-" + key;
        if (options) {
            for (const [id, title] of options) {
                input.append(new Option(title, String(id)));
            }
        } else input.type = "date";
        input.value = String(value);
        if (options) row.append(input);
        else {
            const wrap = node("span", "stats-date-field"), label = node("span");
            label.setAttribute("aria-hidden", "true");
            input.lang = lang;
            input.oninput = () =>
                label.textContent = input.value
                    ? new Date(input.value + "T00:00:00").toLocaleDateString(
                        lang,
                    )
                    : c.CHOOSE_DATE;
            input.oninput();
            wrap.append(input, label);
            row.append(wrap);
        }
        form.append(row);
        return input;
    }
    const chat = field(
        "chat",
        c.CONVERSATION,
        [[0, c.ALL_CHATS], ...names],
        filter.chat,
    );
    const days = field("days", c.PERIOD, [
        [1, c.STATS_24_HOURS],
        [7, c.STATS_7_DAYS],
        [30, c["30_DAYS"]],
        [90, c["90_DAYS"]],
        [0, c.VAULT_DATES],
    ], filter.from ? 0 : filter.days);
    const group = field("group", c.STATS_GROUP, [["hour", c.STATS_HOUR], [
        "day",
        c.STATS_DAY,
    ], ["week", c.STATS_WEEK]], filter.group);
    const start = field("start", c.STATS_FROM, null, filter.from);
    const end = field("end", c.STATS_TO, null, filter.to);
    const submit = node("button", "button", c.STATS_APPLY);
    form.append(submit);
    function dates() {
        const hide = days.value !== "0";
        start.closest("label").hidden =
            end.closest("label").hidden =
            submit
                .hidden =
                hide;
        start.required = end.required = !hide;
    }
    dates();
    function update() {
        const next = {
            chat: Number(chat.value),
            days: Number(days.value),
            group: group.value,
            from: start.value,
            to: end.value,
        };
        end.setCustomValidity(period(next) ? "" : c.INSIGHT_DATE_PAIR);
        if (form.reportValidity()) apply(next);
    }
    form.onsubmit = (event) => {
        event.preventDefault();
        update();
    };
    form.oninput = () => end.setCustomValidity("");
    days.onchange = () => {
        dates();
        if (days.value === "0") return;
        start.value = end.value = "";
        group.value = days.value === "1" ? "hour" : "day";
        update();
    };
    chat.onchange = group.onchange = update;
    return form;
}

function plot(series, group, events, c, lang, fmt) {
    const title = events ? c.STATS_ARCHIVE_TREND : c.STATS_MESSAGE_TREND;
    const total = events ? (row) => row.events : count;
    const max = Math.max(...series.map(total));
    if (!max) return block(title, node("p", "muted", c.EMPTY_STATS_TITLE));
    const graph = node(
        "div",
        "vault-columns" + (events ? " event-columns" : ""),
    );
    graph.tabIndex = 0;
    graph.setAttribute("role", "group");
    graph.setAttribute("aria-label", title);
    const output = node("output", "vault-plot-value");
    output.setAttribute("aria-live", "polite");
    const format = dateFormat(lang, group === "hour");
    const axis = node("div", "dashboard-axis");
    for (
        const i of new Set([
            0,
            Math.floor(series.length / 2),
            series.length - 1,
        ])
    ) {
        axis.append(node("span", "", format.format(series[i].time)));
    }
    const legend = node("div", "vault-legend");
    if (!events) {
        legend.append(
            node("span", "", c.INCOMING),
            node("span", "", c.OUTGOING),
        );
    }
    // Draw every interval at the same scale, including quiet days. A single
    // path per series also keeps a year of hourly data out of the DOM.
    const svg = (tag) =>
        document.createElementNS("http://www.w3.org/2000/svg", tag);
    const chart = svg("svg");
    chart.setAttribute("aria-hidden", "true");
    chart.setAttribute("preserveAspectRatio", "none");
    chart.setAttribute("viewBox", "0 0 " + series.length + " " + max);
    const width = Math.min(1, Math.max(0.55, series.length / 45));
    for (const key of events ? ["events"] : ["incoming", "outgoing"]) {
        const path = svg("path");
        path.setAttribute("class", key);
        path.setAttribute(
            "d",
            series.map((row, i) => {
                if (!row[key]) return "";
                const y = max - (key === "outgoing" ? row.incoming : 0);
                return "M" + (i + (1 - width) / 2) + " " + y + "v-" + row[key] +
                    "h" + width + "v" + row[key] + "Z";
            }).join(""),
        );
        chart.append(path);
    }
    const marker = node("span", "vault-selected-bar");
    graph.append(chart, marker);
    let selected = -1;
    function show(index) {
        index = Math.max(0, Math.min(index, series.length - 1));
        if (index === selected) return;
        selected = index;
        marker.style.left = 100 * (index + 0.5) / series.length + "%";
        marker.style.width = 100 / series.length + "%";
        const row = series[index];
        output.replaceChildren(
            node("span", "", format.format(row.time)),
            node("strong", "", fmt(total(row))),
        );
        if (!events) {
            legend.children[0].textContent = c.INCOMING + " " +
                fmt(row.incoming);
            legend.children[1].textContent = c.OUTGOING + " " +
                fmt(row.outgoing);
        }
    }
    const point = (event) => {
        const rect = graph.getBoundingClientRect();
        show(
            Math.floor(
                (event.clientX - rect.left) * series.length / rect.width,
            ),
        );
    };
    graph.onpointermove = graph.onpointerdown = graph.onclick = point;
    graph.onkeydown = (event) => {
        const next = {
            ArrowLeft: selected - 1,
            ArrowRight: selected + 1,
            Home: 0,
            End: series.length - 1,
        };
        if (!Object.hasOwn(next, event.key)) return;
        event.preventDefault();
        show(next[event.key]);
    };
    show(series.findLastIndex((row) => total(row) === max));
    return block(title, output, graph, axis, legend);
}

function calendar(rows, c, lang, fmt) {
    const scroll = node("div", "calendar-scroll"),
        layout = node("div", "calendar-layout");
    const labels = node("div", "calendar-weekdays"),
        grid = node("div", "calendar-grid");
    const months = node("div", "calendar-months"),
        output = node("output", "calendar-footer");
    const offset = (new Date(rows[0].time).getDay() + 6) % 7;
    const max = Math.max(1, ...rows.map(count));
    const format = dateFormat(lang);
    const month = new Intl.DateTimeFormat(lang, { month: "short" });
    layout.style.setProperty("--weeks", Math.ceil((offset + rows.length) / 7));
    for (const label of c.INSIGHT_WEEKDAYS) {
        labels.append(node("span", "", label));
    }
    for (let i = 0; i < offset; i++) grid.append(node("span"));
    let previous, active;
    const cells = rows.map((row, i) => {
        const date = new Date(row.time), week = Math.floor((offset + i) / 7);
        if (date.getMonth() !== previous && (i === 0 || week >= 2)) {
            previous = date.getMonth();
            const label = node("span", "", month.format(date));
            label.style.gridColumn = String(week + 1);
            months.append(label);
        }
        const cell = node(
            "button",
            "calendar-cell level-" + Math.ceil(4 * count(row) / max),
        );
        cell.type = "button";
        cell.title = format.format(row.time) + " · " + fmt(count(row));
        cell.setAttribute("aria-label", cell.title);
        cell.tabIndex = -1;
        cell.onclick = () => {
            if (active) {
                active.tabIndex = -1;
                active.setAttribute("aria-pressed", "false");
            }
            active = cell;
            cell.tabIndex = 0;
            cell.setAttribute("aria-pressed", "true");
            output.textContent = cell.title;
        };
        cell.onkeydown = (e) => {
            const delta = {
                ArrowUp: -1,
                ArrowDown: 1,
                ArrowRight: 7,
                ArrowLeft: -7,
            }[e.key];
            if (!delta) return;
            e.preventDefault();
            const next = cells[i + delta];
            next?.click();
            next?.focus();
        };
        grid.append(cell);
        return cell;
    });
    cells[rows.findLastIndex((row) => count(row) === max)]?.click();
    if (!active) cells[0].click();
    layout.append(months, labels, grid);
    scroll.append(layout);
    return block(c.STATS_CALENDAR, scroll, output);
}

function breakdown(rows, c, fmt) {
    const list = node("div", "bar-list");
    const max = Math.max(1, ...rows.map((row) => row[1]));
    for (const [label, value] of rows) {
        const row = node("div", "bar-row"),
            header = node("div", "bar-label"),
            bar = node("meter");
        header.append(node("span", "", label), node("strong", "", fmt(value)));
        bar.max = max;
        bar.value = value;
        bar.setAttribute("aria-label", label);
        row.append(header, bar);
        list.append(row);
    }
    if (!rows.length) list.textContent = c.STATS_NO_DATA;
    return list;
}

function details(report, c, fmt) {
    const { content: v, replies: r, current } = report;
    const grid = node("div", "insight-metrics");
    for (
        const [label, value] of [
            [c.INSIGHT_CHARACTERS, v.characters],
            [
                c.INSIGHT_MEAN_LENGTH,
                current.total ? Math.round(v.characters / current.total) : null,
            ],
            [c.INSIGHT_LONGEST, current.total ? v.longest : null],
            [c.INSIGHT_LINKS, v.links],
            [c.INSIGHT_REPLIES, v.replies],
        ]
    ) {
        const card = node("div", "panel insight-metric");
        card.append(
            node("small", "", label),
            node("strong", "", value == null ? "—" : fmt(value)),
        );
        grid.append(card);
    }
    const words = node("div", "word-cloud");
    for (
        const [word, n] of [...v.words].sort((a, b) => b[1] - a[1]).slice(0, 16)
    ) {
        const chip = node("span", "word-chip", word);
        chip.append(node("small", "", fmt(n)));
        words.append(chip);
    }
    if (!words.childElementCount) words.textContent = c.STATS_NO_DATA;
    const deleted = block(c.FREQUENT_WORDS_IN_DELETED_MESSAGES, words);
    if (v.partial) {
        deleted.append(node("p", "insight-note", c.VAULT_WORD_SAMPLE));
    }
    const delays = [
        c.DELAY_MINUTE,
        c.DELAY_HOUR,
        c.DELAY_DAY,
        c.DELAY_WEEK,
        c.DELAY_LONGER,
    ].map((label, i) => [label, v.delays[i]]);
    const media = [...v.media].map((
        [key, n],
    ) => [
        Object.hasOwn(c.ATTACHMENT_TYPES, key) ? c.ATTACHMENT_TYPES[key] : key,
        n,
    ]);
    const duration = (n) =>
        n == null
            ? "—"
            : n < 60
            ? fmt(n) + c.STATS_SECONDS
            : fmt(Math.round(n / 60)) + c.MINUTE_UNIT;
    const responses = node("dl", "record-details");
    for (
        const [label, data] of [[c.OUTGOING, r.outgoing], [
            c.INCOMING,
            r.incoming,
        ]]
    ) {
        const row = node("div");
        row.append(
            node("dt", "", label),
            node(
                "dd",
                "",
                duration(data.median) + " · P90 " + duration(data.p90) + "\n" +
                    c.STATS_REPLY_SAMPLE + " " + fmt(data.count),
            ),
        );
        responses.append(row);
    }
    return fold(
        c.STATS_EXTENDED,
        node("h3", "", c.STATS_CONTENT),
        grid,
        block(c.INSIGHT_MEDIA, breakdown(media, c, fmt)),
        block(c.TIME_BEFORE_DELETION, breakdown(delays, c, fmt)),
        deleted,
        block(
            c.INSIGHT_RESPONSE,
            node("p", "", c.MEDIAN_REPLY_TIME + " · " + duration(r.all.median)),
            responses,
            node("p", "insight-note", c.INSIGHT_RESPONSE_METHOD),
        ),
    );
}

export function dashboard(root, index, data, filter, apply, c, lang, note) {
    const report = metrics(index, filter, data.groups);
    if (!report) return;
    const { current, prior, series, chats } = report;
    const fmt =
        new Intl.NumberFormat(lang, { maximumFractionDigits: 1 }).format;
    const signed = new Intl.NumberFormat(lang, {
        signDisplay: "exceptZero",
        maximumFractionDigits: 1,
    }).format;
    const compare = (value, old) =>
        (old ? c.STATS_PREVIOUS_VALUE : c.STATS_PREVIOUS_VALUE.split(" (")[0])
            .replace("{{0}}", fmt(old)).replace(
                "{{1}}",
                signed(value - old),
            )
            .replace(
                "{{2}}",
                old ? signed((value - old) * 100 / old) + "%" : "—",
            );
    const names = new Map(
        [...chats].map((id) => [id, data.chats.get(id) || String(id)]),
    );
    if (!current.total && !current.events && !prior.total && !prior.events) {
        const blank = node("section", "view-state");
        blank.append(node("h2", "", c.EMPTY_STATS_TITLE), node("p", "", c.EMPTY_STATS_HELP));
        root.replaceChildren(controls(c, filter, names, apply, lang), node("p", "insight-note", note), blank);
        return;
    }
    const general = node("section", "statistics-section dashboard-section");
    general.dataset.statistics = "messages";
    function metric(label, n, before) {
        const card = node("div", "dashboard-metric");
        card.append(
            node("span", "", label),
            node("strong", "", fmt(n)),
            node("small", "", compare(n, before)),
        );
        return card;
    }
    const overview = node("div", "panel dashboard-overview");
    overview.append(
        metric(c.MESSAGES, current.total, prior.total),
        metric(c.INCOMING, current.incoming, prior.incoming),
        metric(c.OUTGOING, current.outgoing, prior.outgoing),
        metric(c.STATS_ACTIVE_CHATS, current.chats.size, prior.chats.size),
    );
    const list = node("ul", "dashboard-chats");
    for (
        const [id, row] of [...current.chats].sort((a, b) =>
            b[1].total - a[1].total
        ).slice(0, 30)
    ) {
        const li = node("li"), button = node("button"), label = node("span");
        button.type = "button";
        label.append(
            node("strong", "", names.get(id)),
            node(
                "small",
                "",
                c.INCOMING + " " + fmt(row.incoming) + " · " + c.OUTGOING +
                    " " + fmt(row.outgoing),
            ),
        );
        button.append(label, node("b", "", fmt(row.total)));
        button.onclick = () => {
            apply({ ...filter, chat: id });
            root.scrollIntoView({ block: "start" });
        };
        li.append(button);
        list.append(li);
    }
    if (!list.childElementCount) list.textContent = c.STATS_NO_DATA;
    general.append(
        node("h2", "", c.STATS_GENERAL),
        overview,
        plot(series, filter.group, false, c, lang, fmt),
        calendar(report.calendar, c, lang, fmt),
        block(c.STATS_CONVERSATIONS, list),
    );
    const archive = node("section", "statistics-section dashboard-section");
    archive.dataset.statistics = "archive";
    const totals = node("div", "panel dashboard-overview");
    totals.append(metric(c.STATS_ARCHIVE_TOTAL, current.events, prior.events));
    const kinds = node("ul", "dashboard-event-counts");
    for (const [key, title] of Object.entries(c.EVENT_NAMES)) {
        if (key === "attachment" || key === "disappearing") continue;
        const n = current.kinds.get(key) ?? 0;
        const li = node("li"), label = node("span");
        label.append(
            node("strong", "", key === "view_once" ? c.VAULT_SENSITIVE_MEDIA : title),
            node("small", "", compare(n, prior.kinds.get(key) ?? 0)),
        );
        li.append(label, node("b", "", fmt(n)));
        kinds.append(li);
    }
    archive.append(
        node("h2", "", c.STATS_ARCHIVE),
        totals,
        plot(series, filter.group, true, c, lang, fmt),
        block(c.INSIGHT_EVENTS, kinds),
    );
    root.replaceChildren(
        controls(c, filter, names, apply, lang),
        node("p", "insight-note", note),
        general,
        archive,
        details(report, c, fmt),
        fold(c.STATS_METHOD, node("p", "", c.VAULT_METRICS_METHOD)),
    );
}
