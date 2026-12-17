import { catalogs, fill, normalizeLanguage } from "./texts.js";
import {
  boundedMediaBlob,
  controlsWithin,
  loadPlaybackControls,
  MediaTooLarge,
  playbackKind,
  preparePlayback,
  showPlayback,
  stopPlayback,
  THUMBNAIL_BYTES,
  VIEWER_BYTES,
} from "./playback.js";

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
  voice: '<path d="M3 11v2m4-5v8m5-12v16m5-12v8m4-5v2"/>',
  video_note: '<circle cx="12" cy="12" r="9"/><path d="m10 8 6 4-6 4z"/>',
  play: '<path d="m9 6 10 6-10 6z"/>',
  sticker:
    '<path d="M20 14V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h8z"/><path d="M14 20v-4a2 2 0 0 1 2-2h4M8 9h.01M14 9h.01M8 13c1 1 2 1.5 3 1.5"/>',
  document:
    '<path d="M13 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V10zM13 3v7h7M8 14h8m-8 3h8"/>',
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
function attachmentGlyph(kind) {
  return ({
    photo: "gallery",
    video: "video",
    live_photo: "video",
    animation: "video",
    voice: "voice",
    video_note: "video_note",
    audio: "audio",
    document: "document",
    sticker: "sticker",
  })[kind] || "file";
}
const attachmentName = (kind) => COPY.ATTACHMENT_TYPES[kind] || COPY.ATTACHMENT;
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
let COPY, numbers, reportClock;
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
  urls: new Map(),
  lastActivity: Date.now(),
  activityPing: 0,
  newEvents: 0,
  epoch: 0,
  statsDays: "30",
  statsGroup: "day",
  statsStart: "",
  statsEnd: "",
  feedStart: "",
  feedEnd: "",
  showSearch: false,
  showChatFilter: false,
  counts: {},
  viewError: null,
  reads: new AbortController(),
};
function setLanguage(language) {
  const locale = normalizeLanguage(language);
  if (COPY && locale !== S.lang) clearToast();
  if (!numbers || locale !== S.lang) {
    numbers = new Intl.NumberFormat(locale === "en" ? "en-US" : "ru-RU");
  }
  S.lang = locale;
  COPY = catalogs[S.lang];
  document.documentElement.lang = S.lang;
  document.title = COPY.PAGE_TITLE;
  showTaskProgress();
}
const fmt = (number) => numbers.format(number || 0);
function formatStamp(stamp, field) {
  const timezone = S.owner?.timezone_name;
  const locale = S.lang === "en" ? "en-GB" : "ru-RU";
  const timeZone = timezone || "UTC";
  const key = locale + ":" + timeZone;
  if (reportClock?.key !== key) {
    const clock = { hour: "2-digit", minute: "2-digit", timeZone };
    reportClock = {
      key,
      time: new Intl.DateTimeFormat(locale, clock),
      fullTime: new Intl.DateTimeFormat(locale, {
        ...clock,
        day: "numeric",
        month: "short",
      }),
      date: new Intl.DateTimeFormat(locale, {
        day: "numeric",
        month: "long",
        year: "numeric",
        timeZone,
      }),
    };
  }
  const offset = timezone ? 0 : (S.owner?.utc_offset || 0) * 60;
  return reportClock[field].format((stamp + offset) * 1000);
}
const time = (stamp, full = false) =>
  stamp ? formatStamp(stamp, full ? "fullTime" : "time") : "";
const date = (stamp) => formatStamp(stamp, "date");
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
const startupMarkup = root.innerHTML;
const modal = document.querySelector("#modal");
let toastTimer, searchTimer;
let viewRequest, pollRequest, chatsRequest, timezoneRequest, statisticsView;
let pageObserver, thumbnailReads, detailRequest, mediaViewer;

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
    const method = options.method || "GET";
    const signal = options.signal ||
      (method === "GET" ? S.reads.signal : undefined);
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
      method,
      headers,
      body,
      credentials: "omit",
      cache: "no-store",
      signal,
    });
    const data = await response.json().catch(() => null);
    if (epoch !== S.epoch || signal?.aborted) {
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
  async media(id, {
    preview,
    head,
    maxBytes = VIEWER_BYTES,
    signal = S.reads.signal,
  } = {}) {
    const epoch = S.epoch;
    const response = await fetch(
      `/api/media/${id}/${preview ? "preview" : "file"}`,
      {
        method: head ? "HEAD" : "GET",
        headers: { Authorization: `Bearer ${S.token}` },
        cache: "no-store",
        credentials: "omit",
        signal,
      },
    );
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      if (epoch !== S.epoch || signal.aborted) {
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
    if (epoch !== S.epoch || signal.aborted) {
      await response.body?.cancel().catch(() => {});
      throw new DOMException("Stale response", "AbortError");
    }
    if (head || response.status === 204) return null;
    const blob = await boundedMediaBlob(response, maxBytes);
    if (epoch !== S.epoch || signal.aborted) {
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
function fitViewport() {
  const viewport = window.visualViewport;
  if (!viewport) return;
  const style = document.documentElement.style;
  style.setProperty("--visible-height", `${viewport.height}px`);
  style.setProperty("--visible-top", `${viewport.offsetTop}px`);
  document.documentElement.toggleAttribute(
    "data-keyboard",
    innerHeight - viewport.height > 100 &&
      document.activeElement?.matches("input:not([type=checkbox]), textarea"),
  );
}
function clearPrivate() {
  resetReads();
  taskActions.clear();
  showTaskProgress();
  clearToast();
  S.items = [];
  S.chats = [];
  S.stats = null;
  S.openMessage = null;
  S.owner = null;
  S.meta = null;
  S.counts = {};
  S.viewError = null;
  S.cursor = S.cursorBefore = null;
  S.newEvents = 0;
  S.query = "";
  if (modal.open) modal.close();
  document.querySelector("#modal-content").textContent = "";
}
function stopViewReads() {
  viewRequest?.controller.abort();
  viewRequest = null;
  pollRequest?.abort();
  pollRequest = null;
}
function resetReads() {
  S.epoch++;
  closeMediaViewer();
  clearTimeout(searchTimer);
  stopViewReads();
  detailRequest?.abort();
  detailRequest = null;
  S.reads.abort();
  S.reads = new AbortController();
  pageObserver?.disconnect();
  stopThumbnailReads();
  chatsRequest = timezoneRequest = null;
  for (const id of S.urls.keys()) dropMedia(id);
}
function showLogin(
  message = COPY.OPEN_THIS_APP_USING_THE_BUTTON_IN_THREADDOCK,
  failure = false,
) {
  root.innerHTML =
    `<div class="boot"><div class="lock-card panel"><div class="brand-symbol">t<span>·</span></div><h1>ThreadDock</h1>
    ${
      failure
        ? statePanel(
          "load-error",
          COPY.LOAD_FAILED_TITLE,
          message,
          retryButton("retry-login"),
        )
        : `<p>${e(message)}</p>`
    }</div></div>`;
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
    <p class="activation-error form-error" role="alert" hidden></p>
  </form></div>`;
}
async function loadChats() {
  if (chatsRequest) return chatsRequest;
  const query = new URLSearchParams({ summary: "1" });
  if (S.chat) query.set("chat", S.chat);
  const request = api.request(`/api/chats?${query}`);
  chatsRequest = request;
  try {
    const data = await request;
    S.chats = data.items;
    return data;
  } finally {
    if (chatsRequest === request) chatsRequest = null;
  }
}
async function bootstrap(meta) {
  S.meta = meta || await api.request("/api/session");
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
  S.lastActivity = Date.now();
  S.zoneSynced = false;
  if (S.chat) {
    const chats = await loadChats();
    S.chat = chats.selected_chat ?? S.chat;
  } else {
    loadChats().then(() => {
      for (
        const filter of document.querySelectorAll("#archive-chat, #stats-chat")
      ) {
        filter.innerHTML = chatOptions();
      }
    }).catch(fail);
  }
  if (await load(false) === false) return;
  await openPendingMessage();
}
async function openPendingMessage() {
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
  root.innerHTML = startupMarkup;
  root.querySelector("[role=status]").setAttribute("aria-label", COPY.LOADING);
  try {
    const auth = await api.request("/api/auth", {
      method: "POST",
      body: { init_data: tg?.initData || "", include_session: true },
    });
    S.token = auth.token;
    S.csrf = auth.csrf;
    setLanguage(auth.language || S.lang);
    S.locked = auth.locked;
    Object.assign(S, {
      view: "feed",
      chat: 0,
      mode: "all",
      statsDays: "30",
      statsGroup: "day",
      statsStart: "",
      statsEnd: "",
      feedStart: "",
      feedEnd: "",
      showSearch: false,
      showChatFilter: false,
    });
    const initial = Number(new URLSearchParams(location.search).get("chat"));
    if (Number.isSafeInteger(initial) && initial > 0) {
      S.chat = initial;
      S.view = "feed";
    }
    const focused = Number(new URLSearchParams(location.search).get("message"));
    S.pendingMessage = Number.isSafeInteger(focused) && focused > 0
      ? focused
      : 0;
    await bootstrap(auth.session);
  } catch (error) {
    if (error.name !== "AbortError") {
      showLogin(
        error instanceof UserError ? error.message : COPY.LOAD_FAILED_HELP,
        true,
      );
    }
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
    }" ${S.view === key ? 'aria-current="page"' : ""}>${icon(key)}<span>${
      e(label)
    }</span></button>`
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
  }${
    S.owner.has_pin
      ? `<button class="icon-button" data-action="lock" aria-label="${
        e(COPY.LOCK_APP)
      }">${icon("lock")}</button>`
      : ""
  }</div></header>
    ${
    S.view !== "settings" && !S.viewError ? statusBanner() : ""
  }${content}</main>
    <nav class="bottom-nav" aria-label="${
    e(COPY.MAIN_NAVIGATION)
  }">${navButtons()}</nav></div>`;
  watchPagination();
  if (tg?.BackButton) S.chat ? tg.BackButton.show() : tg.BackButton.hide();
  loadThumbnails();
}
function watchPagination() {
  pageObserver?.disconnect();
  const sentinel = document.querySelector("#more-sentinel");
  if (!sentinel || !window.IntersectionObserver) return;
  pageObserver = new IntersectionObserver((entries) => {
    if (entries.some((entry) => entry.isIntersecting)) {
      pageObserver.disconnect();
      load(true)?.catch(fail);
    }
  }, { rootMargin: "100px" });
  pageObserver.observe(sentinel);
}
function statusBanner() {
  const missing = S.meta.connections?.every((connection) =>
    !connection.enabled
  );
  if (!S.owner.paused && !missing) return "";
  const title = missing ? COPY.CONNECTION_MISSING : COPY.ARCHIVE_PAUSED;
  const description = missing ? COPY.CONNECTION_HELP : COPY.PAUSED_DESCRIPTION;
  return `<div class="connection-banner">${icon("shield")}<div><strong>${
    e(title)
  }</strong><p>${
    e(description)
  }</p></div><button class="button" data-action="nav" data-view="settings">${
    e(missing ? COPY.CONNECTION_ACTION : COPY.SET_UP)
  }</button></div>`;
}
function filterBar() {
  const labels = [
    ["all", COPY.ALL_EVENTS],
    ...Object.keys(eventGlyph).map((kind) => [kind, COPY.EVENT_NAMES[kind]]),
    ["favorites", COPY.FAVORITES],
  ];
  return `<div class="filters" role="group" aria-label="${e(COPY.FILTERS)}">${
    labels.map(([key, label]) =>
      `<button class="filter ${
        S.mode === key ? "active" : ""
      }" data-action="filter" data-mode="${key}" aria-pressed="${
        S.mode === key
      }">${e(label)}${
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
  } aria-label="${e(COPY.CONVERSATION)}">${chatOptions()}</select>
    ${
    S.chat
      ? `<button class="icon-button" data-action="chat-settings" aria-label="${
        e(COPY.SETTINGS)
      }">${icon("settings")}</button>`
      : ""
  }
  </div><form id="feed-period" class="feed-period" ${
    !S.showChatFilter && !S.feedStart ? "hidden" : ""
  }>
    ${dateField(COPY.STATS_FROM, "feed-start", S.feedStart)}
    ${dateField(COPY.STATS_TO, "feed-end", S.feedEnd)}
    <button class="button" type="submit">${e(COPY.STATS_APPLY)}</button>
    ${
    S.feedStart
      ? `<button class="button subtle" type="button" data-action="clear-feed-dates">${
        e(COPY.FEED_CLEAR_DATES)
      }</button>`
      : ""
  }
  </form>`;
}
function chatOptions() {
  return `<option value="0">${e(COPY.ALL_CHATS)}</option>${
    S.chats.map((chat) =>
      `<option value="${chat.id}" ${S.chat === chat.id ? "selected" : ""}>${
        e(chatLabel(chat.title, chat.username))
      }</option>`
    ).join("")
  }`;
}
function empty(
  title = COPY.NOTHING_HERE_YET,
  description =
    COPY.EVENTS_APPEAR_AFTER_THE_BOT_RECEIVES_MESSAGES_FROM_CONNECTED_CHATS,
) {
  return statePanel("empty", title, description);
}
function statePanel(kind, title, description, actions = "") {
  const tag = kind === "media-unavailable"
    ? "h3"
    : kind === "empty-stats"
    ? "h4"
    : "h2";
  return `<section class="view-state" data-state="${kind}" ${
    kind === "load-error" ? 'role="alert"' : ""
  }>
    <${tag}>${e(title)}</${tag}>${
    description ? `<p>${e(description)}</p>` : ""
  }${actions}</section>`;
}
function retryButton(action) {
  return `<button class="button" type="button" data-action="${action}">${
    e(COPY.RETRY)
  }</button>`;
}
function more() {
  return S.cursor
    ? `<div class="load-more" id="more-sentinel"><button class="button subtle" data-action="more">${
      e(COPY.LOAD_MORE)
    }</button></div>`
    : "";
}
const eventDay = (item) => date(item.occurred_at || item.sent_at);
function feedGroups(items) {
  const groups = [];
  const today = date(Date.now() / 1000),
    yesterday = date(Date.now() / 1000 - 86400);
  for (const item of items) {
    const day = eventDay(item);
    if (groups.at(-1)?.day !== day) groups.push({ day, items: [] });
    groups.at(-1).items.push(item);
  }
  return groups.map(({ day, items }) =>
    `<div class="day-divider">${
      e(day === today ? COPY.TODAY : day === yesterday ? COPY.YESTERDAY : day)
    }</div>
     <div class="feed-day">${items.map(eventRow).join("")}</div>`
  ).join("");
}
function eventRow(item) {
  const stamp = item.occurred_at ?? item.sent_at;
  const kind = item.kind || item.category;
  const category = item.category || kind;
  const label = S.query ? COPY.SEARCH_RESULTS : ({
    edited: COPY.MESSAGE_EDITED,
    deleted: COPY.MESSAGE_DELETED,
    unknown_deleted: COPY.MESSAGE_DELETED,
    profile: COPY.PROFILE_CHANGED,
    reply_media: COPY.REPLY_MEDIA,
    protected_media: COPY.PROTECTED_ATTACHMENT,
  })[kind] || COPY.EVENT_NAMES[category] || COPY.SERVICE_MESSAGE;
  const glyph = S.query ? "chats" : ({
    unknown_deleted: "trash",
    reply_media: "file",
    protected_media: "file",
  })[kind] || eventGlyph[category] || "chats";
  const chat = S.chats.find(({ id }) => id === item.chat_id);
  const name = chatLabel(
    item.chat_title || chat?.title || COPY.CONVERSATION,
    item.username ?? chat?.username,
  );
  const attachments = (item.media_kinds ?? []).map(attachmentName).join(" · ");
  const excerpt = item.match_text || item.body || item.match_filenames ||
    (kind === "unknown_deleted"
      ? COPY.UNKNOWN_MESSAGE
      : kind === "profile"
      ? COPY.PROFILE_UPDATE
      : attachments
      ? ""
      : COPY.SERVICE_MESSAGE);
  return `<div class="event-entry"><button class="event-row" data-action="event-details" data-id="${item.id}">
    <span class="event-avatar avatar c${
    (item.chat_id || 0) % 5
  }"><span aria-hidden="true">${
    e(initials(name))
  }</span><span class="event-mark ${e(S.query ? "search" : kind)}" title="${
    e(label)
  }"><span class="sr-only">${e(label)}</span>${icon(glyph)}</span></span>
    <span class="event-main"><span class="event-line"><strong>${
    e(name)
  }</strong><time datetime="${new Date(stamp * 1000).toISOString()}">${
    time(stamp)
  }</time></span>
    ${excerpt ? `<span class="event-text">${e(excerpt)}</span>` : ""}${
    attachments
      ? `<span class="event-attachment-type">${e(attachments)}</span>`
      : ""
  }</span>
    ${
    item.favorite
      ? `<span class="event-star" title="${e(COPY.FAVORITES)}">${
        icon("star")
      }</span>`
      : ""
  }
    </button></div>`;
}
function newEventsButton() {
  return S.newEvents
    ? `<button class="new-events" data-action="refresh">${e(COPY.REFRESH)} · ${
      fmt(S.newEvents)
    }</button>`
    : "";
}
function renderFeed() {
  const emptyFeed = S.query
    ? statePanel(
      "no-results",
      COPY.NO_RESULTS,
      COPY.TRY_ANOTHER_WORD_OR_FILTER,
      `<button class="button" type="button" data-action="clear-search">${
        e(COPY.CLEAR_SEARCH)
      }</button>`,
    )
    : empty(
      COPY.NOTHING_HERE_YET,
      S.feedStart ? COPY.FEED_NO_FILTERED_EVENTS : undefined,
    );
  shell(
    `${filterBar()}<section class="archive-feed"><div id="new-events">${newEventsButton()}</div>
    <div class="feed">${
      S.items.length ? feedGroups(S.items) : emptyFeed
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
function galleryCard(media) {
  return `<article class="media-card"><button class="media-preview" data-action="media" data-id="${media.id}" aria-label="${
    e(media.filename)
  }" id="preview-${media.id}" data-kind="${e(media.kind)}">${
    icon(attachmentGlyph(media.kind))
  }${
    media.status === "ready" && isVideo(media)
      ? '<span aria-hidden="true" class="media-preview-play">' + icon("play") +
        "</span>"
      : ""
  }</button><div class="media-info"><strong>${
    e(media.filename)
  }</strong><small>${e(attachmentName(media.kind))} · ${
    size(media.size)
  }<span>${e(media.chat_title)}</span></small><span class="badge ${
    media.status === "ready" ? "green" : ""
  }">${e(attachmentStatus(media))}</span>${mediaLabels(media)}${
    media.protected || (media.ephemeral && media.status !== "ready")
      ? ""
      : `<button class="text-button" data-action="send-media" data-id="${media.id}">${
        e(COPY.SEND_TO_TELEGRAM)
      }</button>`
  }</div></article>`;
}
function renderGallery() {
  shell(
    fill(
      COPY.RENDERGALLERY_TEMPLATE,
      e(COPY.MEDIA),
      S.items.map(galleryCard).join(""),
      S.items.length ? "" : empty(
        COPY.EMPTY_MEDIA_TITLE,
        COPY.EMPTY_MEDIA,
      ),
      more(),
    ),
  );
}
function appendPage(view, items, preceding) {
  const sentinel = document.querySelector("#more-sentinel");
  if (!sentinel) return false;
  if (view === "gallery") {
    const gallery = document.querySelector(".gallery");
    if (!gallery) return false;
    gallery.insertAdjacentHTML("beforeend", items.map(galleryCard).join(""));
  } else {
    const feed = document.querySelector(".feed");
    if (!feed || !preceding) return false;
    const day = eventDay(preceding);
    const nextDay = items.findIndex((item) => eventDay(item) !== day);
    const boundary = nextDay < 0 ? items.length : nextDay;
    feed.lastElementChild.insertAdjacentHTML(
      "beforeend",
      items.slice(0, boundary).map(eventRow).join(""),
    );
    feed.insertAdjacentHTML("beforeend", feedGroups(items.slice(boundary)));
  }
  sentinel.insertAdjacentHTML("afterend", more());
  sentinel.remove();
  watchPagination();
  loadThumbnails(true);
  return true;
}
function dateFieldText(value) {
  return value
    ? new Intl.DateTimeFormat(S.lang === "en" ? "en-GB" : "ru-RU", {
      day: "numeric",
      month: "short",
      year: "numeric",
      timeZone: "UTC",
    }).format(new Date(value + "T12:00:00Z"))
    : COPY.CHOOSE_DATE;
}

function dateField(label, id, value) {
  return `<label class="field">${e(label)}<span class="stats-date-field">
    <input type="date" id="${id}" lang="${S.lang}" value="${e(value)}">
    <span aria-hidden="true">${e(dateFieldText(value))}</span>
  </span></label>`;
}

function statsControls() {
  const conversations = [
    [0, COPY.ALL_CHATS],
    ...S.chats.map((chat) => [chat.id, chatLabel(chat.title, chat.username)]),
  ];
  const periods = [
    ["1", COPY.STATS_24_HOURS],
    ["7", COPY.STATS_7_DAYS],
    ["30", COPY["30_DAYS"]],
    ["90", COPY["90_DAYS"]],
  ];
  const groups = [["hour", COPY.STATS_HOUR], ["day", COPY.STATS_DAY], [
    "week",
    COPY.STATS_WEEK,
  ]];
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
    <label class="field stats-group-field">${
    e(COPY.STATS_GROUP)
  }<select id="stats-group">${options(groups, S.statsGroup)}</select></label>
    ${dateField(COPY.STATS_FROM, "stats-start", S.statsStart)}
    ${dateField(COPY.STATS_TO, "stats-end", S.statsEnd)}
    <button class="button" type="button" data-action="stats-period">${
    e(COPY.STATS_APPLY)
  }</button>
  </div>`;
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

function syncTimezone() {
  if (timezoneRequest) return timezoneRequest;
  if (S.zoneSynced || !S.owner?.timezone_auto) return;
  const timezone = deviceTimezone();
  S.zoneSynced = true;
  if (!timezone || timezone === S.owner.timezone_name) return;
  const request = api.request("/api/settings", {
    method: "PATCH",
    body: { timezone_name: timezone, timezone_auto: true },
  }).then((owner) => {
    S.owner = owner;
  }).catch((error) => {
    if (error.name !== "AbortError") S.zoneSynced = false;
  }).finally(() => {
    if (timezoneRequest === request) timezoneRequest = null;
  });
  timezoneRequest = request;
  return request;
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
  const connected = S.meta.connections?.some((item) => item.enabled);
  const deletion = S.meta.deletion;
  shell(
    fill(
      COPY.RENDERSETTINGS_TEMPLATE_2,
      e(COPY.ARCHIVING),
      connected ? "" : "off",
      connected
        ? e(COPY.CONNECTION_ACTIVE)
        : `<span>${e(COPY.CONNECTION_MISSING)}
          <small class="connection-help">${
          e(COPY.CONNECTION_HELP)
        }</small></span>`,
      toggle("enabled", COPY.ARCHIVING_SETTING),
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
      e(COPY.AUTO_LOCK_TITLE),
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
function renderSkeleton(view) {
  const count = ["stats", "settings"].includes(view) ? 4 : 6;
  shell(
    `${viewControls(view)}
    <div class="skeleton skeleton-${view}" role="status" aria-label="${
      e(COPY.LOADING)
    }">
    <div class="skeleton-shapes" aria-hidden="true">${
      "<i></i>".repeat(count)
    }</div></div>`,
  );
}
function viewControls(view) {
  return view === "stats"
    ? statsControls()
    : view === "feed"
    ? filterBar()
    : "";
}
function render() {
  if (S.locked) return;
  if (S.viewError?.view === S.view) {
    shell(
      viewControls(S.view) + statePanel(
        "load-error",
        COPY.LOAD_FAILED_TITLE,
        S.viewError.message,
        retryButton("retry-view"),
      ),
    );
  } else if (S.view === "settings") renderSettings();
  else if (S.view === "stats") {
    if (statisticsView && S.stats) {
      shell(
        statsControls() + statisticsView.statisticsRenderer(
          S.stats,
          S.lang,
          COPY,
          { e, fmt, chatLabel, timezone: timezoneLabel(S.owner), statePanel },
        ),
      );
    } else renderSkeleton("stats");
  } else if (S.view === "gallery") renderGallery();
  else renderFeed();
}
async function load(append = false, filters) {
  if (!S.owner?.enabled || (append && !S.cursor)) return;
  const { view, chat } = S;
  let path;
  if (view === "stats") path = statsPath(filters);
  else if (view === "settings") path = "/api/session";
  else if (view === "gallery") path = `/api/gallery?chat=${chat}`;
  else path = feedPath();
  if (append) {
    path += `&cursor=${encodeURIComponent(S.cursor)}`;
    if (path.startsWith("/api/events?")) {
      path += "&counts=0";
      if (S.cursorBefore != null) {
        path += `&before=${encodeURIComponent(S.cursorBefore)}`;
      }
    }
  }
  if (viewRequest?.path === path) return viewRequest.promise;
  stopViewReads();
  const controller = new AbortController();
  const request = { path, controller };
  viewRequest = request;
  const signal = controller.signal;
  request.promise = (async () => {
    try {
      if (view === "settings") {
        await syncTimezone();
        if (signal.aborted) return;
        const session = await api.request(path, { signal });
        if (session.locked) {
          showLock();
          return;
        }
        S.meta = session;
        S.owner = session.owner;
      } else if (view === "stats") {
        const [renderer, stats] = await Promise.all([
          import("./statistics.js"),
          Promise.resolve(syncTimezone()).then(() =>
            signal.aborted ? null : api.request(path, { signal })
          ),
        ]);
        if (signal.aborted) return;
        statisticsView = renderer;
        S.stats = stats;
        if (filters) {
          Object.assign(S, {
            chat: filters.chat,
            statsDays: filters.days,
            statsGroup: filters.group,
            statsStart: filters.start,
            statsEnd: filters.end,
          });
        }
      } else {
        if (view === "feed" && S.feedStart) await syncTimezone();
        if (signal.aborted) return;
        const data = await api.request(path, { signal });
        if (signal.aborted) return;
        const preceding = S.items.at(-1);
        S.items = append ? [...S.items, ...data.items] : data.items;
        if (data.counts && !append) S.counts = data.counts;
        S.cursor = data.next_cursor;
        S.cursorBefore = data.next_before ?? null;
        S.newEvents = 0;
        S.viewError = null;
        if (append && appendPage(view, data.items, preceding)) return;
      }
      if (!signal.aborted) {
        S.viewError = null;
        render();
      }
    } catch (error) {
      if (signal.aborted || error.name === "AbortError" || !S.owner?.enabled) {
        return false;
      }
      if (append) throw error;
      S.viewError = {
        view,
        filters,
        message:
          error instanceof UserError && error.message !== COPY.ACTION_FAILED
            ? error.message
            : COPY.LOAD_FAILED_HELP,
      };
      render();
      return false;
    } finally {
      if (viewRequest === request) viewRequest = null;
    }
  })();
  return request.promise;
}
async function navigate(view) {
  if (view === S.view && viewRequest) return;
  if (mediaViewer && modal.open) modal.close();
  closeMediaViewer();
  detailRequest?.abort();
  clearTimeout(searchTimer);
  S.view = view;
  S.viewError = null;
  S.pendingMessage = 0;
  S.chat = 0;
  S.mode = "all";
  S.query = "";
  S.cursor = S.cursorBefore = null;
  S.items = [];
  if (view === "stats") S.stats = null;
  renderSkeleton(view);
  scrollTo(0, 0);
  await load();
}

function feedPath(compact = false) {
  const query = new URLSearchParams({ kind: S.mode, chat: S.chat });
  if (S.query) query.set("q", S.query);
  if (S.feedStart) {
    query.set("date_start", S.feedStart);
    query.set("date_end", S.feedEnd);
  }
  if (compact) query.set("compact", "1");
  return `/api/events?${query}`;
}

function checkDates(start, end) {
  if (Boolean(start) !== Boolean(end) || (start && start > end)) {
    throw new UserError(COPY.INSIGHT_DATE_PAIR);
  }
}
function statsPath({
  chat = S.chat,
  days = S.statsDays,
  group = S.statsGroup,
  start = S.statsStart,
  end = S.statsEnd,
} = {}) {
  checkDates(start, end);
  const query = new URLSearchParams({ chat });
  if (group) query.set("group", group);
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
  closeMediaViewer();
  modal.dataset.view = "";
  delete modal.dataset.media;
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
async function openEvent(id) {
  const event = S.items.find((item) => item.id === id);
  if (!event) return;
  if (event.message_id) {
    await openMessage(event.message_id, event.category, event);
    return;
  }
  detailRequest?.abort();
  S.openMessage = null;
  const name = chatLabel(event.chat_title, event.username);
  const before = event.payload?.before, after = event.payload?.after;
  const profile = (value) => value && chatLabel(value.title, value.username);
  openModal(
    name,
    `<div class="record-header">${e(COPY.PROFILE_UPDATE)} · ${
      time(event.occurred_at, true)
    }</div>
    <dl class="record-details"><div><dt>${e(COPY.BEFORE)}</dt><dd>${
      e(profile(before) || "—")
    }</dd></div>
    <div><dt>${e(COPY.AFTER)}</dt><dd>${
      e(profile(after) || "—")
    }</dd></div></dl>`,
    `<button class="button" data-action="chat" data-id="${event.chat_id}">${
      e(COPY.OPEN_CHAT)
    }</button>
    <button class="button danger" data-action="delete-event" data-id="${event.id}" data-record="0">${
      e(COPY.DELETE_RECORD)
    }</button>`,
  );
  modal.dataset.view = "record";
}
function versionText(version) {
  const parts = version.diff ?? [];
  if (!version.has_previous || !parts.some(({ kind }) => kind !== "same")) {
    return `<pre class="version-text">${e(version.body)}</pre>`;
  }

  const rows = [];
  const hadText = parts.some(({ kind, text }) => kind !== "added" && text);
  const hasText = parts.some(({ kind, text }) => kind !== "removed" && text);
  let removed = [], added = [];
  let before = "", after = "";
  const row = (content, kind, sign, label = "") =>
    `<div class="diff-row ${kind}"><span class="diff-sign" aria-hidden="true">${sign}</span>${
      label ? `<span class="sr-only">${e(label)} </span>` : ""
    }<code>${content}</code></div>`;
  function flush() {
    const shared = before === after;
    if (!shared) {
      removed.push(before);
      added.push(after);
    }
    if (hadText) {
      rows.push(
        ...removed.map((line) => row(line, "removed", "−", COPY.DIFF_REMOVED)),
      );
    }
    if (hasText) {
      rows.push(
        ...added.map((line) => row(line, "added", "+", COPY.DIFF_ADDED)),
      );
    }
    if (shared) rows.push(row(before, "context", ""));
    before = after = "";
    removed = [];
    added = [];
  }
  for (const { kind, text } of parts) {
    const lines = text.split("\n");
    for (const [index, line] of lines.entries()) {
      if (index && kind === "same") flush();
      if (kind === "removed") {
        if (index) {
          removed.push(before);
          before = "";
        }
        if (line) before += `<del>${e(line)}</del>`;
      } else if (kind === "added") {
        if (index) {
          added.push(after);
          after = "";
        }
        if (line) after += `<ins>${e(line)}</ins>`;
      } else {
        const content = e(line);
        before += content;
        after += content;
      }
    }
  }
  flush();
  return `<div class="version-diff">${rows.join("")}</div>`;
}
async function openMessage(id, category, event) {
  closeMediaViewer();
  detailRequest?.abort();
  const controller = new AbortController();
  detailRequest = controller;
  const message = await api.request(`/api/messages/${id}`, {
    signal: controller.signal,
  });
  if (controller.signal.aborted) return;
  const name = chatLabel(message.chat_title, message.chat_username);
  S.openMessage = message;
  const kind = category || message.category || message.kind;
  const label = COPY.EVENT_NAMES[kind] || COPY.SERVICE_MESSAGE;
  const body = event?.body ?? message.body;
  const sender = message.outgoing
    ? COPY.FEED_FROM_YOU
    : message.sender_id
    ? name
    : "";
  const changes = (message.versions || []).filter((version) => version.edited);
  const history = changes.map((version, index) =>
    `<section class="version"><small>${e(COPY.VERSION_PREFIX)}${index + 1} · ${
      time(version.changed_at, true)
    }</small>${
      version.has_previous
        ? ""
        : `<p class="muted">${e(COPY.PREVIOUS_UNAVAILABLE)}</p>`
    }${versionText(version)}${
      version.attachments?.length
        ? `<small>${e(version.attachments.join(", "))}</small>`
        : ""
    }</section>`
  ).join("");
  const attachments =
    (message.media || []).map((media) =>
      `<button class="media-attachment" data-action="media" data-id="${media.id}" data-kind="${
        e(media.kind)
      }">${icon(attachmentGlyph(media.kind))}<span>${e(media.filename)}<small>${
        e(attachmentName(media.kind))
      } · ${e(attachmentStatus(media))}</small></span>${icon("arrow")}</button>`
    ).join("") + (message.unavailable_media || []).map((media) =>
      `<div class="media-attachment unavailable" data-kind="${e(media.kind)}">${
        icon(attachmentGlyph(media.kind))
      }
    <span>${e(media.filename)}<small>${e(attachmentName(media.kind))} · ${
        e(COPY.MEDIA_UNAVAILABLE)
      }</small></span></div>`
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
      time(event?.occurred_at ?? message.sent_at, true)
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
        } · ${changes.length}</h3>${history}`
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
  <div class="record-actions"><button class="danger" data-action="${
      event ? "delete-event" : "delete-message"
    }"
    data-id="${event?.id ?? id}" data-record="1">${icon("trash")}${
      e(COPY.DELETE_RECORD)
    }</button></div><p class="record-note">${e(COPY.ARCHIVE_COPY_NOTE)}</p>`;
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
function dropMedia(id) {
  const cached = S.urls.get(id);
  if (cached) URL.revokeObjectURL(cached.url);
  S.urls.delete(id);
}
async function getThumbnail(media, signal) {
  const cached = S.urls.get(media.id);
  if (cached) {
    S.urls.delete(media.id);
    S.urls.set(media.id, cached);
    return cached;
  }
  const blob = await api.media(media.id, {
    preview: isVideo(media),
    signal,
    maxBytes: THUMBNAIL_BYTES,
  });
  if (!blob) return null;
  // Thumbnails never store bytes requested for the full-media viewer.
  if (S.urls.has(media.id)) return S.urls.get(media.id);
  const resource = {
    url: URL.createObjectURL(blob),
    type: blob.type,
    bytes: blob.size,
  };
  S.urls.set(media.id, resource);
  let bytes = [...S.urls.values()].reduce(
    (total, item) => total + item.bytes,
    0,
  );
  for (const [id, cached] of S.urls) {
    if (bytes <= 24 * 1024 * 1024 && S.urls.size <= 48) break;
    if (id === media.id || (modal.open && modal.dataset.media === id)) {
      continue;
    }
    dropMedia(id);
    bytes -= cached.bytes;
  }
  return resource;
}
function isVideo(media) {
  return media.mime_type?.startsWith("video/") ||
    ["video", "live_photo", "video_note"].includes(media.kind);
}
function mediaLabels(media) {
  return [
    media.protected && media.status === "ready"
      ? COPY.PROTECTED_ATTACHMENT
      : "",
    media.ephemeral ? COPY.MEDIA_EPHEMERAL : "",
  ].filter(Boolean).map((text) =>
    `<span class="badge media-tag">${e(text)}</span>`
  ).join("");
}
function mediaImage(target, resource) {
  if (!target?.isConnected || !resource?.type.startsWith("image/")) return;
  const image = new Image();
  image.src = resource.url;
  image.alt = "";
  image.decoding = "async";
  const play = target.querySelector(".media-preview-play");
  if (play) target.replaceChildren(image, play);
  else target.replaceChildren(image);
}
function showUnavailableMedia(media, message) {
  const actions = media.protected || media.status === "protected" ||
      media.status === "pending"
    ? ""
    : media.ephemeral
    ? fill(COPY.RETRY_MEDIA_SAVE, media.id, e(COPY.RETRY_SAVING))
    : fill(
      COPY.PREVIEWMEDIA_TEMPLATE,
      media.id,
      e(COPY.SEND_TO_TELEGRAM),
      media.id,
    );
  const title = media.status === "pending"
    ? COPY.SAVING_FILE
    : media.status === "remote" && !media.ephemeral
    ? COPY.IN_TELEGRAM
    : COPY.MEDIA_COPY_TITLE;
  openModal(
    media.filename,
    statePanel("media-unavailable", title, title === message ? "" : message),
    actions,
  );
}
function closeMediaViewer() {
  const viewer = mediaViewer;
  if (!viewer) return;
  mediaViewer = null;
  viewer.controller.abort();
  stopPlayback(viewer.element);
  viewer.stage.replaceChildren();
  viewer.download?.removeAttribute("href");
  if (viewer.url) URL.revokeObjectURL(viewer.url);
}
async function previewMedia(id) {
  if (S.locked) return;
  const media = S.items.find((item) => item.id === id) ||
    S.openMessage?.media?.find((item) => item.id === id);
  if (!media || !/^[a-f0-9]{32}$/.test(id)) {
    toast(COPY.MEDIA_UNAVAILABLE);
    return;
  }
  detailRequest?.abort();
  if (media.status !== "ready") {
    showUnavailableMedia(
      media,
      media.ephemeral && media.status !== "pending"
        ? COPY.MEDIA_EPHEMERAL_NO_COPY
        : attachmentStatus(media),
    );
    return;
  }
  const viewOnly = Boolean(media.protected || media.ephemeral);
  const send = viewOnly
    ? ""
    : `<button class="button primary" data-action="send-media" data-id="${id}">${
      e(COPY.SEND_TO_TELEGRAM)
    }</button>`;
  const download = viewOnly || isVideo(media)
    ? ""
    : `<a class="button" data-media-download download="${
      e(media.filename)
    }" hidden>${e(COPY.DOWNLOAD_ATTACHMENT)}</a>`;
  const tentativeVideo = isVideo(media),
    tentativeType = playbackKind(media.mime_type);
  const round = media.kind === "video_note";
  const stageClass = round
    ? " archive-media-circle"
    : tentativeVideo
    ? " archive-media-video"
    : "";
  openModal(
    media.filename,
    `<div class="archive-media-stage${stageClass}">${
      icon(attachmentGlyph(media.kind))
    }</div>
    <p class="archive-media-status" role="status">${e(COPY.MEDIA_LOADING)}</p>
    <div class="archive-media-meta"><p>${e(attachmentName(media.kind))} · ${
      e(size(media.size))
    }</p>${mediaLabels(media)}</div>`,
    download + send,
  );
  modal.dataset.view = "media";
  modal.dataset.media = id;
  const controller = new AbortController();
  const viewer = {
    controller,
    stage: modal.querySelector(".archive-media-stage"),
    download: modal.querySelector("[data-media-download]"),
  };
  detailRequest = controller;
  mediaViewer = viewer;
  const { signal } = controller;
  const status = modal.querySelector(".archive-media-status");
  const alive = () => mediaViewer === viewer && modal.open && !signal.aborted;
  const report = (message) => {
    status.textContent = message;
    viewer.stage.removeAttribute("aria-busy");
  };
  viewer.stage.setAttribute("aria-busy", "true");
  if (Number(media.size) > VIEWER_BYTES) {
    report(COPY.MEDIA_TOO_LARGE_TO_VIEW);
    return;
  }
  if (
    viewOnly && !tentativeVideo && tentativeType === "file" && media.mime_type
  ) {
    report(COPY.MEDIA_FORMAT_UNSUPPORTED);
    return;
  }
  if (tentativeVideo && S.urls.has(id)) {
    mediaImage(viewer.stage, S.urls.get(id));
  }
  const controls = tentativeVideo || tentativeType === "audio"
    ? loadPlaybackControls()
    : null;
  try {
    const blob = await api.media(id, { signal });
    if (!alive()) return;
    if (!blob) {
      report(COPY.MEDIA_COPY_UNAVAILABLE);
      return;
    }
    const kind = playbackKind(blob.type);
    if (kind === "file" && !viewer.download) {
      report(COPY.MEDIA_FORMAT_UNSUPPORTED);
      return;
    }
    viewer.url = URL.createObjectURL(blob);
    if (viewer.download) {
      viewer.download.href = viewer.url;
      viewer.download.hidden = false;
    }
    if (kind === "image") {
      const image = new Image();
      viewer.element = image;
      image.className = "full-media";
      image.alt = media.filename;
      image.decoding = "async";
      image.addEventListener("error", () => {
        image.remove();
        report(COPY.MEDIA_FORMAT_UNSUPPORTED);
      }, { once: true, signal });
      image.src = viewer.url;
      viewer.stage.replaceChildren(image);
      report("");
    } else if (kind === "video" || kind === "audio") {
      const enhanced = await controlsWithin(controls ?? loadPlaybackControls());
      if (!alive()) return;
      const element = preparePlayback(media, kind, viewer.url, {
        signal,
        onError: () => {
          stopPlayback(element);
          viewer.stage.replaceChildren();
          report(COPY.MEDIA_FORMAT_UNSUPPORTED);
        },
      });
      viewer.element = element;
      viewer.stage.classList.toggle(
        "archive-media-video",
        kind === "video" && !round,
      );
      viewer.stage.classList.toggle("archive-media-audio", kind === "audio");
      showPlayback(viewer.stage, element, kind, S.lang, enhanced);
      report("");
    } else {
      report(COPY.MEDIA_DOCUMENT_VIEW);
    }
  } catch (error) {
    if (!alive()) return;
    report(
      error instanceof MediaTooLarge
        ? COPY.MEDIA_TOO_LARGE_TO_VIEW
        : error instanceof UserError
        ? error.message
        : COPY.MEDIA_COPY_UNAVAILABLE,
    );
  }
}
function stopThumbnailReads() {
  thumbnailReads?.observer.disconnect();
  thumbnailReads?.controller.abort();
  thumbnailReads = null;
}
function loadThumbnails(append = false) {
  if (!append) stopThumbnailReads();
  if (S.view !== "gallery" || !window.IntersectionObserver) return;
  if (!thumbnailReads) {
    const controller = new AbortController();
    const candidates = new Map();
    const observed = new WeakSet();
    const pending = new Set();
    let active = 0;
    const drain = () => {
      for (const target of pending) {
        if (controller.signal.aborted || active >= 2) return;
        pending.delete(target);
        observer.unobserve(target);
        const media = candidates.get(target.dataset.id);
        if (!media || !target.isConnected) continue;
        active++;
        getThumbnail(media, controller.signal)
          .then((resource) => {
            if (!controller.signal.aborted) mediaImage(target, resource);
          }).catch(() => {}).finally(() => {
            active--;
            drain();
          });
      }
    };
    const observer = new IntersectionObserver((entries) => {
      for (const { target, isIntersecting } of entries) {
        if (isIntersecting) pending.add(target);
        else pending.delete(target);
      }
      drain();
    }, { rootMargin: "160px" });
    thumbnailReads = { controller, candidates, observed, observer };
  }
  const { candidates, observed, observer } = thumbnailReads;
  for (const media of S.items) {
    if (
      media.status === "ready" &&
      ((media.kind === "photo" && media.size <= THUMBNAIL_BYTES) ||
        isVideo(media))
    ) {
      candidates.set(media.id, media);
    }
  }
  document.querySelectorAll(".gallery .media-preview").forEach((target) => {
    if (!observed.has(target) && candidates.has(target.dataset.id)) {
      observed.add(target);
      observer.observe(target);
    }
  });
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
      dropMedia(id);
      try {
        await api.media(id, { head: true });
      } catch {
        if (epoch === S.epoch) toast(COPY.MEDIA_COPY_UNAVAILABLE);
        return;
      }
      const attachment = S.openMessage?.media?.find((item) => item.id === id);
      if (attachment) attachment.status = "ready";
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
    if (action === "retry-login") await boot();
    else if (action === "retry-view") {
      const filters = S.viewError?.filters;
      renderSkeleton(S.view);
      if (await load(false, filters) !== false) await openPendingMessage();
    } else if (action === "clear-search") {
      clearTimeout(searchTimer);
      S.query = "";
      S.cursor = null;
      if (await load() !== false) {
        document.querySelector("#global-search")?.focus();
      }
    } else if (action === "nav") await navigate(button.dataset.view);
    else if (action === "feed-search") {
      S.showSearch = !S.showSearch;
      render();
      if (S.showSearch) document.querySelector("#global-search")?.focus();
    } else if (action === "feed-filters") {
      S.showChatFilter = !S.showChatFilter;
      render();
    } else if (action === "clear-feed-dates") {
      S.feedStart = S.feedEnd = "";
      S.cursor = null;
      await load();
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
      await loadChats();
      await load();
    } else if (action === "event-details") {
      await openEvent(Number(button.dataset.id));
    } else if (action === "favorite") {
      await api.request(`/api/messages/${button.dataset.id}/favorite`, {
        method: "POST",
        body: { value: button.dataset.value === "1" },
      });
      if (modal.open) modal.close();
      await load();
    } else if (action === "close-modal") {
      closeMediaViewer();
      detailRequest?.abort();
      modal.close();
    } else if (action === "export") exportModal();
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
      const group = document.querySelector("#stats-group").value;
      const chat = Number(document.querySelector("#stats-chat").value);
      button.disabled = true;
      try {
        await load(false, { chat, days, group, start, end });
      } finally {
        button.disabled = false;
      }
    } else if (action === "stats-filters") {
      document.querySelector("#stats-days")?.focus();
    } else if (action === "stats-chat") {
      const chat = Number(button.dataset.id);
      if (chat !== S.chat) {
        await load(false, {
          chat,
          days: S.statsDays,
          group: S.statsGroup,
          start: S.statsStart,
          end: S.statsEnd,
        });
        document.querySelector("#stats-chat")?.focus();
        scrollTo(0, 0);
      }
    } else if (action === "calendar-day") {
      const calendar = button.closest(".dashboard-calendar");
      calendar.querySelector('[data-action="calendar-day"][tabindex="0"]')
        ?.setAttribute("tabindex", "-1");
      button.tabIndex = 0;
      calendar.querySelector('[aria-pressed="true"]')?.setAttribute(
        "aria-pressed",
        "false",
      );
      button.setAttribute("aria-pressed", "true");
      calendar.querySelector("output").textContent = button.dataset.description;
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

const settingsForms = new Set([
  "storage-form",
  "notification-form",
  "keyword-form",
  "chat-settings-form",
  "pin-form",
  "vault-form",
  "unlock-form",
]);
function showFormError(form, message) {
  let notice = form.querySelector(".form-error");
  if (!notice) {
    notice = document.createElement("p");
    notice.className = "form-error";
    notice.setAttribute("role", "alert");
    form.append(notice);
  }
  notice.textContent = message;
  notice.hidden = false;
}
document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  event.preventDefault();
  const data = new FormData(form);
  const button = form.querySelector("button[type=submit],button:not([type])");
  if (button?.disabled) return;
  const notice = form.querySelector(".form-error");
  if (notice) notice.hidden = true;
  if (button) button.disabled = true;
  try {
    if (form.id === "feed-period") {
      const start = form.querySelector("#feed-start").value;
      const end = form.querySelector("#feed-end").value;
      checkDates(start, end);
      S.feedStart = start;
      S.feedEnd = end;
      S.cursor = null;
      await load();
    } else if (form.id === "activate-archive") {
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
      await bootstrap({ ...S.meta, owner: S.owner });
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
      await loadChats();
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
        resetReads();
        S.items = [];
        S.cursor = S.cursorBefore = null;
        if (!modal.open) {
          S.openMessage = null;
          document.querySelector("#modal-content").textContent = "";
        }
        S.meta.deletion = result;
        const epoch = S.epoch;
        S.stats = null;
        renderSkeleton(S.view);
        try {
          await loadChats().catch(fail);
          if (epoch !== S.epoch) return;
          if (await load() === false) {
            toast(COPY.DELETION_REFRESH_FAILED);
            return;
          }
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
    } else if (
      form.isConnected && settingsForms.has(form.id) &&
      error.name !== "AbortError"
    ) {
      showFormError(
        form,
        error instanceof UserError && error.message !== COPY.ACTION_FAILED
          ? error.message
          : COPY.SAVE_FAILED_HELP,
      );
    } else {
      fail(error);
    }
  } finally {
    if (button) button.disabled = false;
  }
});

document.addEventListener("input", (event) => {
  if (event.target.dataset.chart && S.stats) {
    const description = statisticsView.describeBucket(
      S.stats,
      event.target.dataset.chart,
      Number(event.target.value),
      S.lang,
      COPY,
      fmt,
    );
    event.target.nextElementSibling.textContent = description;
    event.target.setAttribute("aria-valuetext", description);
  }
  if (event.target.matches(".stats-date-field input")) {
    event.target.nextElementSibling.textContent = dateFieldText(
      event.target.value,
    );
  }
  if (event.target.id === "global-search") {
    clearTimeout(searchTimer);
    const value = event.target.value;
    S.query = value.trim();
    stopViewReads();
    searchTimer = setTimeout(async () => {
      S.cursor = null;
      try {
        await load();
        const input = document.querySelector("#global-search");
        input?.focus();
        input?.setSelectionRange(S.query.length, S.query.length);
      } catch (error) {
        fail(error);
      }
    }, 350);
  }
});
document.addEventListener("toggle", async (event) => {
  const detail = event.target;
  if (
    !detail.matches?.(".stats-details") || !detail.open || detail.dataset.loaded
  ) return;
  const content = detail.querySelector("[data-stat-details]");
  detail.dataset.loaded = "1";
  content.textContent = COPY.LOADING;
  const controller = new AbortController();
  detailRequest?.abort();
  detailRequest = controller;
  try {
    const data = await api.request(statsPath({ group: "" }), {
      signal: controller.signal,
    });
    if (detail.isConnected) {
      content.innerHTML = statisticsView.statisticsDetails(data, S.lang, COPY, {
        e,
        fmt,
      });
    }
  } catch (error) {
    if (error.name === "AbortError" || !detail.isConnected) return;
    delete detail.dataset.loaded;
    content.textContent = error instanceof UserError
      ? error.message
      : COPY.ACTION_FAILED;
  }
}, true);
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
        input.nextElementSibling.textContent = COPY.CHOOSE_DATE;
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
  if (
    (event.ctrlKey || event.metaKey) && event.key === "k" && S.owner?.enabled &&
    S.view === "feed"
  ) {
    event.preventDefault();
    if (!S.showSearch) {
      S.showSearch = true;
      render();
    }
    document.querySelector("#global-search")?.focus();
    return;
  }
  const cell = event.target.closest?.('[data-action="calendar-day"]');
  if (!cell) return;
  const movement = { ArrowLeft: -7, ArrowRight: 7, ArrowUp: -1, ArrowDown: 1 };
  if (
    !Object.hasOwn(movement, event.key) && !["Home", "End"].includes(event.key)
  ) return;
  const cells = [...cell.parentElement.querySelectorAll("button")];
  const current = cells.indexOf(cell);
  const target = event.key === "Home"
    ? 0
    : event.key === "End"
    ? cells.length - 1
    : Math.max(0, Math.min(cells.length - 1, current + movement[event.key]));
  event.preventDefault();
  cell.tabIndex = -1;
  cells[target].tabIndex = 0;
  cells[target].focus();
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
  if (
    !S.owner.enabled || S.view !== "feed" || S.query || S.viewError ||
    viewRequest ||
    pollRequest
  ) return;
  const controller = new AbortController();
  pollRequest = controller;
  try {
    const { chat, mode } = S;
    const result = await api.request(
      feedPath(true),
      { signal: controller.signal },
    );
    const holder = document.querySelector("#new-events");
    if (!holder || S.mode !== mode || S.chat !== chat || S.query) return;
    const loaded = new Set(S.items.map((item) => item.id));
    const unseen = result.items.filter((item) => !loaded.has(item.id)).length;
    if (unseen !== S.newEvents) {
      S.newEvents = unseen;
      holder.innerHTML = newEventsButton();
    }
  } catch {
    // Background checks leave the current list usable during intermittent failures.
  } finally {
    if (pollRequest === controller) pollRequest = null;
  }
}, 10000);
modal.addEventListener("cancel", () => {
  closeMediaViewer();
  detailRequest?.abort();
});
modal.addEventListener("close", () => {
  if (!modal.open) {
    closeMediaViewer();
    detailRequest?.abort();
  }
  showTaskProgress();
});
window.visualViewport?.addEventListener("resize", fitViewport);
window.visualViewport?.addEventListener("scroll", fitViewport);
document.addEventListener("focusin", fitViewport);
document.addEventListener("focusout", () => requestAnimationFrame(fitViewport));
window.addEventListener("pagehide", (event) => {
  closeMediaViewer();
  if (!event.persisted) return;
  S.token = S.csrf = "";
  clearPrivate();
  showLogin();
});
window.addEventListener("pageshow", (event) => {
  if (event.persisted) boot();
});
tg?.onEvent("themeChanged", telegramColors);
tg?.BackButton?.onClick(() => navigate("feed").catch(fail));
boot();
