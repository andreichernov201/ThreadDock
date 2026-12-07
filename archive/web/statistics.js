import { fill, messageCount } from "./texts.js";

const sum = (slot, kind) => kind === "archive" ? slot[3] : slot[1] + slot[2];
const wallDate = (slot) =>
  new Date(slot.length === 10 ? slot + "T00:00:00Z" : slot + "Z");

function slotLabel(slot, group, lang) {
  const fields = { day: "numeric", month: "short", timeZone: "UTC" };
  if (group === "hour") {
    Object.assign(fields, { hour: "2-digit", minute: "2-digit" });
  }
  return new Intl.DateTimeFormat(lang, fields).format(wallDate(slot));
}

export function describeBucket(stats, kind, index, lang, COPY, fmt) {
  const slot = stats.series[index];
  if (!slot) return "";
  const label = slotLabel(slot[0], stats.group, lang);
  if (kind === "archive") return `${label} · ${fmt(slot[3])}`;
  return `${label} · ${COPY.INCOMING} ${fmt(slot[1])} · ${COPY.OUTGOING} ${
    fmt(slot[2])
  }`;
}

export function statisticsRenderer(
  stats,
  lang,
  COPY,
  { e, fmt, chatLabel, timezone, statePanel },
) {
  const signed = new Intl.NumberFormat(lang, {
    signDisplay: "exceptZero",
    maximumFractionDigits: 1,
  });
  const percent = new Intl.NumberFormat(lang, {
    style: "percent",
    signDisplay: "exceptZero",
    maximumFractionDigits: 1,
  });
  const comparison = (current, previous) =>
    fill(
      COPY.STATS_PREVIOUS_VALUE,
      fmt(previous),
      signed.format(current - previous),
      previous ? percent.format((current - previous) / previous) : "—",
    );
  const metric = (label, current, previous) =>
    `<div class="dashboard-metric"><span>${e(label)}</span><strong>${
      fmt(current)
    }</strong>
      <small>${e(comparison(current, previous))}</small></div>`;
  const panel = (title, body, className = "") =>
    `<section class="panel dashboard-panel ${className}"><h3>${
      e(title)
    }</h3>${body}</section>`;
  const values = stats.messages;
  const plot = (kind, title) => {
    const points = stats.series.map((slot) => sum(slot, kind));
    if (!points.some(Boolean)) {
      return panel(
        title,
        statePanel(
          "empty-stats",
          COPY.EMPTY_STATS_TITLE,
          COPY.EMPTY_STATS_HELP,
          `<button class="button" type="button" data-action="stats-filters">${
            e(COPY.FILTERS)
          }</button>`,
        ),
      );
    }
    const peak = points.reduce(
      (top, value, index) => value > points[top] ? index : top,
      0,
    );
    const line = points.map((value, i) =>
      `${(8 + i * 584 / Math.max(1, points.length - 1)).toFixed(1)},${
        (122 - value * 100 / points[peak]).toFixed(1)
      }`
    ).join(" ");
    const peakDate = slotLabel(stats.series[peak][0], stats.group, lang);
    const description = e(describeBucket(stats, kind, peak, lang, COPY, fmt));
    return panel(
      title,
      `<p class="dashboard-peak">${
        e(fill(COPY.STATS_PEAK, peakDate, fmt(points[peak])))
      }</p>
        <svg class="dashboard-plot" viewBox="0 0 600 130" preserveAspectRatio="none" aria-hidden="true">
          <path d="M8 22H592M8 72H592M8 122H592" class="chart-grid"/>
          ${
        points.length === 1
          ? '<circle cx="8" cy="22" r="4" class="dashboard-dot"/>'
          : `<polyline points="${line}" class="chart-line"/>`
      }
        </svg>
        <div class="dashboard-axis"><span>${
        e(slotLabel(stats.series[0][0], stats.group, lang))
      }</span>
          <span>${
        e(slotLabel(stats.series.at(-1)[0], stats.group, lang))
      }</span></div>
        <label class="plot-control"><span class="sr-only">${
        e(COPY.STATS_INSPECT_PERIOD)
      }</span>
          <input type="range" min="0" max="${
        points.length - 1
      }" value="${peak}" data-chart="${kind}" aria-valuetext="${description}" ${
        points.length < 2 ? "disabled" : ""
      }>
          <output>${description}</output></label>`,
      `dashboard-chart dashboard-${kind}`,
    );
  };
  const calendar = () => {
    const first = wallDate(stats.period.first_day);
    const last = wallDate(stats.period.last_day);
    const leading = (first.getUTCDay() + 6) % 7;
    const cells = Array.from({ length: leading }, () => "<span></span>");
    const months = [];
    const dayLabel = new Intl.DateTimeFormat(lang, {
      day: "numeric",
      month: "long",
      timeZone: "UTC",
    });
    const monthLabel = new Intl.DateTimeFormat(lang, {
      month: "short",
      timeZone: "UTC",
    });
    const max = Math.max(1, ...Object.values(stats.calendar));
    let month = -1;
    for (let date = first.getTime(); date <= last.getTime(); date += 86400000) {
      const current = new Date(date);
      const day = current.toISOString().slice(0, 10);
      const count = stats.calendar[day] || 0;
      const description = fill(
        COPY.STATS_CALENDAR_DAY,
        dayLabel.format(current),
        messageCount(lang, count),
      );
      const week = Math.floor(cells.length / 7) + 1;
      if (
        month !== current.getUTCMonth() &&
        !months.some((item) => item.week === week)
      ) {
        months.push({ week, name: monthLabel.format(current) });
        month = current.getUTCMonth();
      }
      cells.push(
        `<button class="calendar-cell level-${
          Math.ceil(count / max * 4)
        }" type="button"
        data-action="calendar-day" data-description="${
          e(description)
        }" aria-label="${e(description)}" title="${e(description)}"
        tabindex="${
          date === first.getTime() ? "0" : "-1"
        }" aria-pressed="false"></button>`,
      );
    }
    const weeks = Math.ceil(cells.length / 7);
    return panel(
      COPY.STATS_CALENDAR,
      `<div class="calendar-scroll"><div class="calendar-layout" style="--weeks:${weeks}">
        <div class="calendar-months">${
        months.map(({ week, name }) =>
          `<span style="grid-column:${week}">${e(name)}</span>`
        ).join("")
      }</div>
        <div class="calendar-weekdays">${
        COPY.INSIGHT_WEEKDAYS.map((day) => `<span>${e(day)}</span>`).join("")
      }</div>
        <div class="calendar-grid">${cells.join("")}</div>
      </div></div><div class="calendar-footer"><output aria-live="polite">${
        e(timezone)
      }</output>
        <div class="calendar-scale" aria-hidden="true">${
        [0, 1, 2, 3, 4].map((level) =>
          `<i class="calendar-cell level-${level}"></i>`
        ).join("")
      }</div></div>`,
      "dashboard-calendar",
    );
  };
  const chats = stats.chats.length
    ? `<ul class="dashboard-chats">${
      stats.chats.map((chat) =>
        `<li><button type="button" data-action="stats-chat" data-id="${chat.chat_id}">
        <span><strong>${
          e(chatLabel(chat.title, chat.username))
        }</strong><small>${e(COPY.INCOMING)} ${fmt(chat.incoming)} ·
        ${e(COPY.OUTGOING)} ${fmt(chat.outgoing)}</small></span><b>${
          fmt(chat.total)
        }</b></button></li>`
      ).join("")
    }</ul>${
      values.current.chats > stats.chats.length
        ? `<p class="muted">${e(COPY.STATS_MORE_CHATS)}</p>`
        : ""
    }`
    : `<p class="muted">${e(COPY.STATS_NO_DATA)}</p>`;
  const archiveRows = stats.archive.counts.map(({ kind, current, previous }) =>
    `<li><span><strong>${e(COPY.EVENT_NAMES[kind])}</strong><small>${
      e(comparison(current, previous))
    }</small></span>
      <b>${fmt(current)}</b></li>`
  ).join("");
  return `<section class="statistics-section dashboard-section" data-statistics="messages"><h2>${
    e(COPY.STATS_GENERAL)
  }</h2>
    <div class="panel dashboard-overview">${
    [
      [COPY.MESSAGES, "total"],
      [COPY.INCOMING, "incoming"],
      [COPY.OUTGOING, "outgoing"],
      [COPY.STATS_ACTIVE_CHATS, "chats"],
    ].map(([label, key]) =>
      metric(label, values.current[key], values.previous[key])
    ).join("")
  }</div>
    ${plot("messages", COPY.STATS_MESSAGE_TREND)}
    ${calendar()}
    ${panel(COPY.STATS_CONVERSATIONS, chats)}
  </section><section class="statistics-section dashboard-section" data-statistics="archive"><h2>${
    e(COPY.STATS_ARCHIVE)
  }</h2>
    <div class="panel dashboard-overview">${
    metric(
      COPY.STATS_ARCHIVE_TOTAL,
      stats.archive.total,
      stats.archive.previous_total,
    )
  }</div>
    ${plot("archive", COPY.STATS_ARCHIVE_TREND)}
    ${
    panel(
      COPY.INSIGHT_EVENTS,
      `<ul class="dashboard-event-counts">${archiveRows}</ul>`,
    )
  }
  </section>
  <details class="panel trigger-help stats-details"><summary>${
    e(COPY.STATS_EXTENDED)
  }</summary><div data-stat-details></div></details>
  <details class="panel trigger-help stats-method"><summary>${
    e(COPY.STATS_METHOD)
  }</summary><p>${e(COPY.INSIGHT_SCOPE)}</p></details>`;
}

export function statisticsDetails(stats, lang, COPY, { e, fmt }) {
  function statsCard(title, body) {
    return `<section class="panel"><div class="panel-header"><h3>${
      e(title)
    }</h3></div>
    <div class="chart-wrap">${
      body || `<p class="muted">${e(COPY.STATS_NO_DATA)}</p>`
    }</div></section>`;
  }

  function statsBars(rows) {
    if (!rows.length) return "";
    const max = Math.max(1, ...rows.map(([, value]) => value));
    return `<div class="bar-list">${
      rows.map(([name, value]) =>
        `<div class="bar-row"><div class="bar-label"><span>${
          e(name)
        }</span><strong>${fmt(value)}</strong></div>
      <meter min="0" max="${max}" value="${value}"></meter></div>`
      ).join("")
    }</div>`;
  }

  function statsMetrics(rows) {
    return `<div class="insight-metrics">${
      rows.map(([name, value]) =>
        `<div class="panel insight-metric"><small>${e(name)}</small><strong>${
          value == null ? "—" : fmt(value)
        }</strong></div>`
      ).join("")
    }</div>`;
  }

  function statsHeatmap(heat) {
    const max = Math.max(...heat.flat(), 0);
    if (!max) return "";
    const days = COPY.INSIGHT_WEEKDAYS;
    const hours = Array.from(
      { length: 24 },
      (_, hour) =>
        `<span class="heat-day">${hour % 3 === 0 ? hour : ""}</span>`,
    ).join("");
    const cells = heat.map((row, weekday) =>
      `<span class="heat-day">${days[weekday]}</span>${
        row.map((count, hour) =>
          `<span class="heat-cell l${Math.ceil(count / max * 5)}"
        title="${e(days[weekday])} ${hour}:00 · ${fmt(count)}"></span>`
        ).join("")
      }`
    ).join("");
    return `<div class="heatmap"><span></span>${hours}${cells}</div>
    <p class="chart-note">${e(timezoneLabel(S.owner))}</p>`;
  }

  function statsDuration(value) {
    if (value == null) return "—";
    return value < 60
      ? fmt(Math.round(value)) + COPY.STATS_SECONDS
      : fmt(Math.round(value / 60)) + COPY.MINUTE_UNIT;
  }

  const data = stats, a = data.insights, c = a.content;
  const section = (title, body) =>
    `<section class="statistics-section"><h2>${e(title)}</h2>${body}</section>`;
  const cards = (...panels) =>
    `<div class="analytics-grid">${panels.join("")}</div>`;
  const limits = [
    COPY.DELAY_MINUTE,
    COPY.DELAY_HOUR,
    COPY.DELAY_DAY,
    COPY.DELAY_WEEK,
    COPY.DELAY_LONGER,
  ];
  const words = data.frequent_deleted_words.map(({ word, count }) =>
    `<span class="word-chip">${e(word)}<small>${fmt(count)}</small></span>`
  ).join("");
  const contents = section(
    COPY.STATS_CONTENT,
    statsMetrics([
      [COPY.INSIGHT_CHARACTERS, c.characters],
      [
        COPY.INSIGHT_MEAN_LENGTH,
        data.totals.messages ? Math.round(c.mean_characters) : null,
      ],
      [
        COPY.INSIGHT_LONGEST,
        data.totals.messages ? c.longest_characters : null,
      ],
      [COPY.INSIGHT_LINKS, c.messages_with_links],
      [COPY.INSIGHT_REPLIES, c.replies],
    ]) + cards(
      statsCard(
        COPY.INSIGHT_MEDIA,
        statsBars(
          a.media_types.map((
            { kind, files },
          ) => [COPY.INSIGHT_MEDIA_NAMES[kind] || kind, files]),
        ),
      ),
      statsCard(
        COPY.TIME_BEFORE_DELETION,
        statsBars(
          data.deletion_delays.some(Boolean)
            ? limits.map((name, index) => [name, data.deletion_delays[index]])
            : [],
        ),
      ),
      statsCard(
        COPY.FREQUENT_WORDS_IN_DELETED_MESSAGES,
        words ? `<div class="word-cloud">${words}</div>` : "",
      ),
    ),
  );

  const replyRows = [["outgoing", COPY.OUTGOING], ["incoming", COPY.INCOMING]]
    .map(([key, title]) => {
      const row = a.responses[key];
      return `<div><dt>${e(title)}</dt><dd>${
        statsDuration(row.median_seconds)
      } · P90 ${statsDuration(row.p90_seconds)}
      <br><small>${e(COPY.STATS_REPLY_SAMPLE)} · ${
        fmt(row.count)
      }</small></dd></div>`;
    }).join("");
  const replies = section(
    COPY.STATS_REPLIES,
    statsCard(
      COPY.INSIGHT_RESPONSE,
      `<p>${e(COPY.MEDIAN_REPLY_TIME)} · <strong>${
        statsDuration(data.reply_median_seconds)
      }</strong></p>
    <p>${e(COPY.STATS_REPLY_SAMPLE)} · ${fmt(data.reply_sample)}</p>
    <dl class="record-details">${replyRows}</dl>
    ${
        data.sample_is_partial
          ? `<p class="insight-note">${
            e(fill(
              COPY.STATS_SAMPLE,
              messageCount(lang, data.sampled_messages),
            ))
          }</p>`
          : ""
      }`,
    ),
  );

  return contents + replies;
}
