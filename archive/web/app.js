import { catalogs, fill, messageCount, normalizeLanguage } from "./texts.js";

const tg = window.Telegram?.WebApp;

const icons = {
  filter: '<path d="M3 4h18l-7 8v7l-4-2v-5z"/>',
  feed:
    '<path d="M5 4h14l3 10v5a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-5z"/><path d="M2 14h6l2 3h4l2-3h6"/>',
  chats:
    '<path d="M21 11.5a8.4 8.4 0 0 1-.9 3.8A8.5 8.5 0 0 1 12.5 20a8.4 8.4 0 0 1-3.8-.9L3 21l1.9-5.7a8.4 8.4 0 0 1-.9-3.8A8.5 8.5 0 0 1 8.7 3.9a8.4 8.4 0 0 1 3.8-.9h.5a8.5 8.5 0 0 1 8 8v.5z"/>',
  gallery:
    '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8" cy="8" r="1.5"/><path d="m21 15-6-6L3 21"/>',
  stats: '<path d="M4 20h16M7 16V9M12 16V4M17 16v-5"/>',
  settings:
    '<path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="3"/><circle cx="15" cy="17" r="3"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  edit: '<path d="m16 3 5 5L9 20H4v-5zM13 6l5 5"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  trash: '<path d="M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7"/>',
  star:
    '<path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.6l6.2-.9z"/>',
  lock:
    '<rect x="5" y="10" width="14" height="11" rx="3"/><path d="M8 10V7a4 4 0 0 1 8 0v3M12 14v3"/>',
  download: '<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/>',
  arrow: '<path d="m9 5 7 7-7 7"/>',
  back: '<path d="m14 5-7 7 7 7"/>',
  close: '<path d="m6 6 12 12M6 18 18 6"/>',
  send: '<path d="m22 2-7 20-4-9-9-4zM22 2 11 13"/>',
  bell: '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4"/>',
  file:
    '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6M8 13h8M8 17h5"/>',
  audio:
    '<path d="M9 18V5l12-2v13M9 5l12-2"/><ellipse cx="6" cy="18" rx="3" ry="3"/><ellipse cx="18" cy="16" rx="3" ry="3"/>',
  video:
    '<rect x="3" y="5" width="14" height="14" rx="3"/><path d="m17 10 5-3v10l-5-3"/>',
  shield: '<path d="m12 2 9 4v6c0 5-9 10-9 10S3 17 3 12V6zM8 12l3 3 5-6"/>',
  key: '<circle cx="8" cy="15" r="5"/><path d="m12 11 9-9m-3 3 3 3m-6 0 3 3"/>',
  more:
    '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
};
const icon = (name) =>
  `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">${
    icons[name] || icons.file
  }</svg>`;
const eventGlyph = {
  deleted: "trash",
  edited: "edit",
  view_once: "lock",
  disappearing: "clock",
  attachment: "file",
  profile: "settings",
};
const e = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[c]),
  );
let COPY;
const S = {
  view: "feed",
  chat: 0,
  mode: "all",
  query: "",
  items: [],
  cursor: null,
  cursorBefore: null,
  chats: [],
  stats: null,
  meta: null,
  owner: null,
  lang: "ru",
  locked: false,
  token: "",
  csrf: "",
  user: null,
  urls: new Map(),
  lastActivity: Date.now(),
  activityPing: 0,
  busy: false,
  newEvents: 0,
  epoch: 0,
  statsDays: "30",
  statsStart: "",
  statsEnd: "",
  showSearch: false,
  showChatFilter: false,
  counts: {},
};
function setLanguage(language) {
  const locale = normalizeLanguage(language);
  if (COPY && locale !== S.lang) clearToast();
  S.lang = locale;
  COPY = catalogs[S.lang];
  document.documentElement.lang = S.lang;
  document.title = COPY.PAGE_TITLE;
  showTaskProgress();
}
const fmt = (number) =>
  new Intl.NumberFormat(S.lang === "en" ? "en-US" : "ru-RU").format(
    number || 0,
  );
const time = (stamp, full = false) =>
  stamp
    ? new Intl.DateTimeFormat(
      S.lang === "en" ? "en-GB" : "ru-RU",
      full
        ? { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }
        : { hour: "2-digit", minute: "2-digit" },
    ).format(new Date(stamp * 1000))
    : "";
const date = (stamp) =>
  new Intl.DateTimeFormat(S.lang === "en" ? "en-GB" : "ru-RU", {
    day: "numeric",
    month: "long",
  }).format(new Date(stamp * 1000));
const chatLabel = (title, username) =>
  username ? `${title} · @${username}` : title;
const initials = (name) =>
  String(name || "?").trim().split(/\s+/).slice(0, 2).map((word) => word[0])
    .join("").toUpperCase();
const size = (bytes) => {
  const large = bytes >= 1e6;
  return new Intl.NumberFormat(S.lang, {
    style: "unit",
    unit: large ? "megabyte" : "kilobyte",
    unitDisplay: "short",
    maximumFractionDigits: large ? 1 : 0,
  }).format(large ? bytes / 1e6 : Math.ceil(bytes / 1000));
};
const root = document.querySelector("#app");
const modal = document.querySelector("#modal");
let toastTimer, searchTimer;

class UserError extends Error {
  constructor(message, supportCode = "") {
    super(message);
    this.supportCode = supportCode;
  }
}

function apiError(response, payload) {
  const keys = {
    authentication: "SIGN_IN_AGAIN",
    401: "SIGN_IN_AGAIN",
    403: "ACCESS_DENIED",
    404: "ITEM_NOT_FOUND",
    429: "TRY_LATER",
    locked: "YOUR_ARCHIVE_IS_LOCKED",
    not_found: "ITEM_NOT_FOUND",
    internal: "ACTION_FAILED",
    pin_incorrect: "PIN_INCORRECT",
    biometric_invalid: "BIOMETRIC_FAILED",
    pin_length: "PIN_LENGTH",
    protected_media: "PROTECTED_FILE",
    remote_media: "REMOTE_MEDIA",
    ephemeral_copy_missing: "EPHEMERAL_COPY_MISSING",
    invalid_query: "INVALID_DETAILS",
    invalid_body: "INVALID_DETAILS",
    confirmation_required: "ACTION_FAILED",
    consent_required: "CONSENT_REQUIRED",
    export_format: "INVALID_DETAILS",
    retry_confirmation: "CHECK_TELEGRAM_FIRST",
    retry_stale: "CHECK_TELEGRAM_FIRST",
    vault_not_private: "VAULT_NOT_PRIVATE",
    vault_requirements: "VAULT_REQUIREMENTS",
    invalid_details: "INVALID_DETAILS",
    timezone_invalid: "TIMEZONE_INVALID",
    invalid_request: "INVALID_DETAILS",
  };
  const key = Object.hasOwn(keys, payload.message_key)
    ? keys[payload.message_key]
    : Object.hasOwn(keys, payload.code)
    ? keys[payload.code]
    : undefined;
  const operation = payload.operation_id ||
    response.headers.get("X-Operation-Id") || "";
  const supportCode = /^[a-f0-9]{32}$/.test(operation) ? operation : "";
  return new UserError(
    Object.hasOwn(COPY, key) ? COPY[key] : COPY.ACTION_FAILED,
    supportCode,
  );
}

class Client {
  async request(path, options = {}) {
    const epoch = S.epoch;
    const headers = {
      Authorization: `Bearer ${S.token}`,
      "X-CSRF-Token": S.csrf,
      "Accept-Language": S.lang,
      ...options.headers,
    };
    let body = options.body;
    if (body && !(body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    const response = await fetch(path, {
      method: options.method || "GET",
      headers,
      body,
      credentials: "omit",
      cache: "no-store",
      signal: options.signal,
    });
    const data = await response.json().catch(() => null);
    if (epoch !== S.epoch) {
      throw new DOMException("Stale response", "AbortError");
    }
    if (!response.ok) {
      if (response.status === 423) showLock();
      if (response.status === 401) {
        S.token = "";
        S.csrf = "";
        clearPrivate();
        showLogin();
      }
      throw apiError(response, data || {});
    }
    if (!data) throw new UserError(COPY.ACTION_FAILED);
    return data;
  }
  async blob(media) {
    const epoch = S.epoch;
    const response = await fetch(`/api/media/${media.id}/file`, {
      headers: { Authorization: `Bearer ${S.token}` },
      cache: "no-store",
      credentials: "omit",
    });
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      if (epoch !== S.epoch) {
        throw new DOMException("Stale response", "AbortError");
      }
      if (response.status === 423) showLock();
      if (response.status === 401) {
        S.token = "";
        S.csrf = "";
        clearPrivate();
        showLogin();
      }
      throw apiError(response, result);
    }
    const blob = await response.blob();
    if (epoch !== S.epoch) {
      throw new DOMException("Stale response", "AbortError");
    }
    return blob;
  }
}
const api = new Client();
function clearToast() {
  clearTimeout(toastTimer);
  for (const selector of ["#toast", "#modal-toast"]) {
    const box = document.querySelector(selector);
    box.textContent = "";
    box.title = "";
    box.classList.remove("show");
  }
}

function toast(text, supportCode = "") {
  clearToast();
  const box = document.querySelector(modal.open ? "#modal-toast" : "#toast");
  box.textContent = text;
  box.title = supportCode ? fill(COPY.OPERATION_ID, supportCode) : "";
  box.classList.add("show");
  toastTimer = setTimeout(clearToast, 4000);
}

function telegramColors() {
  tg?.setHeaderColor?.("#151517");
  tg?.setBackgroundColor?.("#151517");
}
function clearPrivate() {
  S.epoch++;
  taskActions.clear();
  showTaskProgress();
  clearToast();
  for (const url of S.urls.values()) URL.revokeObjectURL(url);
  S.urls.clear();
  S.items = [];
  S.chats = [];
  S.stats = null;
  S.openMessage = null;
  S.owner = null;
  S.meta = null;
  if (modal.open) modal.close();
  document.querySelector("#modal-content").textContent = "";
}
function showLogin(
  message = COPY.OPEN_THIS_APP_USING_THE_BUTTON_IN_THREADDOCK,
) {
  root.innerHTML =
    `<div class="boot"><div class="lock-card panel"><div class="brand-symbol">t<span>·</span></div><h1>ThreadDock</h1><p>${
      e(message)
    }</p></div></div>`;
}
function showLock() {
  S.locked = true;
  clearPrivate();
  root.innerHTML =
    `<div class="boot"><form id="unlock-form" class="lock-card panel"><div class="empty-icon">${
      icon("lock")
    }</div><h1>${e(COPY.YOUR_ARCHIVE_IS_LOCKED)}</h1><p class="subtitle">${
      e(COPY.ENTER_YOUR_PIN_TO_CONTINUE)
    }</p><div class="field"><label for="unlock-pin">PIN</label><input id="unlock-pin" name="pin" type="password" inputmode="numeric" autocomplete="off" pattern="[0-9]{6,12}" minlength="6" maxlength="12" required></div><button class="button primary" type="submit">${
      e(COPY.UNLOCK)
    }</button>${
      tg?.BiometricManager
        ? `<button type="button" class="button subtle" data-action="unlock-bio">${
          e(COPY.USE_BIOMETRICS)
        }</button>`
        : ""
    }</form></div>`;
}
function showActivation() {
  tg?.BackButton?.hide();
  root.innerHTML =
    `<div class="boot"><form id="activate-archive" class="activation">
    <div class="activation-brand">${icon("feed")}<span>ThreadDock</span></div>
    <h1>${e(COPY.CONNECT_YOUR_HISTORY)}</h1>
    <p>${e(COPY.ENABLE_DESCRIPTION)}</p>
    <button class="button primary" type="submit">${
      e(COPY.ENABLE_ARCHIVE)
    }</button>
    <p class="activation-error" role="alert" hidden></p>
  </form></div>`;
}
async function bootstrap() {
  S.meta = await api.request("/api/session");
  if (S.meta.locked) {
    showLock();
    return;
  }
  S.locked = false;
  S.owner = S.meta.owner;
  setLanguage(S.owner.language);
  if (!S.owner.enabled) {
    showActivation();
    return;
  }
  const epoch = S.epoch;
  await syncTimezone();
  if (epoch !== S.epoch) return;
  S.lastActivity = Date.now();
  const chats = await api.request(
    S.chat ? `/api/chats?chat=${S.chat}` : "/api/chats",
  );
  S.chats = chats.items;
  S.chat = chats.selected_chat ?? S.chat;
  await load(false);
  if (S.pendingMessage) {
    const id = S.pendingMessage;
    S.pendingMessage = 0;
    await openMessage(id).catch(fail);
  }
}
async function boot() {
  setLanguage(tg?.initDataUnsafe?.user?.language_code || navigator.language);
  telegramColors();
  tg?.ready();
  tg?.expand();
  if (!tg?.initData) {
    showLogin();
    return;
  }
  try {
    const auth = await api.request("/api/auth", {
      method: "POST",
      body: { init_data: tg?.initData || "" },
    });
    S.token = auth.token;
    S.csrf = auth.csrf;
    S.user = auth.user;
    setLanguage(auth.language || S.lang);
    S.locked = auth.locked;
    const initial = Number(new URLSearchParams(location.search).get("chat"));
    if (Number.isSafeInteger(initial) && initial > 0) {
      S.chat = initial;
      S.view = "feed";
    }
    const focused = Number(new URLSearchParams(location.search).get("message"));
    S.pendingMessage = Number.isSafeInteger(focused) && focused > 0
      ? focused
      : 0;
    await bootstrap();
  } catch (error) {
    showLogin(error instanceof UserError ? error.message : COPY.ACTION_FAILED);
  }
}
function navButtons() {
  return [["feed", COPY.ACTIVITY], [
    "gallery",
    COPY.MEDIA,
  ], [
    "stats",
    COPY.STATISTICS,
  ], ["settings", COPY.SETTINGS]].map(([key, label]) =>
    `<button data-action="nav" data-view="${key}" class="${
      S.view === key ? "active" : ""
    }">${icon(key)}<span>${e(label)}</span></button>`
  ).join("");
}
function shell(content) {
  if (S.locked || !S.owner) return;
  const title = {
    feed: COPY.ACTIVITY,
    chats: COPY.ARCHIVE,
    gallery: COPY.MEDIA,
    stats: COPY.STATISTICS,
    settings: COPY.SETTINGS,
  }[S.view] || COPY.ARCHIVE;
  root.innerHTML = `<div class="shell"><aside class="sidebar">
    <div class="brand">${icon("feed")}<span>ThreadDock</span></div>
    <nav class="nav">${navButtons()}</nav>
    <button class="side-lock text-button" data-action="lock">${icon("lock")}${
    e(COPY.LOCK_APP)
  }</button>
    </aside><main class="main">
    <header class="topbar"><h1>${e(title)}</h1><div class="top-actions">${
    S.view === "feed"
      ? `<button class="icon-button round ${
        S.showChatFilter ? "on" : ""
      }" data-action="feed-filters" aria-label="${
        e(COPY.FILTERS)
      }" aria-expanded="${S.showChatFilter}">${
        icon("filter")
      }</button><button class="icon-button round ${
        S.showSearch ? "on" : ""
      }" data-action="feed-search" aria-label="${
        e(COPY.SEARCH)
      }" aria-expanded="${S.showSearch}">${icon("search")}</button>`
      : `<button class="icon-button" data-action="refresh" aria-label="${
        e(COPY.REFRESH)
      }">${
        icon("feed")
      }</button><button class="icon-button" data-action="export" aria-label="${
        e(COPY.EXPORT)
      }">${icon("download")}</button>`
  }</div></header>
    ${S.view !== "settings" ? statusBanner() : ""}${content}</main>
    <nav class="bottom-nav">${navButtons()}</nav></div>`;
  const sentinel = document.querySelector("#more-sentinel");
  if (sentinel && S.cursor) {
    new IntersectionObserver((entries, observer) => {
      if (entries.some((entry) => entry.isIntersecting) && !S.busy) {
        observer.disconnect();
        load(true).catch(fail);
      }
    }, { rootMargin: "100px" }).observe(sentinel);
  }
  if (tg?.BackButton) S.chat ? tg.BackButton.show() : tg.BackButton.hide();
  if (S.view === "gallery") loadThumbnails();
}
function statusBanner() {
  if (!S.owner.paused) return "";
  return `<div class="connection-banner">${icon("shield")}<div><strong>${
    e(COPY.ARCHIVE_PAUSED)
  }</strong><p>${
    e(COPY.PAUSED_DESCRIPTION)
  }</p></div><button class="button primary" data-action="nav" data-view="settings">${
    e(COPY.SET_UP)
  }</button></div>`;
}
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

function filterBar() {
  const labels = [
    ["all", COPY.ALL_EVENTS],
    ...Object.keys(eventGlyph).map((kind) => [kind, COPY.EVENT_NAMES[kind]]),
    ["favorites", COPY.FAVORITES],
  ];
  return `<div class="filters">${
    labels.map(([key, label]) =>
      `<button class="filter ${
        S.mode === key ? "active" : ""
      }" data-action="filter" data-mode="${key}">${e(label)}${
        S.counts[key] ? `<span>${fmt(S.counts[key])}</span>` : ""
      }</button>`
    ).join("")
  }</div>
  <div class="archive-search" ${
    !S.showSearch && !S.showChatFilter && !S.chat ? "hidden" : ""
  }>
    <div class="search-wrap search-global" ${!S.showSearch ? "hidden" : ""}>${
    icon("search")
  }<input id="global-search" value="${e(S.query)}" placeholder="${
    e(COPY.SEARCH_YOUR_ARCHIVE)
  }" aria-label="${e(COPY.SEARCH_YOUR_ARCHIVE)}"></div>
    <select id="archive-chat" ${
    !S.showChatFilter && !S.chat ? "hidden" : ""
  } aria-label="${e(COPY.CONVERSATION)}"><option value="0">${
    e(COPY.ALL_CHATS)
  }</option>${
    S.chats.map((chat) =>
      `<option value="${chat.id}" ${S.chat === chat.id ? "selected" : ""}>${
        e(chatLabel(chat.title, chat.username))
      }</option>`
    ).join("")
  }</select>
    ${
    S.chat
      ? `<button class="icon-button" data-action="chat-settings" aria-label="${
        e(COPY.SETTINGS)
      }">${icon("settings")}</button>`
      : ""
  }
  </div>`;
}
function empty(
  title = COPY.NOTHING_HERE_YET,
  description =
    COPY.EVENTS_APPEAR_AFTER_THE_BOT_RECEIVES_MESSAGES_FROM_CONNECTED_CHATS,
) {
  return `<div class="empty"><div class="empty-icon">${icon("feed")}</div><h2>${
    e(title)
  }</h2><p>${e(description)}</p></div>`;
}
function more() {
  return S.cursor
    ? `<div class="load-more" id="more-sentinel"><button class="button subtle" data-action="more">${
      e(COPY.LOAD_MORE)
    }</button></div>`
    : "";
}
function eventFeed() {
  let last = "", opened = false;
  const result = S.items.map((item) => {
    const stamp = item.occurred_at || item.sent_at, d = date(stamp);
    let divider = "";
    if (d !== last) {
      const label = d === date(Date.now() / 1000)
        ? COPY.TODAY
        : d === date(Date.now() / 1000 - 86400)
        ? COPY.YESTERDAY
        : d;
      divider = `${opened ? "</div>" : ""}<div class="day-divider">${
        e(label)
      }</div><div class="feed-day">`;
      opened = true;
      last = d;
    }
    const kind = S.query ? "search" : item.category || item.kind;
    const label = kind === "search"
      ? COPY.SEARCH_RESULTS
      : COPY.EVENT_NAMES[kind] || COPY.SERVICE_MESSAGE;
    const glyph = eventGlyph[kind] || "chats";
    const chat = S.chats.find((c) => c.id === item.chat_id);
    const name = chatLabel(
      item.chat_title || chat?.title || COPY.CONVERSATION,
      item.username ?? chat?.username,
    );
    const message = item.message_id || kind === "search";
    const id = message ? (item.message_id || item.id) : item.chat_id;
    const body =
      [item.match_text, item.match_filenames].filter(Boolean).join(" · ") ||
      item.body ||
      (item.kind === "unknown_deleted"
        ? COPY.UNKNOWN_MESSAGE
        : kind === "profile"
        ? COPY.PROFILE_UPDATE
        : COPY.SERVICE_MESSAGE);
    return `${divider}<div class="event-entry"><button class="event-row" data-action="${
      message ? "message" : "chat"
    }" data-id="${id}" data-category="${e(item.category || "")}" aria-label="${
      e(name)
    }: ${e(label)}">
      <span class="event-avatar avatar c${(item.chat_id || 0) % 5}">${
      e(initials(name))
    }<span class="event-mark ${e(kind)}" title="${e(label)}">${
      icon(glyph)
    }</span></span>
      <span class="event-main"><span class="event-line"><strong>${
      e(name)
    }</strong><time>${time(stamp)}</time></span><span class="event-text">${
      e(body)
    }</span></span>
      ${item.favorite ? `<span class="event-star">${icon("star")}</span>` : ""}
    </button><button class="icon-button event-delete" data-action="${
      kind === "search" ? "delete-message" : "delete-event"
    }" data-id="${item.id}" data-record="${message ? "1" : "0"}" aria-label="${
      e(COPY.DELETE_RECORD)
    }" title="${e(COPY.DELETE_RECORD)}">${icon("trash")}</button></div>`;
  }).join("");
  return result + (opened ? "</div>" : "");
}
function renderFeed() {
  shell(
    `${filterBar()}<section class="archive-feed">${
      S.newEvents
        ? `<button class="new-events" data-action="refresh">${
          e(COPY.REFRESH)
        } · ${fmt(S.newEvents)}</button>`
        : ""
    }
    <div class="feed">${
      S.items.length ? eventFeed() : empty(
        S.query ? COPY.NO_RESULTS : COPY.NOTHING_HERE_YET,
        S.query ? COPY.TRY_ANOTHER_WORD_OR_FILTER : undefined,
      )
    }</div>${more()}</section>`,
  );
}
function attachmentStatus(media) {
  if (media.status === "ready") return COPY.SAVED;
  if (media.status === "pending") return COPY.SAVING_FILE;
  if (media.status === "protected") return COPY.PROTECTED_FILE;
  if (media.status === "remote" && !media.ephemeral) return COPY.IN_TELEGRAM;
  return COPY.MEDIA_UNAVAILABLE;
}
function renderGallery() {
  shell(
    fill(
      COPY.RENDERGALLERY_TEMPLATE,
      e(COPY.MEDIA),
      S.items.map((media) =>
        `<article class="media-card"><button class="media-preview" data-action="media" data-id="${media.id}" aria-label="${
          e(media.filename)
        }" id="preview-${media.id}">${
          icon(
            media.kind === "photo"
              ? "gallery"
              : ["voice", "audio"].includes(media.kind)
              ? "audio"
              : media.kind === "video"
              ? "video"
              : "file",
          )
        }</button><div class="media-info"><strong>${
          e(media.filename)
        }</strong><small>${e(media.chat_title)} · ${
          size(media.size)
        }</small><span class="badge ${
          media.status === "ready" ? "green" : ""
        }">${e(attachmentStatus(media))}</span>${
          media.protected || (media.ephemeral && media.status !== "ready")
            ? ""
            : `<button class="text-button" data-action="send-media" data-id="${media.id}">${
              e(COPY.SEND_TO_TELEGRAM)
            }</button>`
        }</div></article>`
      ).join(""),
      S.items.length ? "" : empty(
        COPY.NOTHING_HERE_YET,
        COPY.EMPTY_MEDIA,
      ),
      more(),
    ),
  );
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
  if (!items.length) return empty();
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
function statsDateText(value) {
  return value
    ? new Intl.DateTimeFormat(S.lang === "en" ? "en-GB" : "ru-RU", {
      dateStyle: "short",
      timeZone: "UTC",
    }).format(new Date(value + "T12:00:00Z"))
    : COPY.STATS_DATE_PLACEHOLDER;
}

function statsDateField(label, id, value) {
  return `<label class="field">${e(label)}<span class="stats-date-field">
    <input type="date" id="${id}" lang="${S.lang}" value="${e(value)}">
    <span aria-hidden="true">${e(statsDateText(value))}</span>
  </span></label>`;
}

function statsControls() {
  const conversations = [
    [0, COPY.ALL_CHATS],
    ...S.chats.map((chat) => [chat.id, chatLabel(chat.title, chat.username)]),
  ];
  const periods = [
    ["7", COPY.STATS_7_DAYS],
    ["30", COPY["30_DAYS"]],
    ["90", COPY["90_DAYS"]],
    ["365", COPY.STATS_365_DAYS],
    ["3660", COPY.INSIGHT_TEN_YEARS],
  ];
  const options = (values, selected) =>
    values.map(([value, name]) =>
      `<option value="${value}" ${value === selected ? "selected" : ""}>${
        e(name)
      }</option>`
    ).join("");
  return `<div class="panel stats-controls">
    <label class="field">${e(COPY.CONVERSATION)}<select id="stats-chat">${
    options(conversations, S.chat)
  }</select></label>
    <label class="field">${e(COPY.PERIOD)}<select id="stats-days">${
    options(periods, S.statsDays)
  }</select></label>
    ${statsDateField(COPY.STATS_FROM, "stats-start", S.statsStart)}
    ${statsDateField(COPY.STATS_TO, "stats-end", S.statsEnd)}
    <button class="button" type="button" data-action="stats-period">${
    e(COPY.STATS_APPLY)
  }</button>
  </div>`;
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
    (_, hour) => `<span class="heat-day">${hour % 3 === 0 ? hour : ""}</span>`,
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

function renderStats() {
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

  shell(
    statsControls() + overview + activity + conversations + contents + replies +
      `<details class="panel trigger-help stats-method"><summary>${
        e(COPY.STATS_METHOD)
      }</summary>
      <p>${e(COPY.INSIGHT_SCOPE)}</p><p>${
        e(COPY.INSIGHT_RESPONSE_METHOD)
      }</p></details>`,
  );
}

const checked = (value) => value ? "checked" : "";
function toggle(name, label, note = "") {
  return `<label class="setting-row"><span>${e(label)}${
    note ? `<small>${e(note)}</small>` : ""
  }</span><input type="checkbox" name="${name}" ${
    checked(S.owner[name])
  }></label>`;
}
function deviceTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

function timezoneLabel(owner) {
  if (owner.timezone_name) {
    try {
      const parts = new Intl.DateTimeFormat(S.lang, {
        timeZone: owner.timezone_name,
        timeZoneName: "longGeneric",
      }).formatToParts();
      return parts.find((part) => part.type === "timeZoneName")?.value ||
        owner.timezone_name.replaceAll("_", " ");
    } catch {
      return owner.timezone_name.replaceAll("_", " ");
    }
  }
  const offset = owner.utc_offset;
  const hours = String(Math.floor(Math.abs(offset) / 60)).padStart(2, "0");
  const minutes = String(Math.abs(offset) % 60).padStart(2, "0");
  return `UTC${offset < 0 ? "−" : "+"}${hours}:${minutes}`;
}

async function syncTimezone() {
  if (!S.owner.timezone_auto) return;
  const timezone = deviceTimezone();
  if (!timezone || timezone === S.owner.timezone_name) return;
  try {
    S.owner = await api.request("/api/settings", {
      method: "PATCH",
      body: { timezone_name: timezone, timezone_auto: true },
    });
  } catch (error) {
    if (error.name === "AbortError") return;
    // Keep using the saved time zone if this client cannot update it.
  }
}

function timezoneFields(owner) {
  const mode = owner.timezone_auto
    ? "auto"
    : owner.timezone_name
    ? "manual"
    : "fixed";
  const automatic = deviceTimezone();
  let zones = [];
  try {
    zones = Intl.supportedValuesOf?.("timeZone") || [];
  } catch {
    // The timezone field can still accept an IANA name directly.
  }
  const manual = mode === "manual";
  return `
    <label class="field">${e(COPY.TIMEZONE)}
      <select id="timezone-mode" name="timezone_mode">
        <option value="auto" ${mode === "auto" ? "selected" : ""}>${
    e(COPY.TIMEZONE_AUTO)
  }</option>
        ${
    mode === "fixed"
      ? `<option value="fixed" selected>${e(timezoneLabel(owner))}</option>`
      : ""
  }
        <option value="manual" ${manual ? "selected" : ""}>${
    e(COPY.TIMEZONE_MANUAL)
  }</option>
      </select>
    </label>
    <label class="field" id="timezone-manual" ${manual ? "" : "hidden"}>
      ${e(COPY.TIMEZONE_MANUAL)}
      <input name="timezone_name" list="timezone-list" value="${
    e(owner.timezone_name || automatic)
  }"
        placeholder="Europe/Moscow" autocomplete="off" ${
    manual ? "required" : ""
  }>
      <datalist id="timezone-list">
        ${
    [...new Set(["UTC", ...zones])].map((zone) =>
      `<option value="${e(zone)}"></option>`
    ).join("")
  }
      </datalist>
    </label>
    <p class="description">${
    e(fill(COPY.TIMEZONE_CURRENT, timezoneLabel(owner)))
  }</p>
  `;
}

function renderSettings() {
  const o = S.owner;
  const connected = S.meta.connections.some((item) => item.enabled);
  const deletion = S.meta.deletion;
  shell(
    fill(
      COPY.RENDERSETTINGS_TEMPLATE_2,
      e(COPY.ARCHIVING),
      connected ? "" : "off",
      connected ? COPY.CONNECTION_ACTIVE : COPY.CONNECTION_MISSING,
      toggle("enabled", COPY.ENABLE_ARCHIVE),
      toggle("paused", COPY.PAUSE),
      e(COPY.RETENTION),
      [[0, COPY.FOREVER], [30, COPY["30_DAYS"]], [90, COPY["90_DAYS"]], [
        365,
        COPY.ONE_YEAR,
      ]].map((
        [v, label],
      ) =>
        `<option value="${v}" ${o.retention_days === v ? "selected" : ""}>${
          e(label)
        }</option>`
      ).join(""),
      toggle(
        "auto_delete_disconnected",
        COPY.DELETE_AFTER_DISCONNECT,
        COPY.DISCONNECT_RETENTION,
      ),
      e(COPY.MARK_MESSAGES_READ),
      [["none", COPY.DO_NOT_MARK_READ], ["all", COPY.ALL_CHATS], [
        "selected",
        COPY.SELECTED_CHATS,
      ]].map(([v, label]) =>
        `<option value="${v}" ${o.read_mode === v ? "selected" : ""}>${
          e(label)
        }</option>`
      ).join(""),
      e(COPY.SAVE),
      e(COPY.NOTIFICATIONS),
      toggle("notify_enabled", COPY.NOTIFICATIONS),
      toggle("notify_deletes", COPY.NOTIFY_DELETIONS),
      toggle("notify_edits", COPY.NOTIFY_EDITS),
      toggle("notify_keywords", COPY.NOTIFY_KEYWORDS),
      toggle("hide_content", COPY.HIDE_MESSAGE_TEXT_IN_NOTIFICATIONS),
      o.quiet_start >= 0
        ? `${String(Math.floor(o.quiet_start / 60)).padStart(2, "0")}:${
          String(o.quiet_start % 60).padStart(2, "0")
        }`
        : "",
      o.quiet_end >= 0
        ? `${String(Math.floor(o.quiet_end / 60)).padStart(2, "0")}:${
          String(o.quiet_end % 60).padStart(2, "0")
        }`
        : "",
      timezoneFields(o),
      e(COPY.SAVE),
      e(COPY.KEYWORDS),
      e(o.keywords.join(", ")),
      e(o.exclusions.join(", ")),
      toggle("whole_words", COPY.WHOLE_WORDS),
      e(COPY.SAVE),
      e(COPY.PRIVACY_AND_SECURITY),
      e(COPY.LANGUAGE),
      S.lang === "ru" ? "selected" : "",
      S.lang === "en" ? "selected" : "",
      e(COPY.AUTO_LOCK),
      [60, 300, 900, 1800].map((v) =>
        fill(
          COPY.RENDERSETTINGS_TEMPLATE,
          v,
          o.auto_lock === v ? "selected" : "",
          v / 60,
        )
      ).join(""),
      icon("lock"),
      e(o.has_pin ? COPY.CHANGE_PIN : COPY.SET_PIN),
      e(COPY.BIOMETRIC_UNLOCK),
      e(COPY.ARCHIVE_GROUP),
      o.vault_chat_id ? "" : "off",
      o.vault_chat_id
        ? COPY.VAULT_CONNECTED + e(o.vault_chat_id)
        : COPY.VAULT_MISSING,
      e(COPY.CHOOSE_A_GROUP),
      e(COPY.YOUR_DATA),
      e(COPY.EXPORT),
      e(COPY.DELETE_ALL_ARCHIVE_DATA),
      fill(
        COPY.STATISTICS_MANAGEMENT,
        e(COPY.STATISTICS),
        e(COPY.STATISTICS_MANAGEMENT_HINT),
        e(COPY.RESET_STATISTICS),
      ) +
        (deletion?.vault_pending || deletion?.vault_manual
          ? `<section class="panel setting-card"><h2>${
            e(COPY.OPERATOR_CLEANUP)
          }</h2><p>${
            e(fill(
              COPY.VAULT_DELETION_STATUS,
              fmt(deletion.vault_pending),
              fmt(deletion.vault_manual),
            ))
          }</p></section>`
          : "") +
        (S.meta.operator ? COPY.OPERATOR_CARD : ""),
      e(COPY.CLEAR_ARCHIVE_HISTORY),
    ) +
      `<details class="panel trigger-help"><summary>${
        e(COPY.TRIGGERS_HELP)
      }</summary><p>${e(COPY.TRIGGERS_DESCRIPTION)}</p><p>${
        e(COPY.REPLY_MEDIA_HELP)
      }</p><p>${e(COPY.MEDIA_POLICY)}</p></details>`,
  );
}
function render() {
  if (S.locked) return;
  if (S.view === "settings") renderSettings();
  else if (S.view === "stats") renderStats();
  else if (S.view === "gallery") renderGallery();
  else renderFeed();
}
async function load(append = false) {
  if (!S.owner?.enabled) return;
  if (S.busy) {
    if (!append) S.reloadPending = true;
    return;
  }
  S.busy = true;
  try {
    let path;
    if (S.view === "settings") {
      const session = await api.request("/api/session");
      S.meta.deletion = session.deletion;
      render();
      return;
    }
    if (S.view === "stats") {
      S.stats = await api.request(statsPath());
      render();
      return;
    }
    if (S.query) {
      path = `/api/search?q=${encodeURIComponent(S.query)}&chat=${
        S.chat || 0
      }&kind=${S.mode}`;
    } else if (S.view === "gallery") path = `/api/gallery?chat=${S.chat || 0}`;
    else path = `/api/events?kind=${S.mode}&chat=${S.chat || 0}`;
    if (append && S.cursor) {
      path += `&cursor=${encodeURIComponent(S.cursor)}`;
      if (S.cursorBefore != null && path.startsWith("/api/events?")) {
        path += `&before=${encodeURIComponent(S.cursorBefore)}`;
      }
    }
    const data = await api.request(path);
    S.items = append ? [...S.items, ...data.items] : data.items;
    S.counts = data.counts || {};
    S.cursor = data.next_cursor;
    S.cursorBefore = data.next_before ?? null;
    S.newEvents = 0;
    render();
  } finally {
    S.busy = false;
    if (S.reloadPending && !S.locked) {
      S.reloadPending = false;
      load(false).catch(fail);
    }
  }
}
async function navigate(view) {
  S.view = view;
  S.chat = 0;
  S.mode = "all";
  S.query = "";
  S.cursor = null;
  S.items = [];
  await load();
}

function statsPath({
  chat = S.chat,
  days = S.statsDays,
  start = S.statsStart,
  end = S.statsEnd,
} = {}) {
  if (Boolean(start) !== Boolean(end) || (start && start > end)) {
    throw new UserError(COPY.INSIGHT_DATE_PAIR);
  }
  const query = new URLSearchParams({ chat });
  if (start) {
    query.set("date_start", start);
    query.set("date_end", end);
  } else {
    query.set("days", days);
  }
  return `/api/stats?${query}`;
}
function openModal(title, body, actions = "") {
  if (S.locked) return;
  modal.dataset.view = "";
  modal.setAttribute("aria-label", title);
  document.querySelector("#modal-content").innerHTML =
    `<div class="modal-head"><h2>${
      e(title)
    }</h2><button class="icon-button" data-action="close-modal" aria-label="${
      e(COPY.CLOSE)
    }">${icon("close")}</button></div><div class="modal-body">${body}</div>${
      actions ? `<div class="modal-actions">${actions}</div>` : ""
    }`;
  if (!modal.open) modal.showModal();
  showTaskProgress();
}
async function openMessage(id, category) {
  const message = await api.request(`/api/messages/${id}`);
  const name = chatLabel(message.chat_title, message.chat_username);
  S.openMessage = message;
  const kind = category || message.category || message.kind;
  const label = COPY.EVENT_NAMES[kind] || COPY.SERVICE_MESSAGE;
  const changes = (message.versions || []).filter((version) => version.edited);
  const history = changes.map((version, index) =>
    `<section class="version"><small>${e(COPY.VERSION_PREFIX)}${index + 1} · ${
      time(version.changed_at, true)
    }</small>${
      version.has_previous
        ? ""
        : `<p class="muted">${e(COPY.PREVIOUS_UNAVAILABLE)}</p>`
    }<pre>${
      version.has_previous && version.diff?.length
        ? version.diff.map((part) => {
          const tag = part.kind === "added"
            ? "ins"
            : part.kind === "removed"
            ? "del"
            : "span";
          return `<${tag}>${e(part.text)}</${tag}>`;
        }).join("")
        : e(version.body)
    }</pre>${
      version.attachments?.length
        ? `<small>${e(version.attachments.join(", "))}</small>`
        : ""
    }</section>`
  ).join("");
  const attachments = (message.media || []).map((media) =>
    `<button class="media-attachment" data-action="media" data-id="${media.id}">${
      icon(
        media.kind === "photo"
          ? "gallery"
          : media.kind === "video"
          ? "video"
          : "file",
      )
    }<span>${e(media.filename)}<small>${
      e(attachmentStatus(media))
    }</small></span>${icon("arrow")}</button>`
  ).join("");
  document.querySelector("#modal-content").innerHTML =
    `<div class="record-toolbar"><button class="icon-button round" data-action="close-modal" aria-label="${
      e(COPY.CLOSE)
    }">${icon("back")}</button><button class="icon-button round favorite ${
      message.favorite ? "on" : ""
    }" data-action="favorite" data-id="${id}" data-value="${
      message.favorite ? "0" : "1"
    }" aria-label="${e(COPY.FAVORITES)}">${icon("star")}</button></div>
  <div class="record-header"><div class="avatar c${message.chat_id % 5}">${
      e(initials(message.chat_title))
    }</div><div><h2>${e(name)}</h2><p>${
      time(message.sent_at, true)
    }</p></div></div>
  <span class="record-state ${e(kind)}">${icon(eventGlyph[kind] || "file")}${
      e(label)
    }</span>
  <div class="record-content">${
      message.body
        ? `<pre>${e(message.body)}</pre>`
        : attachments
        ? ""
        : `<p class="muted">${e(COPY.UNKNOWN_MESSAGE)}</p>`
    }${attachments}</div>
  ${
      history
        ? `<h3 class="section-label">${
          e(COPY.EDIT_HISTORY)
        } · ${changes.length}</h3>${history}<p class="diff-legend"><del>${
          e(COPY.BEFORE)
        }</del> → <ins>${e(COPY.AFTER)}</ins></p>`
        : ""
    }
  <h3 class="section-label">${
      e(COPY.DETAILS)
    }</h3><dl class="record-details"><div><dt>${e(COPY.RECEIVED)}</dt><dd>${
      time(message.sent_at, true)
    }</dd></div>${
      message.edited_at
        ? `<div><dt>${e(COPY.LAST_EDIT)}</dt><dd>${
          time(message.edited_at, true)
        }</dd></div>`
        : ""
    }${
      message.deleted_at
        ? `<div><dt>${e(COPY.DELETED_AT)}</dt><dd>${
          time(message.deleted_at, true)
        }</dd></div>`
        : ""
    }</dl>
  <div class="record-actions"><button data-action="chat" data-id="${message.chat_id}">${
      icon("chats")
    }${e(COPY.OPEN_CHAT)}${icon("arrow")}</button></div>
  <div class="record-actions"><button class="danger" data-action="delete-message" data-id="${id}">${
      icon("trash")
    }${e(COPY.DELETE_RECORD)}</button></div><p class="record-note">${
      e(COPY.ARCHIVE_COPY_NOTE)
    }</p>`;
  modal.dataset.view = "record";
  modal.setAttribute("aria-label", name);
  if (!modal.open) modal.showModal();
  showTaskProgress();
}
function exportModal() {
  openModal(
    COPY.EXPORT,
    fill(
      COPY.EXPORTMODAL_TEMPLATE,
      e(COPY.THE_FILE_WILL_ARRIVE_IN_YOUR_PRIVATE_BOT_CHAT),
      e(COPY.FORMAT),
      e(COPY.CONVERSATION),
      S.chats.map((chat) =>
        `<option value="${chat.id}" ${S.chat === chat.id ? "selected" : ""}>${
          e(chatLabel(chat.title, chat.username))
        }</option>`
      ).join(""),
      e(COPY.EXPORT),
    ),
  );
}
function pinModal() {
  openModal(
    S.owner.has_pin ? COPY.CHANGE_PIN : COPY.SET_PIN,
    fill(
      COPY.PINMODAL_TEMPLATE,
      S.owner.has_pin ? COPY.CURRENT_PIN_FIELD : "",
      S.owner.has_pin ? "" : "required",
      S.owner.has_pin ? COPY.REMOVE_PIN_HINT : "",
      e(COPY.SAVE),
    ),
  );
}
function deleteModal(kind, id = 0, hasMessage = true) {
  const actions = {
    all: [COPY.DELETE_ACCOUNT_HINT, COPY.DELETE_ARCHIVE, COPY.ARCHIVE_DELETED],
    history: [
      COPY.CLEAR_HISTORY_HINT,
      COPY.CLEAR_ARCHIVE_HISTORY,
      COPY.HISTORY_CLEARED,
    ],
    stats: [
      COPY.RESET_STATISTICS_HINT,
      COPY.RESET_STATISTICS,
      COPY.STATISTICS_RESET_DONE,
    ],
    message: [
      COPY.DELETE_MESSAGE_HINT,
      COPY.DELETE_RECORD,
      COPY.RECORD_DELETED,
    ],
    event: [
      hasMessage ? COPY.DELETE_MESSAGE_HINT : COPY.DELETE_EVENT_HINT,
      COPY.DELETE_RECORD,
      COPY.RECORD_DELETED,
    ],
    chat: [
      COPY.DELETE_CHAT_HINT,
      COPY.DELETE_CHAT_HISTORY,
      COPY.CHAT_HISTORY_DELETED,
    ],
  };
  const [hint, title, outcome] = actions[kind];
  openModal(
    title,
    fill(
      COPY.DELETEMODAL_TEMPLATE,
      kind,
      kind === "chat" ? S.chat : id,
      e(hint),
      kind === "chat" ? COPY.DELETE_CHAT_OPTIONS : "",
      e(title),
      kind === "stats" || !hasMessage
        ? ""
        : `<p>${e(COPY.VAULT_DELETION_HINT)}</p>`,
      e(COPY.CANCEL),
    ),
  );
  modal.querySelector("#delete-form").outcome = outcome;
}

function chatSettings() {
  const c = S.chats.find((v) => v.id === S.chat);
  openModal(
    COPY.SETTINGS,
    fill(
      COPY.CHATSETTINGS_TEMPLATE,
      e(c.title),
      checked(c.muted),
      checked(c.mark_read),
      c.excluded ? COPY.REINCLUDE_CHAT : "",
      e(COPY.SAVE),
    ),
    fill(COPY.CHATSETTINGS_TEMPLATE_2),
  );
}
async function previewMedia(id) {
  let media = S.items.find((v) => v.id === id) ||
    S.items.flatMap((item) => item.media || []).find((v) => v.id === id) ||
    (S.openMessage?.media || []).find((v) => v.id === id);
  if (!media) {
    toast(COPY.MEDIA_UNAVAILABLE);
    return;
  }
  try {
    let url = S.urls.get(id);
    if (!url) {
      const blob = await api.blob(media);
      url = URL.createObjectURL(blob);
      S.urls.set(id, url);
    }
    const type = media.mime_type || "";
    let element = media.kind === "photo"
      ? `<img class="full-media" src="${url}" alt="${e(media.filename)}">`
      : type.startsWith("video/")
      ? `<video class="full-media" src="${url}" controls playsinline></video>`
      : type.startsWith("audio/")
      ? `<audio class="full-media" src="${url}" controls></audio>`
      : COPY.REMOTE_FILE;
    openModal(
      media.filename,
      element,
      media.protected
        ? ""
        : `<button class="button primary" data-action="send-media" data-id="${id}">${
          e(COPY.SEND_TO_TELEGRAM)
        }</button>`,
    );
  } catch (error) {
    if (S.locked || error.name === "AbortError") return;
    openModal(
      media.filename,
      `<p>${
        e(
          media.ephemeral && !media.protected
            ? COPY.EPHEMERAL_COPY_MISSING
            : error.message,
        )
      }</p>`,
      media.protected
        ? ""
        : media.ephemeral
        ? fill(COPY.RETRY_MEDIA_SAVE, id, e(COPY.RETRY_SAVING))
        : fill(COPY.PREVIEWMEDIA_TEMPLATE, id, e(COPY.SEND_TO_TELEGRAM), id),
    );
  }
}
async function loadThumbnails() {
  const epoch = S.epoch;
  for (
    const media of S.items.filter((item) =>
      item.kind === "photo" && item.status === "ready"
    ).slice(0, 30)
  ) {
    if (epoch !== S.epoch) return;
    try {
      let url = S.urls.get(media.id);
      if (!url) {
        const blob = await api.blob(media);
        if (epoch !== S.epoch) return;
        url = URL.createObjectURL(blob);
        S.urls.set(media.id, url);
      }
      const container = document.querySelector(`#preview-${media.id}`);
      if (container) {
        container.textContent = "";
        const image = document.createElement("img");
        image.src = url;
        image.alt = media.filename;
        image.loading = "lazy";
        container.append(image);
      }
    } catch { /* A remote-only or expired preview remains a file card. */ }
  }
}
const taskActions = new Map();

function showTaskProgress() {
  const pageIndicator = document.querySelector("#task-progress");
  const modalIndicator = document.querySelector("#modal-progress");
  const latest = [...taskActions.values()].find((action) => action.waiting);
  pageIndicator.hidden = !latest || modal.open;
  modalIndicator.hidden = !latest || !modal.open;
  pageIndicator.textContent = pageIndicator.hidden ? "" : COPY[latest.label];
  modalIndicator.textContent = modalIndicator.hidden ? "" : COPY[latest.label];
}

async function trackTask(
  path,
  label,
  body = {},
  onDone,
  confirmUncertain = false,
) {
  const key = path.replace(/\/confirm$/, "");
  if (taskActions.has(key)) return;
  const epoch = S.epoch;
  const action = { label };
  taskActions.set(key, action);
  const indicator = setTimeout(() => {
    if (epoch !== S.epoch) return;
    action.waiting = true;
    showTaskProgress();
  }, 900);
  let accepted = false;
  try {
    const response = await api.request(path, { method: "POST", body });
    accepted = true;
    for (let index = 0; index < 60 && epoch === S.epoch; index++) {
      const job = await api.request(`/api/tasks/${response.task_id}`, {
        signal: AbortSignal.timeout(8000),
      });
      if (job.status === "done") {
        await onDone?.(job);
        return;
      }
      if (job.status === "uncertain" && confirmUncertain) return job;
      const notice = {
        failed: job.error_code === "export_incomplete"
          ? COPY.EXPORT_PARTIAL
          : label === "PREPARING_EXPORT"
          ? COPY.EXPORT_FAILED
          : COPY.TASK_FAILED,
        uncertain: COPY.TASK_DELIVERY_UNCERTAIN,
        superseded: COPY.TASK_SUPERSEDED,
      }[job.status];
      if (notice) {
        toast(notice);
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 2000));
    }
    if (epoch === S.epoch) toast(COPY.TASK_STATUS_UNKNOWN);
  } catch (error) {
    if (epoch !== S.epoch) return;
    if (accepted || error instanceof TypeError) toast(COPY.TASK_STATUS_UNKNOWN);
    else throw error;
  } finally {
    clearTimeout(indicator);
    if (taskActions.get(key) === action) taskActions.delete(key);
    showTaskProgress();
  }
}

async function sendArchiveMedia(mediaId, previous = null) {
  const uncertain = await trackTask(
    `/api/media/${mediaId}/send${previous ? "/confirm" : ""}`,
    "SENDING_FILE",
    previous ? { ...previous, checked_chat: true } : {},
    undefined,
    true,
  );
  if (uncertain && !S.locked) {
    openModal(
      COPY.SEND_RETRY_TITLE,
      fill(
        COPY.SEND_RETRY_FORM,
        e(mediaId),
        uncertain.id,
        uncertain.created_at,
        S.meta.bot_username
          ? `<button type="button" class="button subtle" data-action="open-bot-chat">${
            e(COPY.OPEN_BOT_CHAT)
          }</button>`
          : "",
      ),
    );
  }
}
async function retryArchiveMedia(button) {
  const id = button.dataset.id;
  await trackTask(
    `/api/media/${id}/retry`,
    "SAVING_FILE",
    {},
    async () => {
      const epoch = S.epoch;
      const previous = S.urls.get(id);
      if (previous) URL.revokeObjectURL(previous);
      S.urls.delete(id);
      try {
        const blob = await api.blob({ id });
        S.urls.set(id, URL.createObjectURL(blob));
      } catch {
        if (epoch === S.epoch) toast(COPY.MEDIA_COPY_UNAVAILABLE);
        return;
      }
      await load();
      if (epoch === S.epoch && modal.contains(button) && modal.open) {
        await previewMedia(id);
      }
    },
  );
}

function fail(error) {
  if (error.name === "AbortError") return;
  if (error instanceof UserError) toast(error.message, error.supportCode);
  else toast(COPY.ACTION_FAILED);
}
function biometricManager() {
  return new Promise((resolve, reject) => {
    if (!tg?.BiometricManager) {
      reject(
        new UserError(
          COPY.BIOMETRIC_CLIENT_REQUIRED,
        ),
      );
      return;
    }
    tg.BiometricManager.init(() => resolve(tg.BiometricManager));
  });
}
async function enrollBiometric() {
  if (!S.owner.has_pin) {
    pinModal();
    return;
  }
  const manager = await biometricManager();
  if (!manager.isBiometricAvailable) {
    throw new UserError(COPY.BIOMETRIC_UNAVAILABLE);
  }
  const credential = await api.request("/api/biometric", {
    method: "POST",
    body: { device_id: manager.deviceId },
  });
  manager.requestAccess(
    { reason: COPY.BIOMETRIC_ENROLL_REASON },
    (granted) => {
      if (!granted) {
        toast(COPY.BIOMETRIC_PERMISSION_DENIED);
        return;
      }
      manager.updateBiometricToken(credential.token, (success) =>
        toast(
          success ? COPY.BIOMETRIC_ENROLLED : COPY.BIOMETRIC_STORE_FAILED,
        ));
    },
  );
}
async function unlockBiometric() {
  const manager = await biometricManager();
  manager.authenticate(
    { reason: COPY.BIOMETRIC_UNLOCK_REASON },
    async (success, token) => {
      if (!success || !token) {
        toast(COPY.BIOMETRIC_FAILED);
        return;
      }
      try {
        await api.request("/api/unlock-biometric", {
          method: "POST",
          body: { device_id: manager.deviceId, token },
        });
        await bootstrap();
      } catch (error) {
        fail(error);
      }
    },
  );
}

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const action = button.dataset.action;
  try {
    if (action === "nav") await navigate(button.dataset.view);
    else if (action === "feed-search") {
      S.showSearch = !S.showSearch;
      render();
      if (S.showSearch) document.querySelector("#global-search")?.focus();
    } else if (action === "feed-filters") {
      S.showChatFilter = !S.showChatFilter;
      render();
    } else if (action === "chat") {
      if (modal.open) modal.close();
      S.chat = Number(button.dataset.id);
      S.view = "feed";
      S.query = "";
      S.mode = "all";
      S.cursor = null;
      await load();
    } else if (action === "filter") {
      S.mode = button.dataset.mode;
      S.cursor = null;
      await load();
    } else if (action === "more") await load(true);
    else if (action === "refresh") {
      S.chats = (await api.request("/api/chats")).items;
      await load();
    } else if (action === "message") {
      await openMessage(Number(button.dataset.id), button.dataset.category);
    } else if (action === "favorite") {
      await api.request(`/api/messages/${button.dataset.id}/favorite`, {
        method: "POST",
        body: { value: button.dataset.value === "1" },
      });
      if (modal.open) modal.close();
      await load();
    } else if (action === "close-modal") modal.close();
    else if (action === "export") exportModal();
    else if (action === "pin") pinModal();
    else if (action === "enroll-bio") await enrollBiometric();
    else if (action === "unlock-bio") await unlockBiometric();
    else if (action === "chat-settings") chatSettings();
    else if (action === "delete-all") deleteModal("all");
    else if (action === "delete-history") deleteModal("history");
    else if (action === "delete-stats") deleteModal("stats");
    else if (action === "delete-chat") deleteModal("chat");
    else if (action === "delete-message") {
      deleteModal("message", Number(button.dataset.id));
    } else if (action === "delete-event") {
      deleteModal(
        "event",
        Number(button.dataset.id),
        button.dataset.record === "1",
      );
    } else if (action === "media") await previewMedia(button.dataset.id);
    else if (action === "send-media") {
      button.disabled = true;
      try {
        await sendArchiveMedia(button.dataset.id);
      } finally {
        button.disabled = false;
      }
    } else if (action === "retry-media") {
      button.disabled = true;
      try {
        await retryArchiveMedia(button);
      } finally {
        button.disabled = false;
      }
    } else if (action === "open-bot-chat" && S.meta.bot_username) {
      tg?.openTelegramLink(`https://t.me/${S.meta.bot_username}`);
    } else if (action === "vault-request") {
      button.disabled = true;
      try {
        await trackTask(
          "/api/vault/request",
          "PREPARING_GROUP_PICKER",
          {},
          () => {
            if (S.meta.bot_username) {
              tg?.openTelegramLink(`https://t.me/${S.meta.bot_username}`);
            }
          },
        );
      } finally {
        button.disabled = false;
      }
    } else if (action === "vault-id") {
      openModal(
        COPY.ARCHIVE_GROUP,
        COPY.VAULT_FORM,
      );
    } else if (action === "lock") {
      if (S.owner.has_pin) {
        await api.request("/api/lock", { method: "POST", body: {} });
        showLock();
      } else pinModal();
    } else if (action === "stats-period") {
      const start = document.querySelector("#stats-start").value;
      const end = document.querySelector("#stats-end").value;
      const days = document.querySelector("#stats-days").value;
      const chat = Number(document.querySelector("#stats-chat").value);
      button.disabled = true;
      try {
        S.stats = await api.request(statsPath({ chat, days, start, end }));
        Object.assign(S, {
          chat,
          statsDays: days,
          statsStart: start,
          statsEnd: end,
        });
        renderStats();
      } finally {
        button.disabled = false;
      }
    } else if (action === "operator") {
      const data = await api.request("/api/operator");
      const rows = (items, fields) =>
        items.map((row) =>
          `<tr>${
            fields.map((key) => `<td>${e(String(row[key] ?? ""))}</td>`).join(
              "",
            )
          }</tr>`
        ).join("");
      const table = (title, headings, body) =>
        `<h3>${e(title)}</h3><table class="data-table"><thead><tr>${
          headings.map((label) => `<th>${e(label)}</th>`).join("")
        }</tr></thead><tbody>${body}</tbody></table>`;
      openModal(
        COPY.OPERATOR,
        fill(
          COPY.TEXT_TEMPLATE,
          fmt(data.owners),
          fmt(data.messages),
          rows(data.errors, ["code", "count"]),
        ) +
          table(
            COPY.OPERATOR_QUEUE,
            COPY.OPERATOR_TASK_HEADERS,
            rows(data.tasks, [
              "kind",
              "status",
              "count",
              "max_attempts",
              "oldest_seconds",
            ]),
          ) +
          table(
            COPY.OPERATOR_FILES,
            COPY.OPERATOR_MEDIA_HEADERS,
            rows(data.media, ["status", "count", "bytes"]),
          ) +
          table(
            COPY.OPERATOR_CLEANUP,
            COPY.OPERATOR_CLEANUP_HEADERS,
            rows(data.vault_cleanup, ["state", "count"]),
          ),
      );
    }
  } catch (error) {
    fail(error);
  }
});

document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  event.preventDefault();
  const data = new FormData(form);
  const button = form.querySelector("button[type=submit],button:not([type])");
  if (button?.disabled) return;
  if (button) button.disabled = true;
  try {
    if (form.id === "activate-archive") {
      form.querySelector(".activation-error").hidden = true;
      form.setAttribute("aria-busy", "true");
      if (!S.owner.enabled) {
        S.owner = await api.request("/api/settings", {
          method: "PATCH",
          body: {
            enabled: true,
            paused: false,
            consent: "archive-permitted-chats",
          },
        });
      }
      button.textContent = COPY.OPENING_ARCHIVE;
      await bootstrap();
    } else if (form.id === "unlock-form") {
      await api.request("/api/unlock", {
        method: "POST",
        body: { pin: data.get("pin") },
      });
      await bootstrap();
    } else if (form.id === "export-form") {
      const body = {
        format: data.get("format"),
        chat_id: Number(data.get("chat_id")),
      };
      modal.close();
      await trackTask("/api/export", "PREPARING_EXPORT", body);
    } else if (form.id === "pin-form") {
      if (data.get("new_pin") !== data.get("confirm_pin")) {
        throw new UserError(COPY.PIN_MISMATCH);
      }
      await api.request("/api/pin", {
        method: "POST",
        body: {
          current_pin: data.get("current_pin") || "",
          new_pin: data.get("new_pin") || "",
        },
      });
      modal.close();
      await bootstrap();
      toast(COPY.SETTINGS_SAVED);
    } else if (form.id === "storage-form") {
      const body = {
        enabled: data.has("enabled"),
        paused: data.has("paused"),
        retention_days: Number(data.get("retention_days")),
        read_mode: data.get("read_mode"),
        auto_delete_disconnected: data.has("auto_delete_disconnected"),
      };
      const owner = await api.request("/api/settings", {
        method: "PATCH",
        body,
      });
      if (!owner.enabled) {
        S.view = "feed";
        clearPrivate();
        S.owner = owner;
        showActivation();
        return;
      }
      S.owner = owner;
      renderSettings();
      toast(COPY.SETTINGS_SAVED);
    } else if (form.id === "notification-form") {
      const minutes = (value) =>
        value
          ? Number(value.split(":")[0]) * 60 + Number(value.split(":")[1])
          : -1;
      const body = Object.fromEntries(
        [
          "notify_enabled",
          "notify_deletes",
          "notify_edits",
          "notify_keywords",
          "hide_content",
        ].map((key) => [key, data.has(key)]),
      );
      Object.assign(body, {
        quiet_start: minutes(data.get("quiet_start")),
        quiet_end: minutes(data.get("quiet_end")),
      });
      const timezoneMode = data.get("timezone_mode");
      if (timezoneMode === "manual") {
        body.timezone_name = String(data.get("timezone_name")).trim();
        if (!body.timezone_name) throw new UserError(COPY.TIMEZONE_INVALID);
        body.timezone_auto = false;
      } else if (timezoneMode === "auto") {
        const timezone = deviceTimezone() ||
          (S.owner.timezone_auto ? S.owner.timezone_name : "");
        if (!timezone && !S.owner.timezone_auto) {
          throw new UserError(COPY.TIMEZONE_DEVICE_UNAVAILABLE);
        }
        if (timezone) body.timezone_name = timezone;
        body.timezone_auto = true;
      }
      S.owner = await api.request("/api/settings", { method: "PATCH", body });
      renderSettings();
      toast(COPY.SETTINGS_SAVED);
    } else if (form.id === "keyword-form") {
      S.owner = await api.request("/api/settings", {
        method: "PATCH",
        body: {
          keywords: String(data.get("keywords")).split(",").map((v) => v.trim())
            .filter(Boolean),
          exclusions: String(data.get("exclusions")).split(",").map((v) =>
            v.trim()
          ).filter(Boolean),
          whole_words: data.has("whole_words"),
        },
      });
      toast(COPY.SETTINGS_SAVED);
    } else if (form.id === "chat-settings-form") {
      const body = {
        muted: data.has("muted"),
        mark_read: data.has("mark_read"),
      };
      if (data.has("include")) body.excluded = false;
      await api.request(`/api/chats/${S.chat}`, { method: "PATCH", body });
      modal.close();
      S.chats = (await api.request("/api/chats")).items;
      renderFeed();
    } else if (form.id === "send-retry-form") {
      if (data.has("checked_chat")) {
        await sendArchiveMedia(form.dataset.media, {
          task_id: Number(form.dataset.task),
          created_at: Number(form.dataset.created),
        });
        if (modal.contains(form)) modal.close();
      }
    } else if (form.id === "vault-form") {
      await api.request("/api/vault", {
        method: "POST",
        body: { chat_id: Number(data.get("chat_id")) },
      });
      modal.close();
      await bootstrap();
      toast(COPY.SETTINGS_SAVED);
    } else if (form.id === "delete-form") {
      const kind = form.dataset.kind;
      const path = {
        all: "/api/delete-me",
        history: "/api/history/delete",
        stats: "/api/stats/delete",
        message: `/api/messages/${Number(form.dataset.message)}/delete`,
        event: `/api/events/${Number(form.dataset.message)}/delete`,
        chat: `/api/chats/${Number(form.dataset.message)}/delete`,
      }[kind];
      const confirmation = {
        all: "delete_archive",
        history: "clear_history",
        stats: "reset_statistics",
        message: "delete_message",
        event: "delete_event",
        chat: "delete_chat_history",
      }[kind];
      const body = { confirmation };
      if (kind === "chat") {
        body.days = Number(data.get("days") || 0);
        body.exclude = data.has("exclude");
      }
      const session = S.token;
      const result = await api.request(path, { method: "POST", body });
      if (session !== S.token) return;
      if (modal.contains(form)) modal.close();
      const cleanup = result.vault_pending || result.vault_manual
        ? fill(
          COPY.VAULT_DELETION_STATUS,
          fmt(result.vault_pending),
          fmt(result.vault_manual),
        )
        : "";
      if (kind === "all") {
        S.token = "";
        S.csrf = "";
        clearPrivate();
        showLogin([form.outcome, cleanup].filter(Boolean).join(" "));
      } else {
        for (const url of S.urls.values()) URL.revokeObjectURL(url);
        S.urls.clear();
        if (!modal.open) {
          S.openMessage = null;
          document.querySelector("#modal-content").textContent = "";
        }
        S.meta.deletion = result;
        const epoch = ++S.epoch;
        S.stats = null;
        try {
          S.chats = (await api.request("/api/chats")).items;
          await load();
        } catch (error) {
          if (epoch === S.epoch) toast(COPY.DELETION_REFRESH_FAILED);
          return;
        }
        if (epoch === S.epoch) {
          toast([form.outcome, cleanup].filter(Boolean).join(" "));
        }
      }
    }
  } catch (error) {
    if (form.id === "activate-archive" && form.isConnected) {
      const notice = form.querySelector(".activation-error");
      form.removeAttribute("aria-busy");
      notice.textContent = error instanceof UserError
        ? error.message
        : COPY.ACTIVATION_FAILED;
      notice.hidden = false;
      button.textContent = COPY.RETRY_ACTIVATION;
    } else {
      fail(error);
    }
  } finally {
    if (button) button.disabled = false;
  }
});

document.addEventListener("input", (event) => {
  if (event.target.matches(".stats-date-field input")) {
    event.target.nextElementSibling.textContent = statsDateText(
      event.target.value,
    );
  }
  if (event.target.id === "global-search") {
    clearTimeout(searchTimer);
    const value = event.target.value;
    searchTimer = setTimeout(async () => {
      S.query = value;
      S.cursor = null;
      try {
        await load();
        const input = document.querySelector("#global-search");
        input?.focus();
        input?.setSelectionRange(value.length, value.length);
      } catch (error) {
        fail(error);
      }
    }, 350);
  }
});
document.addEventListener("change", async (event) => {
  if (event.target.id === "archive-chat") {
    S.chat = Number(event.target.value);
    S.cursor = null;
    await load().catch(fail);
    return;
  }

  try {
    if (event.target.id === "timezone-mode") {
      const field = document.querySelector("#timezone-manual");
      field.hidden = event.target.value !== "manual";
      field.querySelector("input").required = !field.hidden;
    } else if (event.target.id === "stats-days") {
      for (const id of ["#stats-start", "#stats-end"]) {
        const input = document.querySelector(id);
        input.value = "";
        input.nextElementSibling.textContent = COPY.STATS_DATE_PLACEHOLDER;
      }
    } else if (event.target.id === "language") {
      S.owner = await api.request("/api/settings", {
        method: "PATCH",
        body: { language: event.target.value },
      });
      setLanguage(S.owner.language);
      render();
    } else if (event.target.id === "auto-lock") {
      S.owner = await api.request("/api/settings", {
        method: "PATCH",
        body: { auto_lock: Number(event.target.value) },
      });
      toast(COPY.SETTINGS_SAVED);
    }
  } catch (error) {
    fail(error);
  }
});
for (const name of ["pointerdown", "keydown"]) {
  document.addEventListener(name, () => {
    S.lastActivity = Date.now();
    if (
      S.owner?.has_pin && !S.locked && S.lastActivity - S.activityPing > 30000
    ) {
      S.activityPing = S.lastActivity;
      api.request("/api/activity", { method: "POST", body: {} }).catch(
        () => {},
      );
    }
  });
}
document.addEventListener("visibilitychange", () => {
  if (document.hidden && S.owner?.has_pin && !S.locked) {
    api.request("/api/lock", { method: "POST", body: {} }).catch(() => {});
    showLock();
  }
});
document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key === "k") {
    event.preventDefault();
    document.querySelector("#global-search")?.focus();
  }
});
setInterval(async () => {
  if (document.hidden || !S.owner || S.locked) return;
  if (
    S.owner.has_pin && Date.now() - S.lastActivity > S.owner.auto_lock * 1000
  ) {
    await api.request("/api/lock", { method: "POST", body: {} }).catch(
      () => {},
    );
    showLock();
    return;
  }
  if (S.owner.enabled && S.view === "feed" && !S.query) {
    try {
      const { chat, mode } = S;
      const result = await api.request(
        `/api/events?kind=${mode}&chat=${chat || 0}`,
      );
      if (
        !S.owner?.enabled || S.view !== "feed" || S.query || S.chat !== chat ||
        S.mode !== mode
      ) {
        return;
      }
      const loaded = new Set(S.items.map((item) => item.id));
      const unseen = result.items.filter((item) => !loaded.has(item.id)).length;
      if (unseen !== S.newEvents) {
        S.newEvents = unseen;
        render();
      }
    } catch {}
  }
}, 10000);
modal.addEventListener("close", showTaskProgress);
tg?.onEvent("themeChanged", telegramColors);
tg?.BackButton?.onClick(() => navigate("feed").catch(fail));
boot();
