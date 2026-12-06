import { fill, messageCount } from "./texts.js";

export function statisticsRenderer(
  S,
  COPY,
  { e, fmt, icon, chatLabel, timezoneLabel },
) {
  function statCards() {
    const a = S.stats?.totals || {};
    const counts = S.stats?.insights.event_counts || [];
    const events = (kind) =>
      counts.find((item) => item.kind === kind)?.count || 0;
    return `<div class="stats-row">${
      [[COPY.MESSAGES, a.messages, "feed"], [
        COPY.EVENT_NAMES.deleted,
        events("deleted"),
        "trash",
      ], [
        COPY.EVENT_NAMES.edited,
        events("edited"),
        "edit",
      ], [COPY.FAVORITES, a.favorites, "star"]].map(([label, value, name]) =>
        `<div class="stat"><div class="stat-head">${e(label)}${
          icon(name)
        }</div><div class="stat-value">${fmt(value)}</div></div>`
      ).join("")
    }</div>`;
  }

  function statsDate(stamp) {
    const name = S.owner.timezone_name;
    const offset = name ? 0 : S.owner.utc_offset * 60;
    return new Intl.DateTimeFormat(S.lang, {
      day: "numeric",
      month: "long",
      timeZone: name || "UTC",
    }).format(new Date((stamp + offset) * 1000));
  }
  function activityDay(value) {
    return new Intl.DateTimeFormat(S.lang, {
      day: "numeric",
      month: "short",
      timeZone: "UTC",
    }).format(new Date(value + "T12:00:00Z"));
  }
  function activityChart() {
    const items = S.stats.activity || [];
    if (!items.length) return "";
    const max = Math.max(...items.map((v) => v.messages), 1);
    const points = items.map((v, i) =>
      `${25 + i * 550 / Math.max(1, items.length - 1)},${
        145 - v.messages / max * 125
      }`
    ).join(" ");
    return fill(
      COPY.ACTIVITYCHART_TEMPLATE,
      points,
      e(activityDay(items[0].day)),
      e(activityDay(items.at(-1).day)),
    );
  }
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

  const data = S.stats;
  const a = data.insights;
  const c = a.content;
  const section = (title, body) =>
    `<section class="statistics-section"><h2>${e(title)}</h2>${body}</section>`;
  const cards = (...panels) =>
    `<div class="analytics-grid">${panels.join("")}</div>`;
  const activitySeries = (items, size, key, label) =>
    items.length
      ? Array.from(
        { length: size },
        (_, index) => [
          label(index),
          items.find((item) => item[key] === index)?.messages || 0,
        ],
      )
      : [];

  const overview = section(
    COPY.STATS_OVERVIEW,
    (data.period
      ? `<p class="insight-note">${e(statsDate(data.period.start))} — ${
        e(statsDate(data.period.end - 1))
      }</p>`
      : "") +
      statCards() + statsMetrics([
        [COPY.INSIGHT_ACTIVE_DAYS, c.active_days],
        [COPY.INSIGHT_STREAK, a.longest_active_streak],
      ]) +
      `<p class="insight-note">${e(COPY.INSIGHT_COMPARISON)} · ${
        fmt(data.previous.messages)
      } → ${fmt(data.totals.messages)}</p>`,
  );
  const activity = section(
    COPY.STATS_ACTIVITY,
    cards(
      statsCard(
        COPY.DAILY_ACTIVITY,
        data.activity.length ? activityChart() : "",
      ),
      statsCard(COPY.ACTIVITY_HEATMAP, statsHeatmap(data.heatmap)),
      statsCard(
        COPY.INSIGHT_HOURS,
        statsBars(activitySeries(a.hourly, 24, "hour", (hour) => `${hour}:00`)),
      ),
      statsCard(
        COPY.INSIGHT_DAYS,
        statsBars(
          activitySeries(
            a.weekdays,
            7,
            "weekday",
            (day) => COPY.INSIGHT_WEEKDAYS[day],
          ),
        ),
      ),
    ),
  );
  const conversations = section(
    COPY.STATS_CONVERSATIONS,
    cards(
      statsCard(
        COPY.INSIGHT_CHATS,
        statsBars(
          a.top_chats.map((chat) => [
            chatLabel(chat.title, chat.username),
            chat.messages,
          ]),
        ),
      ),
      statsCard(
        COPY.STATS_MESSAGES_DIRECTION,
        statsBars(
          data.totals.messages
            ? [
              [
                COPY.INCOMING,
                data.totals.incoming ??
                  data.totals.messages - data.totals.outgoing,
              ],
              [COPY.OUTGOING, data.totals.outgoing],
            ]
            : [],
        ),
      ),
    ),
  );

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
  const events = a.event_counts.map((
    { kind, count },
  ) => [COPY.EVENT_NAMES[kind] || COPY.SERVICE_MESSAGE, count]);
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
      statsCard(COPY.INSIGHT_EVENTS, statsBars(events)),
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
              messageCount(S.lang, data.sampled_messages),
            ))
          }</p>`
          : ""
      }`,
    ),
  );

  return (
    overview + activity + conversations + contents + replies +
    `<details class="panel trigger-help stats-method"><summary>${
      e(COPY.STATS_METHOD)
    }</summary>
      <p>${e(COPY.INSIGHT_SCOPE)}</p><p>${
      e(COPY.INSIGHT_RESPONSE_METHOD)
    }</p></details>`
  );
}
