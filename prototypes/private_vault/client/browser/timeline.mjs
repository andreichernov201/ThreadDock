const words = {
  ru: {
    empty: "Здесь появятся сохранённые сообщения.",
    noMatches: "В загруженных записях совпадений нет.",
    protected: "Защищённое",
    once: "Одноразовое",
    disappearing: "Исчезающее",
    next: "Загрузить записи",
    part: "Загрузить следующую часть",
    edit: "Правка",
    deleted: "Удалено в Telegram",
    originalMissing: "Исходная версия не получена.",
    unknownDeleted: "Удалено, содержимое не получено",
    profileChanged: "Изменение профиля",
    before: "До",
    after: "После",
    message: "Сообщение",
    play: "Открыть",
    cleared: "Экран очищен. Записи в хранилище не удалены.",
    loading: "Загрузка записей…",
    reset: "Эта часть ленты устарела. Загрузите записи снова.",
    omitted: "Часть записей не открылась.",
    unavailable: "Не удалось открыть страницу.",
  },
  en: {
    empty: "Saved messages will appear here.",
    noMatches: "No matches in loaded entries.",
    protected: "Protected",
    once: "View once",
    disappearing: "Disappearing",
    next: "Load entries",
    part: "Load the next part",
    edit: "Edit",
    deleted: "Deleted in Telegram",
    originalMissing: "The original version was not received.",
    unknownDeleted: "Deleted, contents not received",
    profileChanged: "Profile changed",
    before: "Before",
    after: "After",
    message: "Message",
    play: "Open",
    cleared: "Display cleared. Stored records were not deleted.",
    loading: "Loading entries…",
    reset: "This part of the timeline expired. Load the entries again.",
    omitted: "Some entries could not be opened.",
    unavailable: "Could not open the page.",
  },
};
const displayTime = Object.fromEntries(
  Object.keys(words).map((
    locale,
  ) => [locale, new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short" })]),
);

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function eventLabel(version, t) {
  return t({
    deleted: "deleted", edit: "edit", unknown_deleted: "unknownDeleted", profile: "profileChanged",
  }[version.kind] ?? "message");
}

function profileText(part) {
  return [part.title, part.username ? "@" + part.username : ""].filter(Boolean).join(" ");
}

function badges(version, t) {
  const flags = [];
  if (version.protected) flags.push(t("protected"));
  if (version.ephemeral) flags.push(t(version.temporary_kind === "view_once" ? "once" : "disappearing"));
  return flags.join(", ");
}

import { sourceChat } from "../timeline_entry.mjs";

export function timelinePanel(root, accessLost, { media, exclude, locale = () => "ru", lock = accessLost } = {}) {
  const search = root.querySelector("#timeline-search");
  const next = root.querySelector("#timeline-next");
  const clear = root.querySelector("#timeline-clear");
  const lockButton = root.querySelector("#timeline-lock");
  const status = root.querySelector("#timeline-status");
  const list = root.querySelector("#timeline-list");
  const details = root.querySelector("#timeline-details");
  let model, pending, selected, expiry, more = true, full = false;
  const t = (key) => words[locale()][key];

  function report(result, text = "") {
    status.dataset.result = result;
    status.textContent = text;
  }

  function buttons() {
    next.disabled = !model || Boolean(pending) || !more;
    if (root.closest("[data-account]")) next.hidden = !more;
    next.textContent = t(full ? "part" : "next");
  }

  function showDetails() {
    const message = selected ? model?.details(selected) : null;
    details.replaceChildren();
    for (const version of message?.versions ?? []) {
      const row = element("article", "");
      const changed = new Date(version.changed_at * 1000);
      const time = element("time", displayTime[locale()].format(changed));
      time.dateTime = changed.toISOString();
      row.append(
        element("h3", eventLabel(version, t)),
        time,
        element("p", version.body),
      );
      if (version.profile) {
        row.append(element("p", t("before") + ": " + profileText(version.profile.before)),
          element("p", t("after") + ": " + profileText(version.profile.after)));
      }
      if (version.original_missing) row.append(element("p", t("originalMissing")));
      const flags = badges(version, t);
      if (flags) row.append(element("p", flags));
      for (const [index, attachment] of version.media.entries()) {
        const item = element("p", attachment.filename);
        if (media && model.canPlay(version.id, index)) {
          const button = element("button", t("play") + " " + attachment.filename);
          button.className = "button small";
          button.type = "button";
          button.addEventListener("click", () => {
            const view = model;
            media.open((signal) => view.media(version.id, index, signal), attachment.filename, undefined, undefined, undefined, attachment.kind);
          });
          item.append(" ", button);
        }
        row.append(item);
      }
      if (version === message.versions[0]) exclude?.(row, sourceChat(version));
      details.append(row);
    }
  }

  function render() {
    list.replaceChildren();
    for (const row of model?.search(search.value) ?? []) {
      const li = element("li", "");
      const account = root.closest("[data-account]");
      const label = row.latest.historical_event || row.latest.kind === "deleted"
        ? eventLabel(row.latest, t) : row.latest.body || row.latest.title;
      const button = element("button", label.slice(0, 160));
      button.type = "button";
      button.addEventListener("click", () => {
        media?.close();
        selected = row.id;
        showDetails();
      });
      if (account) {
        const heading = element("div", row.latest.title);
        const date = new Date(row.latest.changed_at * 1000);
        if (Number.isFinite(date.getTime())) heading.append(element("time", displayTime[locale()].format(date)));
        li.append(heading, button);
        button.addEventListener("click", () => {
          details.scrollIntoView({ block: "nearest" });
        });
      } else li.append(button, element("span", " " + row.latest.title));
      list.append(li);
    }
    showDetails();
    if (root.closest("[data-account]") && !list.children.length && !pending && !more) {
      list.append(element("li", search.value ? t("noMatches") : t("empty")));
    }
    clearTimeout(expiry);
    const expires = model?.expiresSoonest();
    if (media && Number.isFinite(expires)) {
      expiry = setTimeout(() => {
        media.close();
        render();
      }, Math.min(Math.max(0, expires * 1000 - Date.now()), 2 ** 31 - 1));
    }
  }

  function clearScreen() {
    pending = selected = undefined;
    media?.close();
    search.value = "";
    more = true;
    full = false;
    render();
    buttons();
  }

  function hide() {
    model?.lock();
    model = undefined;
    root.hidden = true;
    clearScreen();
    report("locked");
  }

  search.addEventListener("input", () => {
    selected = undefined;
    media?.close();
    render();
  });
  clear.addEventListener("click", () => {
    model?.cancel();
    clearScreen();
    report("cleared", t("cleared"));
  });
  lockButton.addEventListener("click", lock);
  next.addEventListener("click", async () => {
    if (!model || pending || !more) return;
    if (full && model.nextWindow()) clearScreen();
    const request = {};
    pending = request;
    buttons();
    report("loading", t("loading"));
    const page = await model.next();
    if (pending !== request) return;
    pending = undefined;
    if (page.status === "locked") {
      accessLost();
      return;
    }
    if (page.status === "reset") {
      clearScreen();
      report("reset", t("reset"));
      return;
    }
    if (page.status === "loaded") {
      more = page.more;
      full = page.windowFull;
      report("loaded", page.omitted ? t("omitted") : "");
    } else {
      report(page.status, page.status === "unavailable" ? t("unavailable") : "");
    }
    render();
    buttons();
  });

  return Object.freeze({
    show(nextModel) {
      hide();
      model = nextModel;
      root.hidden = false;
      buttons();
      report("ready");
    },
    hide,
  });
}
