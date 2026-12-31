import { galleryPreviews } from "./candidate_media.mjs";
import { versionText } from "./archive_diff.mjs";
import { catalogs } from "../archive_texts.js";
import { ACCOUNT_TIMELINE_WINDOW_PAGES } from "../timeline_page.mjs";
import { archiveCategories, archiveData, calendarKey, matchingEvents } from "./archive_data.mjs";
import { archiveIcon } from "./archive_icons.mjs";
import { dashboard, defaultFilters } from "./archive_dashboard.mjs";
import { metricIndex } from "./archive_metrics.mjs";
import { archivePage, archivePacer, scanArchive } from "./archive_scan.mjs";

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

function initials(value) {
  return value.trim().split(/\s+/).slice(0, 2).map((word) => Array.from(word)[0] ?? "").join("").toUpperCase() || "?";
}

function profile(value) {
  return [value?.title, value?.username ? "@" + value.username : ""].filter(Boolean).join(" · ") || "—";
}

// Uses the old archive's tab/carousel/card classes. All displayed data comes
// from the owner-bound, in-memory Vault timeline. No legacy transport is used.
export function accountArchive(root, el, accessLost, { media, exclude, locale, lock, hasPin, settings }) {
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
  const details = element("div");
  details.id = "archive-vault-details";
  dialog.append(details);
  pages.feed.append(controls, searchForm, dateForm, feedActions, hint, searchAll, feed);
  pages.gallery.append(gallery);
  pages.stats.append(scanStats, stats);
  pagination.append(pageStatus, next);
  main.append(top, banners, ...Object.values(pages), pagination);
  frame.append(main, nav, dialog);
  root.append(frame);
  frame.hidden = true;

  let model, request, expiry, from, to;
  let active = "feed", mode = "all", searchOpen = false, filtersOpen = false;
  let more = true, full = false, later = false, selected, status = "", captureState;
  let statsFilter = defaultFilters();
  let summary, activeSearch = "", archiveComplete = false, omitted = false, searchDone = false;
  let chat = "";
  const pace = archivePacer();
  let previews, galleryData, projection;
  function currentData() {
    if (!projection || projection.expires <= Date.now() / 1000) {
      const data = archiveData(model);
      projection = { data, expires: model.expiresSoonest() };
      if (archiveComplete && !summary) {
        const totals = metricIndex();
        if (totals.collect(data, projection.expires)) summary = totals.result(true);
      }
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
      const control = button(key === "all" ? c.ALL_EVENTS : key === "favorites" ? c.FAVORITES : c.EVENT_NAMES[key], "filter");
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
    chats.addEventListener("input", changedChat);
    search.addEventListener("input", changedSearch);
  }

  function messageLabel(event) {
    const c = copy();
    const label = {
      unknown_deleted: c.MESSAGE_DELETED, profile: c.PROFILE_CHANGED,
    };
    return Object.hasOwn(label, event.kind) ? label[event.kind] : c.EVENT_NAMES[event.category] ?? c.SERVICE_MESSAGE;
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
    model?.interrupt();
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
    searchDone = false;
    render();
  }

  function navigate(tab) {
    if (!model || !Object.hasOwn(tabs, tab)) return;
    if (active !== tab && request?.kind !== "feed") stopScan();
    closeDetails();
    media.close();
    const leaveStats = active === "stats" && tab !== "stats";
    active = tab;
    if (active === "settings") settings(currentData().chats);
    if (leaveStats && later) {
      const completed = summary;
      reset();
      summary = completed;
      return opening();
    }
    render();
    if (tab === "stats" && !request && !summary?.complete && !archiveComplete) scan("stats");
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
    glyph.append(element("span", "sr-only", label), archiveIcon(event.kind === "reply_media" ? "file" : eventIcons[event.category]));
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
  const extend = button("", "button subtle");
  extend.id = "vault-feed-extend";
  extend.onclick = () => {
    feedLimit += 64;
    showFeed(currentData());
  };
  const observer = new IntersectionObserver(entries => {
    if (model && active === "feed" && extend.isConnected && entries.some(e => e.isIntersecting)) extend.click();
  }, { rootMargin: "320px 0px" });

  function showFeed(data) {
    const keyNow = JSON.stringify([mode, chat, search.value, from.input.value, to.input.value, feedLimit, Boolean(request)]);
    if (feed.childElementCount && feedData === data && feedKey === keyNow) return;
    const anchor = feedData && feedKey === keyNow && window.scrollY > 0
      ? Array.from(feed.querySelectorAll(".event-entry")).find(node => node.getBoundingClientRect().bottom > 0)
      : null;
    const before = anchor?.getBoundingClientRect().top;
    feedKey = keyNow;
    feedData = data;
    let replacement;
    observer.disconnect();
    const c = copy();
    const rows = filtered(data);
    let day, group;
    const list = document.createDocumentFragment();
    const now = Date.now() / 1000;
    const today = calendarKey(now), yesterday = calendarKey(now - 86400);
    for (const row of rows.slice(0, feedLimit)) {
      const key = calendarKey(row.occurred_at);
      if (key !== day) {
        day = key;
        const date = key === today ? c.TODAY : key === yesterday ? c.YESTERDAY :
          format({ dateStyle: "long" }).format(row.occurred_at * 1000);
        list.append(element("div", "day-divider", date));
        group = element("div", "feed-day");
        list.append(group);
      }
      const card = eventCard(row);
      card.eventKey = row.id;
      if (anchor && anchor.eventKey === row.id) replacement = card;
      group.append(card);
    }
    if (!rows.length && !request) {
      const blank = empty(search.value && (more || later) && !archiveComplete && !searchDone
        ? c.VAULT_ARCHIVE_NO_MATCHES_PART
        : search.value ? c.NO_RESULTS : c.NOTHING_HERE_YET);
      blank.dataset.emptyFeed = "";
      list.append(blank);
    }
    if (rows.length > feedLimit) {
      extend.textContent = c.LOAD_MORE;
      list.append(extend);
    }
    feed.replaceChildren(list);
    if (replacement) window.scrollBy(0, replacement.getBoundingClientRect().top - before);
    if (rows.length > feedLimit) observer.observe(extend);
  }

  function empty(label, description) {
    const section = element("section", "view-state");
    section.append(element("h2", "", label));
    if (description) section.append(element("p", "", description));
    return section;
  }

  function play(version, index, filename, inline) {
    const view = model;
    if (view?.canPlay(version.id, index)) media.open((signal) => {
      const load = () => view.media(version.id, index, signal);
      return previews ? previews.foreground(load) : load();
    }, filename, inline);
  }

  function showGallery(data) {
    const c = copy();
    const cards = data.gallery.map(({ version, attachment, index, available }) => {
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
        element("small", "", version.title),
        element("span", "badge" + (available ? " green" : ""), available ? c.SAVED : c.MEDIA_UNAVAILABLE));
      const protectedMedia = attachment.protected ?? version.protected;
      const ephemeral = attachment.ephemeral ?? version.ephemeral;
      if (available && protectedMedia === false && ephemeral === false) {
        const view = model;
        previews.add(preview, attachment, signal => view.media(version.id, index, signal));
      }
      if (ephemeral || protectedMedia) info.append(element("span", "badge media-tag", c.EVENT_NAMES.view_once));
      card.append(preview, info);
      return card;
    });
    gallery.replaceChildren(...(cards.length ? cards : [empty(c.EMPTY_MEDIA_TITLE)]));
  }

  function formatNumber(value, unit) {
    return new Intl.NumberFormat(locale(), unit ? { style: "unit", unit, maximumFractionDigits: 1 } : {}).format(value);
  }

  function showStats(data) {
    if (summary?.expires <= Date.now() / 1000) summary = undefined;
    const c = copy();
    const totals = metricIndex();
    const complete = !summary && totals.collect(data, model.expiresSoonest()) && archiveComplete;
    const index = summary ?? totals.result(complete);
    if (complete) summary = index;
    scanStats.textContent = c.VAULT_ARCHIVE_STATS_ALL;
    scanStats.hidden = index.complete;
    scanStats.disabled = Boolean(request);
    const scope = request?.kind === "stats" ? c.VAULT_ARCHIVE_SCANNING :
      index.complete ? c.VAULT_ARCHIVE_STATS_COMPLETE : c.VAULT_ARCHIVE_STATS_PART;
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
    function attachments(parent, version, inline = -1) {
      version.media.forEach(({ filename, kind }, index) => {
        const file = version.media[index];
        const id = file.attachment_id ?? file.id;
        if (id && shown.has(id)) return;
        if (id && model.canPlay(version.id, index)) shown.add(id);
        const label = c.ATTACHMENT_TYPES[kind] ?? c.ATTACHMENT;
        if (index === inline && version.media.length === 1) {
          parent.append(element("strong", "attachment-title", label));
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
    if (edits.length) {
      details.append(element("h3", "section-label", c.EDIT_HISTORY + " · " + edits.length));
      for (const [position, version] of edits.entries()) {
        const prior = versions[versions.indexOf(version) + 1];
        const previous = version.original_missing || (version.legacy_source &&
          prior?.legacy_source?.position !== version.legacy_source.position + 1) ? null : prior;
        const card = element("section", "version");
        const label = element("small", "", c.VERSION_PREFIX + (position + 1) + " · ");
        label.append(clock("", version.changed_at, stamp));
        card.append(label);
        if (!previous) card.append(element("p", "muted", c.PREVIOUS_UNAVAILABLE));
        card.append(versionText(previous?.body, version.body, c, element));
        if (version.id !== current?.id) attachments(card, version);
        if (previous?.kind === "new" && previous.id !== current?.id) attachments(card, previous);
        details.append(card);
      }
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
      ? c.VAULT_ARCHIVE_SCANNING
      : archiveComplete ? c.VAULT_ARCHIVE_FEED_COMPLETE : c.VAULT_ARCHIVE_FEED_PART;
    hint.hidden = active !== "feed" || (!searchOpen && archiveComplete);
    const query = search.value.trim();
    searchAll.hidden = !query || archiveComplete || (!more && !later);
    searchAll.disabled = Boolean(request);
    searchAll.lastChild.textContent = activeSearch === query && full
      ? c.VAULT_ARCHIVE_SEARCH_CONTINUE : c.VAULT_ARCHIVE_SEARCH_ALL;
    const invalid = from.input.value && to.input.value && from.input.value > to.input.value;
    if (active === "feed") {
      if (invalid) { feedData = undefined; feed.replaceChildren(empty(c.VAULT_ARCHIVE_DATES)); }
      else showFeed(data);
    } else { observer.disconnect(); feedData = undefined; feed.replaceChildren(); }
    if (active !== "gallery" || galleryData !== data) {
      previews?.clear();
      previews = galleryData = undefined;
      if (active === "gallery") {
        galleryData = data;
        previews = galleryPreviews(pace, accessLost, model.ordinaryMode);
        showGallery(data);
      } else gallery.replaceChildren();
    }
    if (active === "stats") showStats(data);
    else stats.replaceChildren();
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
      if (summary?.expires <= Date.now() / 1000) summary = undefined;
      render();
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
      summary = undefined;
      closeDetails();
      media.close();
    } else status = "failed";
  }

  function start(kind) {
    const controller = new AbortController();
    const running = { kind, controller, view: model };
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
      const result = await scanArchive(running.view, {
        pace, signal: running.controller.signal, mode: "feed", budget: ACCOUNT_TIMELINE_WINDOW_PAGES,
        step(page, index) {
          updatePage(page);
          if (!index || (page.more && index % 4 === 3 && active !== "gallery")) render();
        },
      });
      if (request === running && result.page?.status !== "loaded" && result.page) updatePage(result.page);
      if (request === running && active === "stats" && full && !summary?.complete) {
        done(running);
        return scan("stats");
      }
    } catch {
      if (request === running) status = "failed";
    } finally { done(running); }
  }

  function reset() {
    stopScan();
    model.cancel();
    projection = undefined;
    closeDetails();
    media.close();
    more = true;
    full = later = archiveComplete = omitted = searchDone = false;
    summary = undefined;
  }

  function refresh() {
    if (!model) return;
    reset();
    return opening();
  }

  async function scan(kind) {
    if (!model || request) return;
    const query = search.value.trim();
    const continuing = kind === "search" && activeSearch === query && full;
    if (kind === "search" && !query) return;
    const totals = kind === "stats" ? metricIndex() : null;
    if (totals && full && !later && !omitted && model.canAdvanceWindow) {
      // The first window has already been authenticated and decrypted.
      if (!totals.collect(currentData(), model.expiresSoonest()) || !advance()) return;
    } else if (continuing) {
      if (!advance()) return;
    } else reset();
    const running = start(kind);
    let bound = false;
    if (kind === "search") activeSearch = query;
    try {
      const result = await scanArchive(running.view, {
        pace, signal: running.controller.signal, mode: kind,
        step(page, index) {
          updatePage(page);
          if (page.windowFull || !page.more) {
            const data = currentData();
            if (totals && !totals.collect(data, model.expiresSoonest())) {
              bound = true;
              return true;
            }
            if (page.windowFull && kind === "search" && filtered(data).length) return true;
            if (page.windowFull) {
              closeDetails();
              media.close();
              later = true;
              full = archiveComplete = false;
            }
          }
          if (!totals && index % 4 === 0) render();
        },
      });
      if (request !== running) return;
      if (result.page && result.page.status !== "loaded") updatePage(result.page);
      if (request !== running) return;
      if (totals && status !== "reset") {
        if (result.incomplete && !bound) totals.collect(currentData(), model.expiresSoonest());
        summary = totals.result(!result.incomplete && !bound && !omitted);
      }
      if (kind === "search") searchDone = !result.incomplete && !omitted;
    } catch {
      if (request === running) status = "failed";
    } finally { done(running); }
  }

  next.onclick = load;
  searchAll.onclick = () => scan("search");
  scanStats.onclick = () => scan("stats");
  dialog.addEventListener("close", () => {
    if (!dialog.open) closeDetails();
  });

  function hide() {
    observer.disconnect();
    feedData = feedKey = undefined;
    feedLimit = 64;
    previews?.clear();
    previews = undefined;
    stopScan();
    model?.lock();
    model = summary = projection = galleryData = undefined;
    statsFilter = defaultFilters();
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
    canResume: () => Boolean(model && active !== "settings" && !dialog.open),
    updateLock: render,
    openSettings: () => navigate("settings"),
  };
}
