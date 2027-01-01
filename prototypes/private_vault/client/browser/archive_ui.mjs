import { versionText } from "./archive_diff.mjs";
import { catalogs } from "../archive_texts.js";
import { ACCOUNT_TIMELINE_WINDOW_PAGES } from "../timeline_page.mjs";
import { archiveCategories, archiveData, calendarKey, matchingEvents } from "./archive_data.mjs";
import { archiveIcon } from "./archive_icons.mjs";
import { dashboard, defaultFilters } from "./archive_dashboard.mjs";
import { metricIndex } from "./archive_metrics.mjs";
import { archivePage, archivePacer, scanArchive } from "./archive_scan.mjs";
import { sameErasure, sameFreshness } from "../stats_cache.mjs";

const tabs = Object.freeze({ feed: "ACTIVITY", gallery: "MEDIA", stats: "STATISTICS", settings: "SETTINGS" });
const eventIcons = Object.freeze({
  deleted: "trash", edited: "edit", view_once: "lock", disappearing: "clock",
  attachment: "file", profile: "settings", new: "chats",
});
const mediaIcons = Object.freeze({ photo: "gallery", live_photo: "video", animation: "video" });
function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

function button(label, className = "button", icon) {
  const node = element("button", className);
  node.type = "button";
  if (icon) node.append(archiveIcon(icon));
  node.append(element("span", className.includes("icon-button") ? "sr-only" : "", label));
  return node;
}

function clock(className, stamp, formatter) {
  const date = new Date(stamp * 1000);
  const node = element("time", className, formatter.format(date));
  node.dateTime = date.toISOString();
  return node;
}

function labeledDate(label, lang, placeholder) {
  const node = element("label", "field", label);
  const input = element("input");
  input.type = "date";
  const wrap = element("span", "stats-date-field"), display = element("span");
  display.setAttribute("aria-hidden", "true");
  input.lang = lang;
  const sync = () => {
    display.textContent = input.value ? new Date(input.value + "T00:00:00").toLocaleDateString(lang) : placeholder;
  };
  sync();
  input.addEventListener("input", sync);
  wrap.append(input, display);
  node.append(wrap);
  return { node, input, sync };
}

// Compare visible media, not per-capture encrypted IDs. A stable source
// key disambiguates replacements with identical names when both sides have it.
function sameVisibleMedia(before, after) {
  return before.length === after.length && before.every((file, index) => {
    const next = after[index];
    if (file.source_media_key && next.source_media_key) return file.source_media_key === next.source_media_key;
    return ["kind", "filename", "mime_type", "size"].every(key => file[key] === next[key]);
  });
}

function initials(value) {
  return value.trim().split(/\s+/).slice(0, 2).map((word) => Array.from(word)[0] ?? "").join("").toUpperCase() || "?";
}

function profile(value) {
  return [value?.title, value?.username ? "@" + value.username : ""].filter(Boolean).join(" · ") || "—";
}

// Uses the old archive's tab/carousel/card classes. All displayed data comes
// from the owner-bound, in-memory Vault timeline. No legacy transport is used.
export function accountArchive(root, el, accessLost, { media, exclude, locale, lock, hasPin, settings, checkFreshness, cache, eraseAttachment }) {
  const frame = element("div", "shell vault-archive-shell");
  const main = element("main", "main");
  const top = element("header", "topbar");
  const title = element("h1");
  const actions = element("div", "top-actions");
  top.append(title, actions);
  const banners = element("div", "vault-archive-banners");
  const connection = element("div", "connection-banner");
  const nav = element("nav", "bottom-nav");
  const pages = Object.fromEntries(Object.keys(tabs).map((key) => [key, element("section", "vault-" + key)]));
  pages.settings.classList.add("settings-grid");
  pages.feed.classList.add("archive-feed");
  const controls = element("div", "filters");
  const searchForm = element("div", "archive-search");
  const searchWrap = element("label", "search-wrap search-global");
  const search = element("input");
  search.id = "global-search";
  search.type = "search";
  search.autocomplete = "off";
  search.spellcheck = false;
  search.maxLength = 200;
  searchWrap.append(archiveIcon("search"), search);
  const chats = element("select");
  chats.id = "archive-chat";
  searchForm.append(searchWrap, chats);
  const feedActions = element("div", "top-actions");
  const dateForm = element("div", "feed-period");
  const hint = element("p", "muted vault-archive-scope");
  const searchAll = button("", "button subtle");
  searchAll.id = "archive-vault-search-all";
  const feed = element("div", "feed");
  feed.id = "archive-vault-feed";
  const gallery = element("div", "gallery");
  const stats = element("div");
  const scanStats = button("", "button subtle");
  scanStats.id = "archive-vault-stats-all";
  const pagination = element("div", "load-more");
  const pageStatus = element("p", "muted");
  pageStatus.setAttribute("role", "status");
  const next = button("", "button subtle");
  next.id = "archive-vault-next";
  const dialog = element("dialog", "vault-archive-record");
  dialog.id = "modal";
  dialog.dataset.view = "record";
  const eraseDialog = element("dialog", "vault-archive-record");
  eraseDialog.id = "vault-media-erase";
  const eraseTitle = element("h2"), eraseHelp = element("p"), eraseStatus = element("p", "setting-result");
  eraseTitle.id = "vault-media-erase-title";
  eraseDialog.setAttribute("aria-labelledby", eraseTitle.id);
  eraseStatus.setAttribute("role", "status");
  const eraseCancel = button("", "button subtle"), eraseConfirm = button("", "button danger");
  eraseDialog.append(eraseTitle, eraseHelp, eraseStatus, eraseCancel, eraseConfirm);
  eraseCancel.onclick = () => eraseDialog.close();
  let eraseSelection, eraseOperation;
  eraseDialog.addEventListener("close", () => { eraseSelection = undefined; eraseOperation?.abort(); });
  eraseDialog.addEventListener("cancel", event => { if (eraseOperation) event.preventDefault(); });
  const details = element("div");
  details.id = "archive-vault-details";
  dialog.append(details);
  pages.feed.append(controls, searchForm, dateForm, feedActions, hint, searchAll, feed);
  pages.gallery.append(gallery);
  pages.stats.append(scanStats, stats);
  pagination.append(pageStatus, next);
  main.append(top, banners, ...Object.values(pages), pagination);
  frame.append(main, nav, dialog, eraseDialog);
  root.append(frame);
  frame.hidden = true;

  let model, request, expiry, from, to;
  let active = "feed", mode = "all", searchOpen = false, filtersOpen = false;
  let more = true, full = false, later = false, selected, status = "", captureState;
  let statsFilter = defaultFilters();
  let summary, activeSearch = "", archiveComplete = false, omitted = false, searchDone = false;
  let statsScan, statsFreshness, statsBase, feedFreshness, cacheController, lastFreshness, renderedStats;
  let chat = "", searchProcessed = 0;
  const pace = archivePacer();
  let projection;
  const galleryCards = new Map();
  function currentData() {
    if (!projection || projection.expires <= Date.now() / 1000) {
      const data = archiveData(model);
      projection = { data, expires: model.expiresSoonest() };
    }
    return projection.data;
  }
  const origins = new Map();
  const copy = () => catalogs[locale()];
  const formats = new Map();
  function format(options) {
    const key = locale() + JSON.stringify(options);
    if (!formats.has(key)) formats.set(key, new Intl.DateTimeFormat(locale(), options));
    return formats.get(key);
  }

  function place(id, target) {
    const node = el(id);
    if (!node) return;
    if (!origins.has(node)) {
      const marker = document.createComment(id);
      node.before(marker);
      origins.set(node, marker);
    }
    target.append(node);
  }

  function build() {
    const c = copy();
    nav.setAttribute("aria-label", c.MAIN_NAVIGATION);
    const settings = button(c.SET_UP, "button");
    settings.onclick = () => navigate("settings");
    const notice = element("div");
    notice.append(element("strong", "", c.ARCHIVE_PAUSED));
    connection.replaceChildren(archiveIcon("shield"), notice, settings);
    nav.replaceChildren(...Object.entries(tabs).map(([key, text]) => {
      const control = button(c[text], "", key);
      control.dataset.view = key;
      control.onclick = () => navigate(key);
      return control;
    }));
    controls.setAttribute("role", "group");
    controls.setAttribute("aria-label", c.FILTERS);
    controls.replaceChildren(...["all", ...archiveCategories, "favorites"].map((key) => {
      const control = button(key === "all" ? c.ALL_EVENTS : key === "favorites" ? c.FAVORITES : (key === "view_once" ? c.VAULT_SENSITIVE_MEDIA : c.EVENT_NAMES[key]), "filter");
      // The old filter bar styles only the count as a muted span.
      control.replaceChildren(control.textContent);
      control.dataset.mode = key;
      control.append(element("span", "filter-count"));
      control.onclick = () => { mode = key; changedSearch(); };
      return control;
    }));
    search.placeholder = c.SEARCH_YOUR_ARCHIVE;
    search.setAttribute("aria-label", c.SEARCH_YOUR_ARCHIVE);
    chats.setAttribute("aria-label", c.CONVERSATION);
    from = labeledDate(c.STATS_FROM, locale(), c.CHOOSE_DATE);
    to = labeledDate(c.STATS_TO, locale(), c.CHOOSE_DATE);
    const clear = button(c.FEED_CLEAR_DATES, "button subtle");
    clear.onclick = () => { from.input.value = to.input.value = ""; from.sync(); to.sync(); changedSearch(); };
    dateForm.replaceChildren(from.node, to.node, clear);
    for (const input of [from.input, to.input]) input.addEventListener("input", changedSearch);
    chats.oninput = changedChat;
    search.oninput = changedSearch;
  }

  function messageLabel(event) {
    const c = copy();
    const label = {
      unknown_deleted: c.MESSAGE_DELETED, profile: c.PROFILE_CHANGED,
    };
    return Object.hasOwn(label, event.kind) ? label[event.kind] : event.category === "view_once" ?
      c.VAULT_SENSITIVE_MEDIA : c.EVENT_NAMES[event.category] ?? c.SERVICE_MESSAGE;
  }

  function closeDetails() {
    if (selected) media.close();
    selected = undefined;
    if (dialog.open) dialog.close();
    details.replaceChildren();
  }

  function stopScan() {
    const running = request;
    request = undefined;
    running?.controller.abort();
    running?.view?.interrupt();
    if (status === "loading") status = "";
  }

  function changedChat() {
    chat = chats.value;
    changedSearch();
  }

  function changedSearch() {
    feedLimit = 64;
    if (request?.kind === "search") stopScan();
    activeSearch = "";
    searchProcessed = 0;
    searchDone = false;
    render();
  }

  function navigate(tab) {
    if (!model || !Object.hasOwn(tabs, tab)) return;
    if (active !== tab && request?.kind !== "feed") stopScan();
    closeDetails();
    media.close();
    active = tab;
    if (active === "settings") settings(currentData().chats);
    render();
    if (tab === "stats" && !request) collectStatistics();
  }

  function eventCard(event) {
    const c = copy(), title = event.title || c.CONVERSATION;
    const name = event.version?.username ? title + " · @" + event.version.username : title;
    const searching = Boolean(search.value.trim());
    const card = element("div", "event-entry");
    const control = button("", "event-row");
    control.replaceChildren();
    control.onclick = () => showDetails(event.id);
    const avatar = element("span", "event-avatar avatar c" + Math.abs((event.chat ?? 0) % 5));
    const letters = element("span", "", initials(name));
    letters.setAttribute("aria-hidden", "true");
    const label = searching ? c.SEARCH_RESULTS : messageLabel(event);
    const glyph = element("span", "event-mark " + event.kind);
    glyph.title = label;
    glyph.append(element("span", "sr-only", label), archiveIcon(eventIcons[event.category]));
    avatar.append(letters);
    if (event.category !== "new") avatar.append(glyph);
    const body = element("span", "event-main");
    const heading = element("span", "event-line");
    heading.append(element("strong", "", name), clock("", event.occurred_at, format({ timeStyle: "short" })));
    body.append(heading);
    const files = event.version?.media ?? [];
    const excerpt = event.version?.body || (event.kind === "profile" ? c.PROFILE_UPDATE :
      event.kind === "unknown_deleted" ? c.UNKNOWN_MESSAGE : files.length ? "" : c.SERVICE_MESSAGE);
    if (excerpt) body.append(element("span", "event-text", excerpt));
    for (const {kind, filename} of files) {
      const file = element("span", "event-attachment-type");
      const label = c.ATTACHMENT_TYPES[kind] ?? c.ATTACHMENT;
      file.title = label;
      file.append(archiveIcon(mediaIcons[kind] ?? kind), element("span", "", filename || label));
      body.append(file);
    }
    control.append(avatar, body);
    if (event.favorite) {
      const star = element("span", "event-star");
      star.title = c.VAULT_ARCHIVE_FAVORITE;
      star.append(archiveIcon("star"));
      control.append(star);
    }
    card.append(control);
    return card;
  }

  function filtered(data) {
    return matchingEvents(data.events, {
      mode, chat, query: search.value, from: from.input.value, to: to.input.value,
    });
  }

  let feedLimit = 64;
  let feedKey, feedData;
  const feedDays = new Map(), feedCards = new Map();
  const extend = button("", "button subtle");
  extend.id = "vault-feed-extend";
  extend.onclick = () => {
    feedLimit += 64;
    showFeed(currentData());
  };
  const observer = new IntersectionObserver(entries => {
    if (model && active === "feed" && extend.isConnected && entries.some(e => e.isIntersecting)) extend.click();
  }, { rootMargin: "320px 0px" });

  // Keep the existing DOM and focused controls when older rows are appended.
  // Reorder keyed nodes only when the authenticated projection changes.
  function reconcile(parent, children) {
    const wanted = new Set(children);
    for (const child of Array.from(parent.children)) if (!wanted.has(child)) child.remove();
    let next = parent.firstElementChild;
    for (const child of children) {
      if (next === child) next = next.nextElementSibling;
      else parent.insertBefore(child, next);
    }
  }

  function clearFeed() {
    observer.disconnect();
    feedCards.clear();
    feedDays.clear();
    feedData = feedKey = undefined;
    feed.replaceChildren();
  }

  function showFeed(data) {
    const keyNow = JSON.stringify([mode, chat, search.value, from.input.value, to.input.value]);
    if (feedData === data && feedKey === keyNow && feed.childElementCount &&
      feedCards.size === Math.min(filtered(data).length, feedLimit) && !feed.querySelector("[data-empty-feed]")) {
      if (extend.isConnected) observer.observe(extend);
      return;
    }
    const anchor = feedKey === keyNow && window.scrollY > 0
      ? Array.from(feed.querySelectorAll(".event-entry")).find(node => {
        const box = node.getBoundingClientRect();
        return box.bottom > 0 && box.top < window.innerHeight;
      }) : null;
    const before = anchor?.getBoundingClientRect().top;
    const focused = document.activeElement?.closest?.(".event-entry")?.eventKey;
    feedKey = keyNow;
    feedData = data;
    observer.disconnect();
    const c = copy(), rows = filtered(data);
    const now = new Date(), previousDay = new Date(now);
    previousDay.setDate(now.getDate() - 1);
    const today = calendarKey(+now / 1000), yesterday = calendarKey(+previousDay / 1000);
    const visibleDays = new Map(), visibleCards = new Set();
    for (const row of rows.slice(0, feedLimit)) {
      const day = calendarKey(row.occurred_at);
      if (!visibleDays.has(day)) visibleDays.set(day, []);
      const signature = [row.title, row.chat, row.kind, row.version, row.favorite, row.occurred_at, Boolean(search.value.trim())];
      let card = feedCards.get(row.id);
      if (!card || !signature.every((value, i) => value === card.signature[i])) {
        const node = eventCard(row);
        node.eventKey = row.id;
        card = { node, signature };
        feedCards.set(row.id, card);
      }
      visibleCards.add(row.id);
      visibleDays.get(day).push(card.node);
    }
    const children = [];
    for (const [day, cards] of visibleDays) {
      let pair = feedDays.get(day);
      const stamp = new Date(day + "T00:00:00");
      const label = day === today ? c.TODAY : day === yesterday ? c.YESTERDAY : format({ dateStyle: "long" }).format(stamp);
      if (!pair) {
        pair = { divider: element("div", "day-divider", label), group: element("div", "feed-day") };
        feedDays.set(day, pair);
      } else if (pair.divider.textContent !== label) pair.divider.textContent = label;
      reconcile(pair.group, cards);
      children.push(pair.divider, pair.group);
    }
    for (const id of feedCards.keys()) if (!visibleCards.has(id)) feedCards.delete(id);
    for (const day of feedDays.keys()) if (!visibleDays.has(day)) feedDays.delete(day);
    if (!rows.length && !request) {
      const blank = empty(search.value && (more || later) && !archiveComplete && !searchDone
        ? c.VAULT_ARCHIVE_NO_MATCHES_PART
        : search.value ? c.NO_RESULTS : c.NOTHING_HERE_YET);
      blank.dataset.emptyFeed = "";
      children.push(blank);
    }
    if (rows.length > feedLimit) {
      extend.textContent = c.LOAD_MORE;
      children.push(extend);
    }
    reconcile(feed, children);
    const replacement = feedCards.get(anchor?.eventKey)?.node;
    if (replacement && replacement.getBoundingClientRect().top !== before) {
      window.scrollBy(0, replacement.getBoundingClientRect().top - before);
    }
    if (focused && document.activeElement === document.body) feedCards.get(focused)?.node.firstElementChild.focus({ preventScroll: true });
    if (rows.length > feedLimit) observer.observe(extend);
  }

  function empty(label, description) {
    const section = element("section", "view-state");
    section.append(element("h2", "", label));
    if (description) section.append(element("p", "", description));
    return section;
  }

  function attachmentKey(version, index) {
    const file = version.media[index];
    return file?.attachment_id ?? file?.id ?? version.id + ":" + index;
  }

  function play(version, index, filename, inline) {
    const view = model, file = version.media[index];
    const previewKey = file && (file.protected ?? version.protected) === false &&
      (file.ephemeral ?? version.ephemeral) === false ? attachmentKey(version, index) : undefined;
    if (view?.canPlay(version.id, index)) media.open(
      signal => view.media(version.id, index, signal), filename, inline, previewKey,
      previewKey ? (file, signal) => view.prepareThumbnail(version.id, index, file, signal) : undefined, file.kind,
    );
  }

  let galleryLimit = 96;
  const galleryExtend = button("", "button subtle");
  galleryExtend.id = "vault-gallery-extend";
  galleryExtend.onclick = () => { galleryLimit += 96; showGallery(currentData()); };
  const galleryObserver = new IntersectionObserver(entries => {
    if (model && active === "gallery" && galleryExtend.isConnected && entries.some(e => e.isIntersecting)) galleryExtend.click();
  }, { rootMargin: "200px 0px" });

  function clearGallery() {
    galleryObserver.disconnect();
    for (const card of galleryCards.values()) media.detachPreview(card.preview);
    galleryCards.clear();
    galleryLimit = 96;
    gallery.replaceChildren();
  }

  function confirmRemoval(version, attachment) {
    if (!eraseAttachment) return;
    const id = attachment.attachment_id ?? attachment.id;
    if (!id) return;
    const c = copy();
    const removeEmpty = !version.body?.trim() && version.media.length === 1;
    eraseSelection = { attachmentId: id, removeEmpty };
    eraseTitle.textContent = c.VAULT_ATTACHMENT_ERASE;
    eraseHelp.textContent = removeEmpty ? c.VAULT_ATTACHMENT_ERASE_EMPTY : c.VAULT_ATTACHMENT_ERASE_HELP;
    eraseStatus.textContent = "";
    eraseCancel.textContent = c.CANCEL;
    eraseConfirm.textContent = c.VAULT_ATTACHMENT_ERASE_APPROVE;
    eraseConfirm.disabled = false;
    eraseDialog.showModal();
  }
  eraseConfirm.onclick = async () => {
    if (!eraseSelection || eraseConfirm.disabled) return;
    const pending = new AbortController();
    eraseOperation = pending;
    eraseConfirm.disabled = true;
    eraseCancel.disabled = true;
    eraseStatus.textContent = "";
    try {
      await eraseAttachment(eraseSelection, pending.signal);
      if (pending.signal.aborted || eraseOperation !== pending) return;
      eraseDialog.close();
      // Do not retain decrypted copies or previous aggregate counts.
      media.close();
      media.clearPreviews();
      refresh();
    } catch {
      if (!pending.signal.aborted) eraseStatus.textContent = copy().VAULT_ATTACHMENT_ERASE_FAILED;
    } finally {
      if (eraseOperation === pending) eraseOperation = undefined;
      eraseConfirm.disabled = eraseCancel.disabled = false;
    }
  };

  function showGallery(data) {
    const c = copy();
    galleryObserver.disconnect();
    const keys = new Set();
    const cards = data.gallery.slice(0, galleryLimit).map(({ version, attachment, index, available, saved = available }) => {
      const key = attachmentKey(version, index);
      keys.add(key);
      const signature = JSON.stringify([version.id, version.title, version.protected, version.ephemeral, attachment, available, saved]);
      const previous = galleryCards.get(key);
      if (previous?.signature === signature) {
        media.showPreview(previous.preview, key);
        return previous.node;
      }
      if (previous) media.detachPreview(previous.preview);
      const { kind, filename, size } = attachment;
      const card = element("article", "media-card");
      const preview = button(filename, "media-preview", mediaIcons[kind] ?? kind);
      preview.setAttribute("aria-label", filename);
      preview.dataset.kind = kind;
      if (["video", "live_photo", "animation", "video_note"].includes(kind)) {
        const mark = element("span", "media-preview-play");
        mark.setAttribute("aria-hidden", "true");
        mark.append(archiveIcon("play"));
        preview.append(mark);
      }
      preview.disabled = !available;
      preview.onclick = () => play(version, index, filename);
      const info = element("div", "media-info");
      const units = size >= 1e6 ? [size / 1e6, "megabyte"] : [Math.ceil(size / 1000), "kilobyte"];
      const measure = formatNumber(units[0], units[1]);
      info.append(element("strong", "", filename), element("small", "", (c.ATTACHMENT_TYPES[kind] ?? c.ATTACHMENT) + " · " + measure),
        element("small", "", version.title));
      if (!available) info.append(element("span", "badge", c.MEDIA_UNAVAILABLE));
      const protectedMedia = attachment.protected ?? version.protected;
      const ephemeral = attachment.ephemeral ?? version.ephemeral;
      if (available && protectedMedia === false && ephemeral === false && ["photo", "live_photo", "animation", "video", "video_note"].includes(kind)) {
        const view = model;
        media.showPreview(preview, key, async signal => {
          await pace(signal);
          return view.thumbnail(version.id, index, signal);
        }, kind === "photo" ? {
          mime: attachment.mime_type, size,
          load: async signal => { await pace(signal); return view.media(version.id, index, signal); },
          persist: (file, signal) => view.prepareThumbnail(version.id, index, file, signal),
        } : undefined);
      }
      if (protectedMedia || ephemeral) info.append(element("span", "badge media-tag", c.VAULT_SENSITIVE_MEDIA));
      if (eraseAttachment && (attachment.attachment_id ?? attachment.id)) {
        const remove = button(c.VAULT_ATTACHMENT_ERASE_APPROVE, "button subtle small media-erase", "trash");
        remove.setAttribute("aria-label", c.VAULT_ATTACHMENT_ERASE);
        remove.onclick = () => confirmRemoval(version, attachment);
        const actions = element("div", "gallery-media-actions");
        actions.append(remove);
        info.append(actions);
      }
      card.append(preview, info);
      galleryCards.set(key, { node: card, preview, signature });
      return card;
    });
    for (const [key, card] of galleryCards) if (!keys.has(key)) {
      media.detachPreview(card.preview);
      galleryCards.delete(key);
    }
    if (!cards.length) cards.push(empty(c.EMPTY_MEDIA_TITLE));
    if (data.gallery.length > galleryLimit) {
      galleryExtend.textContent = c.LOAD_MORE;
      cards.push(galleryExtend);
    }
    reconcile(gallery, cards);
    if (galleryExtend.isConnected) galleryObserver.observe(galleryExtend);
  }

  function formatNumber(value, unit) {
    return new Intl.NumberFormat(locale(), unit ? { style: "unit", unit, maximumFractionDigits: 1 } : {}).format(value);
  }

  function showStats(data) {
    if (summary?.expires <= Date.now() / 1000) summary = undefined;
    const c = copy();
    let index = summary;
    if (!index) {
      const totals = metricIndex();
      totals.collect(data, model.expiresSoonest());
      index = totals.result(false);
    }
    scanStats.textContent = c.VAULT_ARCHIVE_STATS_ALL;
    scanStats.hidden = index.complete;
    scanStats.disabled = Boolean(request);
    const scope = request?.kind === "stats" ? c.VAULT_ARCHIVE_SCANNING + " " +
      c.VAULT_SCAN_PROGRESS.replace("{{0}}", formatNumber(statsScan?.processed ?? 0)) :
      index.complete ? c.VAULT_ARCHIVE_STATS_COMPLETE : c.VAULT_ARCHIVE_STATS_PART;
    if (renderedStats?.index === index && renderedStats.data === data && renderedStats.filter === statsFilter) {
      const note = stats.querySelector(":scope > .insight-note");
      if (note) note.textContent = scope + " " + c.VAULT_ARCHIVE_SAVED_ONLY;
      return;
    }
    renderedStats = { index, data, filter: statsFilter };
    dashboard(stats, index, data, statsFilter, next => {
      statsFilter = next;
      render();
    }, c, locale(), scope + " " + c.VAULT_ARCHIVE_SAVED_ONLY);
  }

  function showDetails(id) {
    if (request?.kind !== "feed") stopScan();
    const data = currentData();
    const event = data.events.find((item) => item.id === id);
    if (!event) return closeDetails();
    selected = id;
    const c = copy();
    const intro = element("div", "record-toolbar");
    const back = button(c.CLOSE, "icon-button round", "back");
    back.onclick = closeDetails;
    intro.append(back);
    if (event.favorite) {
      const favorite = element("span", "icon-button round favorite on");
      favorite.title = c.VAULT_ARCHIVE_FAVORITE;
      favorite.append(archiveIcon("star"));
      intro.append(favorite);
    }
    const heading = element("div", "record-header");
    const meta = element("div");
    const current = event.version;
    const name = current?.username ? event.title + " · @" + current.username : event.title;
    const stamp = format({ day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
    const date = element("p");
    date.append(clock("", event.occurred_at, stamp));
    meta.append(element("h2", "", name), date);
    heading.append(element("div", "avatar c" + Math.abs((event.chat ?? 0) % 5), initials(event.title)), meta);
    const badge = element("span", "record-state " + event.category);
    badge.append(archiveIcon(eventIcons[event.category]), messageLabel(event));
    details.replaceChildren(intro, heading, badge);
    const content = element("div", "record-content");
    if (event.kind === "profile") {
      const comparison = element("dl", "record-details");
      for (const [label, value] of [[c.BEFORE, event.before], [c.AFTER, event.after]]) {
        const row = element("div");
        row.append(element("dt", "", label), element("dd", "", profile(value)));
        comparison.append(row);
      }
      content.append(comparison);
    } else if (event.version?.body) content.append(element("pre", "", event.version.body));
    else if (!event.version?.media?.length) content.append(element("p", "muted", c.UNKNOWN_MESSAGE));
    details.append(content);
    const preview = element("div", "record-preview");
    const shown = new Set();
    function attachments(parent, version, inline = -1, playableOnly = false) {
      version.media.forEach(({ filename, kind }, index) => {
        const file = version.media[index];
        if (playableOnly && !model.canPlay(version.id, index)) return;
        const id = file.source_media_key ?? file.attachment_id ?? file.id;
        if (id && shown.has(id)) return;
        if (id && model.canPlay(version.id, index)) shown.add(id);
        const label = c.ATTACHMENT_TYPES[kind] ?? c.ATTACHMENT;
        if (index === inline && version.media.length === 1) {
          return;
        }
        const item = button(filename || label, "media-attachment", mediaIcons[kind] ?? kind);
        item.disabled = !model.canPlay(version.id, index);
        item.lastChild.append(element("small", "", label + " · " + (item.disabled ? c.MEDIA_UNAVAILABLE : c.SAVED)));
        if (!item.disabled) item.append(archiveIcon("arrow"));
        item.onclick = () => {
          item.after(preview);
          play(version, index, filename, preview);
          preview.scrollIntoView({ block: "nearest" });
        };
        parent.append(item);
      });
    }
    if (current) {
      // Never substitute a different revision for an unavailable attachment.
      const first = current.media.findIndex((_, i) => model.canPlay(current.id, i));
      attachments(content, current, first);
      if (first >= 0) {
        content.append(preview);
        play(current, first, current.media[first].filename, preview);
      }
    }
    const versions = data.groups.get(event.group_id)?.versions ?? [];
    const edits = versions.filter(version => version.kind === "edit");
    const comparisons = edits.map(version => {
      const prior = versions[versions.indexOf(version) + 1];
      const previous = version.original_missing || (version.legacy_source &&
        prior?.legacy_source?.position !== version.legacy_source.position + 1) ? null : prior;
      return { version, previous };
    });
    const visibleEdits = comparisons.filter(({ version, previous }) => previous &&
      (previous.body !== version.body || !sameVisibleMedia(previous.media, version.media)));
    const selectedEdit = comparisons.find(({ version }) => version.id === current?.id);
    if (selectedEdit && !selectedEdit.previous && (current.body || current.media.length)) {
      const missing = current.original_missing ? c.ORIGINAL_NOT_SAVED :
        archiveComplete ? c.PREVIOUS_UNAVAILABLE : c.PREVIOUS_NOT_LOADED;
      content.append(element("p", "muted", missing));
    }
    if (visibleEdits.length) {
      details.append(element("h3", "section-label", c.EDIT_HISTORY + " · " + visibleEdits.length));
      for (const [position, { version, previous }] of visibleEdits.entries()) {
        const card = element("section", "version");
        const label = element("small", "", c.VERSION_PREFIX + (position + 1) + " · ");
        label.append(clock("", version.changed_at, stamp));
        card.append(label);
        if (previous.body !== version.body) card.append(versionText(previous.body, version.body, c, element));
        if (!sameVisibleMedia(previous.media, version.media)) {
          function side(label, item) {
            const section = element("div", "version-media");
            section.append(element("small", "", label));
            if (item.media.length) attachments(section, item);
            else section.append(element("p", "muted", c.VAULT_NO_ATTACHMENTS));
            // An attachment already shown in the current record need not
            // appear twice, but its side of the comparison stays explicit.
            if (item.media.length && section.childElementCount === 1) {
              section.append(element("p", "muted", item.media.map(file => file.filename).join(", ")));
            }
            card.append(section);
          }
          side(c.BEFORE, previous);
          side(c.AFTER, version);
        }
        details.append(card);
      }
    }
    const earlier = element("div", "record-content");
    for (const version of versions) if (version.id !== current?.id) attachments(earlier, version, -1, true);
    if (earlier.childElementCount) {
      details.append(element("h3", "section-label", c.VAULT_EARLIER_MEDIA), earlier);
    }
    if (current?.sent_at) {
      const info = element("dl", "record-details");
      const deleted = versions.find(version => version.kind === "deleted");
      for (const [label, value] of [[c.RECEIVED, current.sent_at], [c.LAST_EDIT, edits[0]?.changed_at],
        [c.DELETED_AT, event.kind === "deleted" ? event.occurred_at : deleted?.changed_at]]) {
        if (!value) continue;
        const row = element("div"), entry = element("dd");
        entry.append(clock("", value, stamp));
        row.append(element("dt", "", label), entry);
        info.append(row);
      }
      details.append(element("h3", "section-label", c.DETAILS), info);
    }
    if (event.chat && data.chats.has(event.chat)) {
      const links = element("div", "record-actions");
      const openChat = button(c.OPEN_CHAT, "", "chats");
      openChat.append(archiveIcon("arrow"));
      openChat.onclick = () => {
        chat = String(event.chat);
        mode = "all";
        search.value = "";
        filtersOpen = true;
        navigate("feed");
      };
      links.append(openChat);
      exclude?.(links, event.chat);
      details.append(links);
    }
    dialog.setAttribute("aria-label", event.title || c.ARCHIVE);
    if (!dialog.open) dialog.showModal();
  }

  function renderState({ capture, captureApproved } = {}) {
    connection.hidden = !model || active === "settings" || (capture && captureApproved !== false);
  }

  function render() {
    if (!model) return;
    const c = copy(), data = currentData();
    title.textContent = c[tabs[active]];
    actions.replaceChildren();
    feedActions.replaceChildren();
    const addAction = (label, icon, handle, expanded, target = actions) => {
      const action = button(label, "icon-button round" + (expanded ? " on" : ""), icon);
      if (expanded !== undefined) action.setAttribute("aria-expanded", String(expanded));
      action.onclick = handle;
      target.append(action);
    };
    if (active === "feed") {
      addAction(c.FILTERS, "filter", () => { filtersOpen = !filtersOpen; render(); actions.firstElementChild?.focus({preventScroll:true}); }, filtersOpen);
      addAction(c.SEARCH, "search", () => { searchOpen = !searchOpen; render(); if (searchOpen) search.focus(); }, searchOpen);
    }
    // Keep the original two feed controls. Extra actions remain available
    // in the expanded toolbar, with one-tap lock whenever a PIN is set.
    const extra = active === "feed" ? feedActions : actions;
    addAction(c.REFRESH, "feed", refresh, undefined, extra);
    if (hasPin()) addAction(c.LOCK_APP, "lock", lock);
    feedActions.hidden = !filtersOpen;
    for (const control of nav.children) {
      const chosen = control.dataset.view === active;
      control.classList.toggle("active", chosen);
      if (chosen) control.setAttribute("aria-current", "page");
      else control.removeAttribute("aria-current");
      pages[control.dataset.view].hidden = !chosen;
    }
    const counts = Object.create(null);
    for (const item of data.events) {
      counts[item.category] = (counts[item.category] ?? 0) + 1;
      if (item.favorite) counts.favorites = (counts.favorites ?? 0) + 1;
    }
    for (const control of controls.children) {
      const count = counts[control.dataset.mode];
      control.lastChild.hidden = !count;
      control.lastChild.textContent = count ? formatNumber(count) : "";
      const chosen = control.dataset.mode === mode;
      control.classList.toggle("active", chosen);
      control.setAttribute("aria-pressed", String(chosen));
    }
    const options = [["", c.ALL_CHATS], ...data.chats];
    if (chat && !data.chats.has(Number(chat))) options.push([chat, c.VAULT_ARCHIVE_SELECTED_CHAT]);
    chats.replaceChildren(...options.map(([id, name]) => new Option(name, String(id))));
    chats.value = chat;
    searchWrap.hidden = !searchOpen;
    chats.hidden = !filtersOpen && !chats.value;
    searchForm.hidden = searchWrap.hidden && chats.hidden;
    dateForm.hidden = !filtersOpen && !from.input.value && !to.input.value;
    hint.textContent = request?.kind === "search" || request?.kind === "feed"
      ? c.VAULT_ARCHIVE_SCANNING + " " + c.VAULT_SCAN_PROGRESS.replace("{{0}}", formatNumber(request.processed ?? 0))
      : archiveComplete ? c.VAULT_ARCHIVE_FEED_COMPLETE : c.VAULT_ARCHIVE_FEED_PART;
    hint.hidden = active !== "feed" || (!searchOpen && archiveComplete);
    if (!hint.hidden && lastFreshness?.orderComplete === false && !archiveComplete) hint.textContent += " " + c.VAULT_ARCHIVE_ORDER_PART;
    const query = search.value.trim();
    searchAll.hidden = !query || archiveComplete || (!more && !later);
    searchAll.disabled = Boolean(request);
    searchAll.lastChild.textContent = activeSearch === query && full
      ? c.VAULT_ARCHIVE_SEARCH_CONTINUE : c.VAULT_ARCHIVE_SEARCH_ALL;
    const invalid = from.input.value && to.input.value && from.input.value > to.input.value;
    if (active === "feed") {
      if (invalid) { clearFeed(); feed.append(empty(c.VAULT_ARCHIVE_DATES)); }
      else showFeed(data);
    } else observer.disconnect();
    if (active === "gallery") {
      showGallery(data);
    } else galleryObserver.disconnect();
    if (active === "stats") showStats(data);
    else { renderedStats = undefined; stats.replaceChildren(); }
    if (selected && !data.events.some((event) => event.id === selected)) closeDetails();
    renderState(captureState);
    pagination.hidden = active === "settings" || (!more && !later && !status);
    pageStatus.textContent = status ? c["VAULT_ARCHIVE_" + status.toUpperCase()] : later ? c.VAULT_ARCHIVE_WINDOW : "";
    next.hidden = (!more && !later) || active === "stats";
    next.disabled = Boolean(request);
    next.lastChild.textContent = more
      ? (full ? c.VAULT_ARCHIVE_OTHER_PART : c.VAULT_ARCHIVE_MORE)
      : c.VAULT_ARCHIVE_FIRST;
    clearTimeout(expiry);
    const expires = Math.min(model.expiresSoonest(), summary?.expires ?? Infinity);
    if (Number.isFinite(expires)) expiry = setTimeout(() => {
      closeDetails();
      media.close();
      media.clearPreviews();
      clearFeed();
      clearGallery();
      if (summary?.expires <= Date.now() / 1000) invalidateStatistics();
      render();
      if (active === "stats" && !request) collectStatistics();
    }, Math.min(Math.max(0, expires * 1000 - Date.now()), 2 ** 31 - 1));
  }

  function updatePage(page) {
    projection = undefined;
    if (page.status === "loaded") {
      more = page.more;
      full = page.windowFull;
      omitted ||= Boolean(page.omitted);
      if (!more && !later && !omitted) archiveComplete = true;
      return;
    }
    if (page.status === "locked") return accessLost();
    if (page.status === "reset") {
      status = "reset";
      later = full = archiveComplete = omitted = searchDone = false;
      more = true;
      invalidateStatistics();
      closeDetails();
      media.close();
    } else status = "failed";
  }

  function start(kind) {
    const controller = new AbortController();
    const running = { kind, controller, view: model, processed: 0 };
    request = running;
    status = "loading";
    render();
    return running;
  }

  function done(running) {
    if (request !== running) return;
    request = undefined;
    if (status === "loading") status = omitted ? "omitted" : "";
    render();
  }

  function advance() {
    if (!model.nextWindow()) return false;
    feedLimit = 64;
    clearFeed();
    clearGallery();
    media.clearPreviews();
    projection = undefined;
    closeDetails();
    media.close();
    later = true;
    full = archiveComplete = false;
    return true;
  }

  async function load() {
    if (!model || request) return;
    if (!more) return later ? refresh() : undefined;
    if (full && !advance()) return;
    const running = start("page");
    try {
      const page = await archivePage(running.view, pace, running.controller.signal);
      if (request === running) updatePage(page);
    } catch {
      if (request === running) status = "failed";
    } finally { done(running); }
  }

  // The initial sweep completes a small account without making a large
  // account block the UI. Partial results remain explicitly unordered across
  // windows until the complete authorized history fits in this view.
  async function opening() {
    if (!model || request) return;
    const running = start("feed");
    try {
      // Capture the revision before reading the first page. Otherwise a
      // later full statistics scan could miss insertions ahead of its cursor.
      const checked = await checkFreshness?.(running.controller.signal, false);
      running.controller.signal.throwIfAborted();
      feedFreshness = checked?.authorized ? undefined : checked;
      const result = await scanArchive(running.view, {
        pace, signal: running.controller.signal, mode: "feed", budget: ACCOUNT_TIMELINE_WINDOW_PAGES,
        step(page, index) {
          updatePage(page);
          running.processed += page.opened ?? 0;
          if (!index || (page.more && index % 4 === 3 && active !== "gallery")) render();
        },
      });
      if (request === running && result.page?.status !== "loaded" && result.page) updatePage(result.page);
      if (request === running && active === "stats") {
        done(running);
        return collectStatistics();
      }
    } catch {
      if (request === running) status = "failed";
    } finally { done(running); }
  }

  function reset() {
    stopScan();
    model.cancel();
    feedFreshness = undefined;
    clearFeed();
    clearGallery();
    media.clearPreviews();
    projection = undefined;
    closeDetails();
    media.close();
    more = true;
    full = later = archiveComplete = omitted = searchDone = false;
  }

  function refresh() {
    if (!model) return;
    retainStatisticsBase(lastFreshness);
    invalidateStatistics(true);
    reset();
    return opening();
  }

  function retainStatisticsBase(target) {
    if (summary?.complete && summary.expires > Date.now() / 1000 && sameErasure(statsFreshness, target)) {
      statsBase = { index: summary, freshness: statsFreshness };
    }
    if (!sameErasure(statsBase?.freshness, target) || statsBase?.index.expires <= Date.now() / 1000) statsBase = undefined;
  }

  function invalidateStatistics(keepBase = false) {
    cacheController?.abort();
    cacheController = undefined;
    if (request?.kind === "stats") stopScan();
    statsScan?.release();
    statsScan = summary = statsFreshness = undefined;
    if (!keepBase) statsBase = undefined;
  }

  function setFreshness(fresh) {
    if (sameFreshness(lastFreshness, fresh)) return;
    if (!sameFreshness(feedFreshness, fresh)) feedFreshness = undefined;
    if (lastFreshness && (summary || statsScan || statsBase) && !sameFreshness(statsFreshness, fresh)) {
      retainStatisticsBase(fresh);
      invalidateStatistics(true);
      if (model && active === "stats") {
        render();
        if (!request) queueMicrotask(() => { if (model && active === "stats" && !request) collectStatistics(); });
      }
    }
    lastFreshness = fresh;
  }

  async function freshStatistics(signal) {
    const authorized = await checkFreshness?.(signal);
    return { authorized: !checkFreshness || Boolean(authorized), freshness: authorized?.authorized ? null : authorized };
  }

  // A complete result is reused only at the same revision, or advanced by
  // an authenticated additive delta. Erasure, a changed mode, expired data,
  // or an unavailable revision chain always falls back to a full scan.
  async function collectStatistics() {
    if (!model || request) return;
    const running = start("stats"), signal = running.controller.signal;
    let current;
    try {
      const initial = await freshStatistics(signal);
      signal.throwIfAborted();
      if (!initial.authorized) { status = "failed"; return; }
      current = initial.freshness;
      if (!current && lastFreshness) { status = "failed"; return; }
      if (summary?.complete && summary.expires > Date.now() / 1000 && sameFreshness(statsFreshness, current)) return;
      retainStatisticsBase(current);
      lastFreshness = current;
      if (statsScan && !sameFreshness(statsFreshness, current)) {
        statsScan.release();
        statsScan = undefined;
      }
      if (!statsScan) summary = statsBase && { ...statsBase.index, complete: false };
      statsFreshness = current;
      const store = await cache?.();
      signal.throwIfAborted();
      if (!statsScan && store && current) {
        const saved = await store.get(current);
        signal.throwIfAborted();
        if (saved) {
          const checked = await freshStatistics(signal);
          signal.throwIfAborted();
          if (sameFreshness(current, checked.freshness)) { summary = saved; statsBase = undefined; return; }
          if (!checked.authorized || !checked.freshness) { status = "failed"; return; }
          // Data changed while decrypting the saved index. It can still be
          // the base of an additive update, never a current complete result.
          if (sameErasure(current, checked.freshness)) statsBase = { index: saved, freshness: current };
          else statsBase = undefined;
          current = statsFreshness = lastFreshness = checked.freshness;
        } else if (!statsBase) statsBase = await store.getBase(current);
        signal.throwIfAborted();
      }
      let allowDelta = true;
      for (;;) {
        signal.throwIfAborted();
        if (!statsScan) {
          let fork, delta = false;
          if (allowDelta && statsBase && sameErasure(statsBase.freshness, current) &&
            !sameFreshness(statsBase.freshness, current)) {
            fork = await model.fork(true, { base: statsBase.freshness.revision, target: current.revision });
            delta = Boolean(fork);
          }
          const seedFeed = !delta && !later && !omitted && sameFreshness(feedFreshness, current);
          if (!fork) fork = await model.fork(!seedFeed);
          if (signal.aborted || request !== running) { fork?.release(); signal.throwIfAborted(); return; }
          if (!fork) { status = "failed"; return; }
          const totals = metricIndex(delta ? statsBase.index : undefined);
          if (seedFeed) totals.collect(currentData(), model.expiresSoonest());
          statsScan = { ...fork, totals, delta, more: !seedFeed || more, full: seedFeed && full,
            omitted: false, processed: seedFeed ? [...currentData().groups.values()].reduce((n, group) => n + group.versions.length, 0) : 0 };
        }
        const job = statsScan;
        running.view = job.view;
        function publish(complete = false) { summary = job.totals.result(complete); }
        if (job.more && job.full) {
          if (!job.view.nextWindow()) { status = "failed"; return; }
          job.full = false;
        }
        if (job.more) {
          const result = await scanArchive(job.view, {
            pace, signal, mode: "stats",
            step(page, index) {
              job.more = page.more;
              job.full = page.windowFull;
              job.omitted ||= Boolean(page.omitted);
              job.processed += page.opened ?? 0;
              if (page.windowFull || !page.more) {
                job.totals.collect(archiveData(job.view), job.view.expiresSoonest());
                publish();
                job.full = false;
              }
              if (!index || index % 8 === 7) render();
            },
          });
          signal.throwIfAborted();
          if (result.page?.status === "locked") return accessLost();
          if (result.page?.status === "reset" && job.delta) {
            // The server rejected old revision/cursor or no longer has the
            // complete chain. Do not mix its partial additions into a scan.
            job.release();
            statsScan = summary = statsBase = undefined;
            allowDelta = false;
            const checked = await freshStatistics(signal);
            signal.throwIfAborted();
            if (!checked.authorized || !checked.freshness) { status = "failed"; return; }
            current = statsFreshness = lastFreshness = checked.freshness;
            continue;
          }
          if (result.page?.status === "reset") {
            job.release();
            statsScan = summary = undefined;
            status = "reset";
            return;
          }
          if (result.incomplete) {
            job.totals.collect(archiveData(job.view), job.view.expiresSoonest());
            publish();
            status = "failed";
            return;
          }
        }
        const confirmed = await freshStatistics(signal);
        signal.throwIfAborted();
        const complete = !job.omitted && confirmed.authorized &&
          (!current && !confirmed.freshness || sameFreshness(current, confirmed.freshness)) &&
          job.totals.result(false).expires > Date.now() / 1000;
        publish(complete);
        job.release();
        statsScan = undefined;
        if (!complete) { status = "omitted"; return; }
        statsBase = undefined;
        statsFreshness = lastFreshness = confirmed.freshness;
        if (store && confirmed.freshness) {
          cacheController?.abort();
          cacheController = new AbortController();
          store.save(summary, confirmed.freshness, cacheController.signal);
        }
        return;
      }
    } catch {
      if (request === running) status = "failed";
    } finally { done(running); }
  }

  async function scan(kind) {
    if (!model || request || kind !== "search") return;
    const query = search.value.trim();
    const continuing = activeSearch === query && full;
    if (!query) return;
    if (continuing) {
      if (!advance()) return;
    } else reset();
    const running = start(kind);
    if (!continuing) searchProcessed = 0;
    running.processed = searchProcessed;
    activeSearch = query;
    try {
      const result = await scanArchive(running.view, {
        pace, signal: running.controller.signal, mode: kind,
        step(page, index) {
          running.processed += page.opened ?? 0;
          searchProcessed = running.processed;
          updatePage(page);
          if (page.windowFull && filtered(currentData()).length) return true;
          if (page.windowFull) {
            closeDetails();
            media.close();
            later = true;
            full = archiveComplete = false;
          }
          if (index % 4 === 0) render();
        },
      });
      if (request !== running) return;
      if (result.page && result.page.status !== "loaded") updatePage(result.page);
      if (request !== running) return;
      searchDone = !result.incomplete && !omitted;
    } catch {
      if (request === running) status = "failed";
    } finally { done(running); }
  }

  next.onclick = load;
  searchAll.onclick = () => scan("search");
  scanStats.onclick = collectStatistics;
  dialog.addEventListener("close", () => {
    if (!dialog.open) closeDetails();
  });

  function hide() {
    eraseOperation?.abort();
    eraseDialog.close();
    clearFeed();
    feedLimit = 64;
    clearGallery();
    media.clearPreviews();
    stopScan();
    invalidateStatistics();
    lastFreshness = feedFreshness = undefined;
    model?.lock();
    model = summary = projection = undefined;
    statsFilter = defaultFilters();
    renderedStats = undefined;
    searchProcessed = 0;
    clearTimeout(expiry);
    closeDetails();
    media.close();
    // Remove every user-derived string, listener closure and selected option.
    search.value = chat = "";
    chats.replaceChildren();
    feed.replaceChildren();
    gallery.replaceChildren();
    stats.replaceChildren();
    frame.hidden = true;
    root.classList.remove("vault-layout-open");
    for (const [node, marker] of origins) marker.after(node);
  }

  return {
    show(view) {
      hide();
      model = view;
      active = "feed";
      mode = "all";
      searchOpen = filtersOpen = later = full = archiveComplete = omitted = searchDone = false;
      more = true;
      status = activeSearch = "";
      build();
      for (const id of ["vault-status", "vault-history-transfer"]) place(id, banners);
      banners.append(connection);
      for (const id of ["vault-scope", "vault-settings", "account-controls"]) place(id, pages.settings);
      frame.hidden = false;
      root.classList.add("vault-layout-open");
      render();
      opening();
    },
    hide,
    refresh,
    updateState(state) { captureState = state; renderState(state); },
    canResume: () => Boolean(model),
    hasLoadedRecords: () => Boolean(model && currentData().groups.size),
    setFreshness,
    updateLock: render,
    openSettings: () => navigate("settings"),
  };
}
