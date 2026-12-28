import { catalogs } from "../archive_texts.js";
import { postVaultJSON, VaultHTTPError } from "../vault_http.mjs";

function node(tag, className = "", text = "") {
  const part = document.createElement(tag);
  part.className = className;
  part.textContent = text;
  return part;
}

const timeValue = (minutes) => minutes < 0 ? "" : [Math.floor(minutes / 60), minutes % 60].map(n => String(n).padStart(2, "0")).join(":");
const minutes = (input) => input.value ? input.valueAsNumber / 60000 : -1;
const split = (field) => field.value.split(",").map(word => word.trim()).filter(Boolean);

export function accountSettings({ login, locale, accessLost }) {
  const fields = node("div", "vault-options-grid"), group = node("div", "vault-options-grid");
  let controller;

  async function send(section, values, signal) {
    const session = login().session;
    return postVaultJSON("/api/private-vault/v2/actions", {
      session, signal, data: { protocol: "threaddock.account.actions.v1", init_data: session.init_data, section, values },
    });
  }

  function build(state, chats, signal) {
    const c = catalogs[locale()], t = c.VAULT_ACTIONS;
    fields.replaceChildren();
    function form(section, title, description, save) {
      const card = node("form", "panel setting-card");
      card.id = "vault-" + section;
      card.append(node("h2", "", title), node("p", "description", description));
      const footer = node("div", "setting-footer"), submit = node("button", "button primary", c.SAVE);
      const status = node("p", "setting-result");
      status.setAttribute("role", "status");
      footer.append(submit);
      card.append(footer, status);
      card.oninput = () => { status.textContent = ""; };
      card.onsubmit = async (event) => {
        event.preventDefault();
        if (submit.disabled) return;
        const values = save();
        submit.disabled = true;
        status.textContent = "";
        try {
          const saved = await send(section, values, signal);
          if (signal.aborted) return;
          if (section === "group") renderGroup(saved);
          else status.textContent = c.SETTINGS_SAVED;
        } catch (error) {
          if (signal.aborted) return;
          if (error instanceof VaultHTTPError && [401, 423].includes(error.status)) return accessLost();
          status.textContent = section === "group" ? t.error : c.SAVE_FAILED_HELP;
        } finally { submit.disabled = false; }
      };
      (section === "group" ? group : fields).append(card);
      return { card, footer, submit, status };
    }
    function field(parent, title, type, value) {
      const row = node("label", ["checkbox", "select"].includes(type) ? "setting-row" : "field");
      const input = node(["textarea", "select"].includes(type) ? type : "input");
      if (input.tagName === "INPUT") input.type = type;
      input.autocomplete = "off";
      if (type === "checkbox") input.checked = value;
      else input.value = value ?? "";
      row.append(node("span", "", title), input);
      if (parent.footer) parent.footer.before(row);
      else parent.append(row);
      return input;
    }

    const read = form("read", c.MARK_MESSAGES_READ, t.read, () => ({
      read_mode: mode.value, selected: choices.filter(([, input]) => input.checked).map(([id]) => id),
    }));
    const mode = field(read, c.CHATS, "select");
    for (const [value, label] of [["none", c.DO_NOT_MARK_READ], ["all", c.ALL_CHATS], ["selected", c.SELECTED_CHATS]]) {
      mode.append(new Option(label, value));
    }
    mode.value = state.read_mode;
    const selected = node("div", "vault-selected");
    const names = new Map(state.selected.map(id => [id, String(id)]));
    for (const [id, title] of chats) if (id > 0) names.set(id, title);
    selected.append(node("p", "description", names.size ? t.selected : t.empty));
    const choices = Array.from(names, ([id, title]) => [id, field(selected, title, "checkbox", state.selected.includes(id))]);
    read.footer.before(selected);
    mode.onchange = () => { selected.hidden = mode.value !== "selected"; };
    mode.onchange();

    const notices = form("notices", c.NOTIFICATIONS, t.notices, () => ({
      ...Object.fromEntries(toggles.map(([key, box]) => [key, box.checked])),
      quiet_start: minutes(start), quiet_end: minutes(end), timezone_name: (start.value || end.value) ? Intl.DateTimeFormat().resolvedOptions().timeZone || state.timezone_name : state.timezone_name,
    }));
    const toggles = [["notify_enabled", c.NOTIFICATIONS], ["notify_edits", c.NOTIFY_EDITS],
      ["notify_deletes", c.NOTIFY_DELETIONS], ["notify_keywords", c.NOTIFY_KEYWORDS],
      ["hide_content", c.HIDE_MESSAGE_TEXT_IN_NOTIFICATIONS]].map(([key, label]) => [key, field(notices, label, "checkbox", state[key])]);
    const hours = node("div", "two-fields");
    notices.footer.before(hours);
    const start = field(hours, t.start, "time", timeValue(state.quiet_start));
    const end = field(hours, t.end, "time", timeValue(state.quiet_end));

    const keywords = form("words", c.KEYWORDS, t.words, () => ({
      keywords: split(include), exclusions: split(exclude), whole_words: whole.checked,
    }));
    const include = field(keywords, c.KEYWORDS, "textarea", state.keywords.join(", "));
    const exclude = field(keywords, t.exclude, "textarea", state.exclusions.join(", "));
    const whole = field(keywords, c.WHOLE_WORDS, "checkbox", state.whole_words);

    function renderGroup(value) {
      group.replaceChildren();
      const panel = form("group", c.ARCHIVE_GROUP, c.VAULT_REQUIREMENTS + " " + t.group,
        () => ({ group: value.group ? null : Number(id.value) }));
      if (value.group) {
        panel.footer.before(node("p", "description", c.VAULT_CONNECTED + value.group));
        panel.submit.className = "button subtle";
        panel.submit.textContent = t.disconnect;
        return;
      }
      const picker = node("button", "button primary", c.CHOOSE_A_GROUP);
      picker.type = "button";
      picker.onclick = async () => {
        picker.disabled = true;
        panel.status.textContent = c.PREPARING_GROUP_PICKER;
        try {
          await send("picker", {}, signal);
          if (!signal.aborted) panel.status.textContent = t.picker;
        } catch (error) {
          if (signal.aborted) return;
          if (error instanceof VaultHTTPError && [401, 423].includes(error.status)) return accessLost();
          panel.status.textContent = t.error;
        } finally { picker.disabled = false; }
      };
      const manual = node("details");
      manual.append(node("summary", "description", t.groupId));
      panel.card.append(picker, panel.status, manual);
      const id = field(manual, t.groupId, "text");
      id.required = true;
      id.pattern = "-[1-9][0-9]{1,15}";
      manual.append(panel.footer);
      panel.submit.textContent = t.connect;
      panel.submit.className = "button subtle";
    }
    renderGroup(state);
  }

  async function open(chats) {
    if (controller) return;
    controller = new AbortController();
    const { signal } = controller;
    const c = catalogs[locale()];
    fields.replaceChildren(node("p", "muted", c.VAULT_ARCHIVE_LOADING));
    try {
      const state = await send("load", {}, signal);
      if (!signal.aborted) build(state, chats, signal);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof VaultHTTPError && [401, 423].includes(error.status)) return accessLost();
      controller = undefined;
      const retry = node("button", "button", c.RETRY);
      retry.onclick = () => open(chats);
      fields.replaceChildren(retry);
    }
  }
  return { fields, group, open, clear() {
    controller?.abort();
    controller = undefined;
    fields.replaceChildren();
    group.replaceChildren();
  }};
}
