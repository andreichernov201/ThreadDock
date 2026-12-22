const displayTime = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function badges(version) {
  const flags = [];
  if (version.protected) flags.push("Защищённое");
  if (version.ephemeral) flags.push(version.temporary_kind === "view_once" ? "Одноразовое" : "Исчезающее");
  return flags.join(", ");
}

export function timelinePanel(root, lockDevice) {
  const search = root.querySelector("#timeline-search");
  const next = root.querySelector("#timeline-next");
  const clear = root.querySelector("#timeline-clear");
  const lock = root.querySelector("#timeline-lock");
  const status = root.querySelector("#timeline-status");
  const list = root.querySelector("#timeline-list");
  const details = root.querySelector("#timeline-details");
  let model, pending, selected, more = true, full = false;

  function report(result, text = "") {
    status.dataset.result = result;
    status.textContent = text;
  }

  function buttons() {
    next.disabled = !model || Boolean(pending) || !more;
    next.textContent = full ? "Загрузить следующую часть" : "Загрузить записи";
  }

  function showDetails() {
    const message = selected ? model?.details(selected) : null;
    details.replaceChildren();
    for (const version of message?.versions ?? []) {
      const row = element("article", "");
      const changed = new Date(version.changed_at * 1000);
      const time = element("time", displayTime.format(changed));
      time.dateTime = changed.toISOString();
      row.append(
        element("h3", version.kind === "edit" ? "Правка" : "Сообщение"),
        time,
        element("p", version.body),
      );
      const flags = badges(version);
      if (flags) row.append(element("p", flags));
      for (const attachment of version.media) row.append(element("p", attachment.filename));
      details.append(row);
    }
  }

  function render() {
    list.replaceChildren();
    for (const row of model?.search(search.value) ?? []) {
      const li = element("li", "");
      const button = element("button", (row.latest.body || row.latest.title).slice(0, 160));
      button.type = "button";
      button.addEventListener("click", () => {
        selected = row.id;
        showDetails();
      });
      li.append(button, element("span", " " + row.latest.title));
      list.append(li);
    }
    showDetails();
  }

  function clearScreen() {
    pending = selected = undefined;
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
    render();
  });
  clear.addEventListener("click", () => {
    model?.cancel();
    clearScreen();
    report("cleared", "Лента очищена.");
  });
  lock.addEventListener("click", lockDevice);
  next.addEventListener("click", async () => {
    if (!model || pending || !more) return;
    if (full && model.nextWindow()) clearScreen();
    const request = {};
    pending = request;
    buttons();
    report("loading", "Загружаю записи…");
    const page = await model.next();
    if (pending !== request) return;
    pending = undefined;
    if (page.status === "locked") {
      lockDevice();
      return;
    }
    if (page.status === "reset") {
      clearScreen();
      report("reset", "Эта часть ленты устарела. Загрузите записи снова.");
      return;
    }
    if (page.status === "loaded") {
      more = page.more;
      full = page.windowFull;
      report("loaded", page.omitted ? "Часть записей не открылась." : "");
    } else {
      report(page.status, page.status === "unavailable" ? "Не удалось открыть страницу." : "");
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
