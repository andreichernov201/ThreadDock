import { catalogs } from "../archive_texts.js";
import { archiveCategories, archiveData, calendarKey, matchingEvents } from "./archive_data.mjs";
import { archiveIcon } from "./archive_icons.mjs";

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

function labeledDate(label) {
  const node = element("label", "field", label);
  const input = element("input");
  input.type = "date";
  node.append(input);
  return { node, input };
}

function initials(value) {
  return value.trim().split(/\s+/).slice(0, 2).map((word) => Array.from(word)[0] ?? "").join("").toUpperCase() || "?";
}

function profile(value) {
  return [value?.title, value?.username ? "@" + value.username : ""].filter(Boolean).join(" · ") || "—";
}

// Uses the old archive's tab/carousel/card classes. All displayed data comes
// from the owner-bound, in-memory Vault timeline. No legacy transport is used.
export function accountArchive(root, el, accessLost, { media, exclude, locale, lock }) {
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
  const dateForm = element("div", "feed-period");
  const hint = element("p", "muted vault-archive-scope");
  const feed = element("div", "feed");
  feed.id = "archive-vault-feed";
  const gallery = element("div", "gallery");
  const stats = element("div");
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
  pages.feed.append(controls, searchForm, dateForm, hint, feed);
  pages.gallery.append(gallery);
  pages.stats.append(stats);
  pagination.append(pageStatus, next);
  main.append(top, banners, ...Object.values(pages), pagination);
  frame.append(main, nav, dialog);
  root.append(frame);
  frame.hidden = true;

  let model, request, expiry, from, to;
  let active = "feed", mode = "all", searchOpen = false, filtersOpen = false;
  let more = true, full = false, older = false, selected, status = "", captureState;
  const origins = new Map();
  const copy = () => catalogs[locale()];
  const format = (options) => new Intl.DateTimeFormat(locale(), options);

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
      control.dataset.mode = key;
      control.append(element("span", "filter-count"));
      control.onclick = () => { mode = key; render(); };
      return control;
    }));
    search.placeholder = c.SEARCH_YOUR_ARCHIVE;
    search.setAttribute("aria-label", c.SEARCH_YOUR_ARCHIVE);
    chats.setAttribute("aria-label", c.CONVERSATION);
    from = labeledDate(c.STATS_FROM);
    to = labeledDate(c.STATS_TO);
    const clear = button(c.FEED_CLEAR_DATES, "button subtle");
    clear.onclick = () => { from.input.value = to.input.value = ""; render(); };
    dateForm.replaceChildren(from.node, to.node, clear);
    for (const input of [from.input, to.input, search, chats]) input.addEventListener("input", render);
  }

  function messageLabel(event) {
    const c = copy();
    const label = {
      unknown_deleted: c.MESSAGE_DELETED, profile: c.PROFILE_CHANGED,
      reply_media: c.REPLY_MEDIA, protected_media: c.PROTECTED_ATTACHMENT,
    };
    return Object.hasOwn(label, event.kind) ? label[event.kind] : c.EVENT_NAMES[event.category] ?? c.SERVICE_MESSAGE;
  }

  function closeDetails() {
    selected = undefined;
    if (dialog.open) dialog.close();
    details.replaceChildren();
  }

  function navigate(tab) {
    if (!model || !Object.hasOwn(tabs, tab)) return;
    closeDetails();
    media.close();
    active = tab;
    render();
  }

  function eventCard(event) {
    const c = copy(), name = event.title || c.CONVERSATION;
    const card = element("div", "event-entry");
    const control = button("", "event-row");
    control.replaceChildren();
    control.onclick = () => showDetails(event.id);
    const avatar = element("span", "event-avatar avatar c" + Math.abs((event.chat ?? 0) % 5));
    const letters = element("span", "", initials(name));
    letters.setAttribute("aria-hidden", "true");
    const label = messageLabel(event);
    const glyph = element("span", "event-mark " + event.category);
    glyph.title = label;
    glyph.append(element("span", "sr-only", label), archiveIcon(eventIcons[event.category]));
    avatar.append(letters, glyph);
    const body = element("span", "event-main");
    const heading = element("span", "event-line");
    heading.append(element("strong", "", name), clock("", event.occurred_at, format({ timeStyle: "short" })));
    body.append(heading);
    const mediaNames = (event.version?.media ?? []).map(({ kind }) => c.ATTACHMENT_TYPES[kind] ?? c.ATTACHMENT);
    const excerpt = event.version?.body || (event.kind === "profile" ? c.PROFILE_UPDATE :
      event.kind === "unknown_deleted" ? c.UNKNOWN_MESSAGE : mediaNames.length ? "" : c.SERVICE_MESSAGE);
    if (excerpt) body.append(element("span", "event-text", excerpt));
    if (mediaNames.length) body.append(element("span", "event-attachment-type", mediaNames.join(" · ")));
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

  function showFeed(data) {
    const c = copy();
    const rows = matchingEvents(data.events, {
      mode, chat: chats.value, query: search.value, from: from.input.value, to: to.input.value,
    });
    let day, group;
    const list = document.createDocumentFragment();
    const now = Date.now() / 1000;
    const today = calendarKey(now), yesterday = calendarKey(now - 86400);
    for (const row of rows) {
      const key = calendarKey(row.occurred_at);
      if (key !== day) {
        day = key;
        const date = key === today ? c.TODAY : key === yesterday ? c.YESTERDAY :
          format({ dateStyle: "long" }).format(row.occurred_at * 1000);
        list.append(element("div", "day-divider", date));
        group = element("div", "feed-day");
        list.append(group);
      }
      group.append(eventCard(row));
    }
    if (!rows.length && !request) {
      const blank = empty(search.value ? c.NO_RESULTS : c.NOTHING_HERE_YET);
      blank.dataset.emptyFeed = "";
      list.append(blank);
    }
    feed.replaceChildren(list);
  }

  function empty(label, description) {
    const section = element("section", "view-state");
    section.append(element("h2", "", label));
    if (description) section.append(element("p", "", description));
    return section;
  }

  function play(version, index, filename) {
    const view = model;
    if (view?.canPlay(version.id, index)) media.open((signal) => view.media(version.id, index, signal), filename);
  }

  function showGallery(data) {
    const c = copy();
    const cards = data.gallery.map(({ version, attachment, index, available }) => {
      const { kind, filename, size } = attachment;
      const card = element("article", "media-card");
      const preview = button(filename, "media-preview", mediaIcons[kind] ?? kind);
      preview.dataset.kind = kind;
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
      if (available && protectedMedia) info.append(element("span", "badge media-tag", c.PROTECTED_ATTACHMENT));
      if (ephemeral) info.append(element("span", "badge media-tag", c.MEDIA_EPHEMERAL));
      card.append(preview, info);
      return card;
    });
    gallery.replaceChildren(...(cards.length ? cards : [empty(c.EMPTY_MEDIA_TITLE)]));
  }

  function formatNumber(value, unit) {
    return new Intl.NumberFormat(locale(), unit ? { style: "unit", unit, maximumFractionDigits: 1 } : {}).format(value);
  }

  function showStats(data) {
    const c = copy();
    const grid = element("div", "insight-metrics");
    const rows = [
      [c.STATS_ARCHIVE_TOTAL, data.events.length],
      [c.EVENT_NAMES.edited, data.events.filter(({ category }) => category === "edited").length],
      [c.EVENT_NAMES.deleted, data.events.filter(({ category }) => category === "deleted").length],
      [c.MEDIA, data.gallery.filter(({ available }) => available).length],
    ];
    for (const [label, count] of rows) {
      const item = element("div", "panel insight-metric");
      item.append(element("span", "", label), element("strong", "", formatNumber(count)));
      grid.append(item);
    }
    const activity = element("section", "panel dashboard-panel");
    activity.append(element("h3", "", c.STATS_ARCHIVE_TREND));
    const days = new Map();
    for (const event of data.events) {
      const day = calendarKey(event.occurred_at);
      days.set(day, (days.get(day) ?? 0) + 1);
    }
    if (!days.size) activity.append(empty(c.EMPTY_STATS_TITLE));
    for (const [day, count] of days) {
      const row = element("div", "status-line");
      row.append(element("span", "", format({ dateStyle: "medium" }).format(new Date(day + "T12:00:00"))),
        element("strong", "", formatNumber(count)));
      activity.append(row);
    }
    stats.replaceChildren(element("p", "insight-note", c.VAULT_ARCHIVE_SCOPE + ". " + c.VAULT_ARCHIVE_SAVED_ONLY), grid, activity);
  }

  function showDetails(id) {
    const data = archiveData(model);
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
    meta.append(element("h2", "", event.title), clock("", event.occurred_at, format({ dateStyle: "medium", timeStyle: "short" })));
    heading.append(element("div", "avatar c0", initials(event.title)), meta);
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
    const group = data.groups.get(event.group_id);
    const versions = group?.versions ?? [];
    if (versions.length > 1 || versions.some((version) => version.media.length)) {
      details.append(element("h3", "section-label", c.EDIT_HISTORY));
      for (const [position, version] of versions.entries()) {
        const card = element("section", "version");
        card.append(element("small", "", c.VERSION_PREFIX + (versions.length - position) + " · "),
          clock("", version.changed_at, format({ dateStyle: "medium", timeStyle: "short" })));
        if (version.original_missing) card.append(element("p", "muted", c.PREVIOUS_UNAVAILABLE));
        if (version.body && version !== event.version) card.append(element("pre", "", version.body));
        version.media.forEach(({ filename, kind }, index) => {
          const item = button(filename, "media-attachment", mediaIcons[kind] ?? kind);
          item.disabled = !model.canPlay(version.id, index);
          if (item.disabled) item.title = c.VAULT_ARCHIVE_UNAVAILABLE;
          item.onclick = () => play(version, index, filename);
          card.append(item);
        });
        details.append(card);
      }
    }
    if (event.chat && data.chats.has(event.chat)) {
      const links = element("div", "record-actions");
      const chat = button(c.OPEN_CHAT, "button", "chats");
      chat.onclick = () => {
        chats.value = String(event.chat);
        mode = "all";
        search.value = "";
        filtersOpen = true;
        navigate("feed");
      };
      links.append(chat);
      exclude?.(links, event.chat);
      details.append(links);
    }
    dialog.setAttribute("aria-label", event.title || c.ARCHIVE);
    if (!dialog.open) dialog.showModal();
  }

  function renderState({ capture, reviewRequired } = {}) {
    connection.hidden = !model || active === "settings" || (capture && !reviewRequired);
  }

  function render() {
    if (!model) return;
    const c = copy(), data = archiveData(model);
    title.textContent = c[tabs[active]];
    actions.replaceChildren();
    const addAction = (label, icon, handle, expanded) => {
      const action = button(label, "icon-button round" + (expanded ? " on" : ""), icon);
      if (expanded !== undefined) action.setAttribute("aria-expanded", String(expanded));
      action.onclick = handle;
      actions.append(action);
    };
    if (active === "feed") {
      addAction(c.FILTERS, "filter", () => { filtersOpen = !filtersOpen; render(); }, filtersOpen);
      addAction(c.SEARCH, "search", () => { searchOpen = !searchOpen; render(); if (searchOpen) search.focus(); }, searchOpen);
    }
    addAction(c.REFRESH, "feed", refresh);
    addAction(c.LOCK_APP, "lock", lock);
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
    const selectedChat = chats.value;
    const options = [["", c.ALL_CHATS], ...data.chats];
    chats.replaceChildren(...options.map(([id, name]) => new Option(name, String(id))));
    if (data.chats.has(Number(selectedChat))) chats.value = selectedChat;
    searchWrap.hidden = !searchOpen;
    chats.hidden = !filtersOpen && !chats.value;
    searchForm.hidden = searchWrap.hidden && chats.hidden;
    dateForm.hidden = !filtersOpen && !from.input.value && !to.input.value;
    hint.textContent = c.VAULT_ARCHIVE_SCOPE;
    hint.hidden = !searchOpen;
    const invalid = from.input.value && to.input.value && from.input.value > to.input.value;
    if (active === "feed") {
      if (invalid) feed.replaceChildren(empty(c.VAULT_ARCHIVE_DATES));
      else showFeed(data);
    } else feed.replaceChildren();
    if (active === "gallery") showGallery(data);
    else gallery.replaceChildren();
    if (active === "stats") showStats(data);
    else stats.replaceChildren();
    if (selected && !data.events.some((event) => event.id === selected)) closeDetails();
    renderState(captureState);
    pagination.hidden = active === "settings" || (!more && !older && !status);
    pageStatus.textContent = status ? c["VAULT_ARCHIVE_" + status.toUpperCase()] : older ? c.VAULT_ARCHIVE_WINDOW : "";
    next.hidden = !more && !older;
    next.disabled = Boolean(request);
    next.lastChild.textContent = more
      ? (full ? c.VAULT_ARCHIVE_OLDER : c.VAULT_ARCHIVE_MORE)
      : c.VAULT_ARCHIVE_FIRST;
    clearTimeout(expiry);
    const expires = model.expiresSoonest();
    if (Number.isFinite(expires)) expiry = setTimeout(() => {
      closeDetails();
      media.close();
      render();
    }, Math.min(Math.max(0, expires * 1000 - Date.now()), 2 ** 31 - 1));
  }

  async function load() {
    if (!model || request) return;
    if (!more) return older ? refresh() : undefined;
    if (full) {
      if (!model.nextWindow()) return;
      closeDetails();
      media.close();
      older = true;
      full = false;
    }
    const started = {};
    request = started;
    status = "loading";
    render();
    const page = await model.next();
    if (request !== started) return;
    request = undefined;
    if (page.status === "locked") return accessLost();
    if (page.status === "reset") {
      status = "reset";
      older = full = false;
      more = true;
      closeDetails();
      media.close();
    } else if (page.status === "loaded") {
      more = page.more;
      full = page.windowFull;
      status = page.omitted ? "omitted" : "";
    } else status = "failed";
    render();
  }

  function refresh() {
    if (!model) return;
    request = undefined;
    model.cancel();
    closeDetails();
    media.close();
    more = true;
    full = older = false;
    return load();
  }

  next.onclick = load;
  dialog.addEventListener("close", () => {
    if (!dialog.open) closeDetails();
  });

  function hide() {
    model?.lock();
    model = request = undefined;
    clearTimeout(expiry);
    closeDetails();
    media.close();
    // Remove every user-derived string, listener closure and selected option.
    search.value = "";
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
      searchOpen = filtersOpen = older = full = false;
      more = true;
      status = "";
      build();
      for (const id of ["vault-status", "vault-history-transfer"]) place(id, banners);
      banners.append(connection);
      for (const id of ["vault-scope", "vault-settings", "account-controls"]) place(id, pages.settings);
      frame.hidden = false;
      root.classList.add("vault-layout-open");
      render();
      load();
    },
    hide,
    refresh,
    updateState(state) { captureState = state; renderState(state); },
    openSettings: () => navigate("settings"),
  };
}
