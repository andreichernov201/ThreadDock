import { catalogs } from "../archive_texts.js";
import { accountSettings } from "./account_settings.mjs";
import { removeAccountKeys } from "../account_keys.mjs";
import { postVaultJSON } from "../vault_http.mjs";

const words = {
  ru: {
    storage: "Срок хранения применяется к новым сообщениям и вложениям.", security: "PIN потребуется при открытии архива на всех устройствах.", seconds: " с",
    chats: "Исключённые чаты", allow: "Вернуть", exclude: "Не сохранять этот чат",
    hint: "Чтобы исключить чат, откройте его сообщение в ленте. Ранее сохранённые записи останутся до истечения срока.",
    remove: "Удалить мои данные", cancel: "Отмена",
    warning: "Архив и прежняя история, PIN, настройки, звуки и задания бота будут удалены. Запись остановится на всех устройствах. Отменить удаление нельзя. Переписки в Telegram сохранятся.",
    approve: "Удалить безвозвратно", done: "Данные удалены. Закройте приложение.",
    partial: "Данные бота удалены. Telegram не подтвердил очистку своей копии ключей.",
  },
  en: {
    storage: "Retention applies to new messages and attachments.", security: "Opening the archive will require a PIN on every device.", seconds: " s",
    chats: "Excluded chats", allow: "Include", exclude: "Exclude this chat",
    hint: "Open a message in your timeline to exclude its chat. Saved entries will stay until they expire.",
    remove: "Delete my data", cancel: "Cancel",
    warning: "Your archive, legacy history, PIN, settings, sounds and bot jobs will be deleted permanently. Capture will stop on all devices. Telegram conversations will remain.",
    approve: "Delete permanently", done: "Data deleted. Close the app.",
    partial: "Bot data deleted. Telegram did not confirm removal of its encrypted keys.",
  },
};

export function mountPrivacy(el, { run, accessLost, login, state, locale, end, report, openSettings, confirmOrdinary, modeChanged, preference, purgeStats }) {
  const button = (id) => {
    const node = document.createElement("button");
    node.id = "privacy-" + id;
    node.type = "button";
    node.className = "button subtle";
    return node;
  };
  const chats = button("chats"), remove = button("remove"), approve = button("approve"), cancel = button("cancel");
  const list = document.createElement("section"), dialog = document.createElement("dialog");
  const warning = document.createElement("p"), dialogTitle = document.createElement("h2");
  dialogTitle.id = "privacy-dialog-title";
  dialog.id = "privacy-dialog";
  dialog.setAttribute("aria-labelledby", dialogTitle.id);
  dialog.append(dialogTitle, warning, cancel, approve);
  const preferences = document.createElement("section");
  preferences.className = "panel setting-card";
  const actions = accountSettings({ login, locale, accessLost, confirmOrdinary, modeChanged });
  const panel = el("vault-settings"), toggle = el("vault-capture");
  panel.classList.add("setting-card");
  const help = document.createElement("p"), protection = document.createElement("p");
  help.className = protection.className = "description";
  const capture = document.createElement("div"), caption = document.createElement("span");
  capture.className = "setting-row";
  toggle.className = "capture-toggle";
  toggle.setAttribute("role", "switch");
  capture.append(caption, toggle);
  const retention = document.createElement("div");
  retention.className = "setting-row";
  retention.append(el("vault-retention-label"), el("vault-retention"));
  panel.querySelector("h2").after(help);
  panel.append(capture, retention);
  const management = document.createElement("section"), footer = document.createElement("div");
  management.className = "panel setting-card danger-card";
  footer.className = "setting-footer";
  const heading = document.createElement("h2"), deletion = document.createElement("h2");
  const row = document.createElement("label"), label = document.createElement("span");
  const timer = document.createElement("select");
  timer.id = "vault-auto_lock";
  timer.onchange = () => preference(Number(timer.value));
  row.append(label, timer);
  row.className = "setting-row";
  preferences.append(heading, protection, row);
  const pin = document.createElement("section");
  pin.className = "setting-footer vault-security";
  preferences.append(pin);
  management.append(deletion, footer);
  footer.append(el("vault-erase"), remove);
  panel.append(chats, list);
  el("account-controls").className = "vault-options-grid";
  el("account-controls").append(actions.fields, actions.group, preferences, management);
  el("account-controls").after(dialog);
  let token;
  let previous;
  const t = () => words[locale()];
  function request(action, fields, signal) {
    const session = login().session;
    return postVaultJSON("/api/private-vault/v2/privacy/" + action, {
      session, signal, data: { protocol: "threaddock.privacy.v1", init_data: session.init_data, ...fields },
    });
  }
  function update(chat = null, exclude = null) {
    run(async (signal) => {
      const result = await request("chats", { chat, exclude }, signal);
      signal.throwIfAborted();
      list.replaceChildren();
      const p = document.createElement("p");
      p.textContent = t().hint;
      list.append(p);
      for (const id of result.chats) {
        const row = button("allow-" + id);
        row.textContent = t().allow + " · " + id;
        row.onclick = () => update(id, false);
        list.append(row);
      }
      report("ready", "READY");
      list.scrollIntoView({ block: "nearest" });
    });
  }
  chats.onclick = () => list.childElementCount ? list.replaceChildren() : update();
  remove.onclick = () => {
    const status = el("vault-status");
    previous = { result: status.dataset.result, text: status.textContent };
    return run(async (signal) => {
      const plan = await request("prepare", {}, signal);
      signal.throwIfAborted();
      token = plan.confirmation;
      dialog.showModal();
    }, "ERASE_FAILED");
  };
  cancel.onclick = () => dialog.close();
  dialog.onclose = () => {
    token = undefined;
    if (!previous) return;
    const status = el("vault-status");
    status.dataset.result = previous.result;
    status.textContent = previous.text;
    previous = undefined;
  };
  approve.onclick = () => run(async (signal) => {
    const confirmation = token, current = state();
    previous = undefined;
    dialog.close();
    if (!confirmation) throw new Error();
    const result = await request("confirm", { confirmation, action: "delete-account" }, signal);
    signal.throwIfAborted();
    if (!result.deleted) throw new Error();
    await purgeStats?.();
    end();
    const status = el("vault-status");
    status.dataset.result = "deleted";
    status.textContent = t().done;
    if (current?.recipients) {
      try { await removeAccountKeys(current, new AbortController().signal); }
      catch { status.textContent = t().partial; }
    }
  }, "ERASE_FAILED");
  return {
    pin, retention, open: actions.open,
    exclude(row, chat) {
      if (!(chat > 0)) return;
      const action = button("exclude");
      action.className = "danger";
      action.textContent = t().exclude;
      action.onclick = () => {
        openSettings?.();
        update(chat, true);
      };
      row.append(action);
    },
    clear() {
      actions.clear();
      list.replaceChildren();
      token = previous = undefined;
      dialog.close();
    },
    render(phase, busy) {
      preferences.hidden = pin.hidden = phase !== "ready";
      deletion.hidden = phase !== "ready";
      if (phase === "ready") {
        const c = catalogs[locale()], duration = login().autoLock;
        heading.textContent = c.PRIVACY_AND_SECURITY;
        panel.querySelector("h2").textContent = c.ARCHIVING;
        help.textContent = t().storage;
        protection.hidden = row.hidden = !login().hasPin;
        protection.textContent = t().security;
        caption.textContent = c.ARCHIVING_SETTING;
        deletion.textContent = c.YOUR_DATA;
        label.textContent = c.AUTO_LOCK_TITLE;
        const values = [...new Set([60, 300, 900, 1800, duration])].sort((a, b) => a - b);
        timer.replaceChildren(...values.map((n) =>
          new Option(n % 60 ? n + t().seconds : n / 60 + c.MINUTE_UNIT, String(n))));
        timer.value = String(duration);
        timer.disabled = busy;
      }
      chats.hidden = list.hidden = phase !== "ready";
      remove.hidden = !["ready", "empty", "unavailable"].includes(phase);
      el("account-controls").hidden = remove.hidden;
      chats.disabled = remove.disabled = approve.disabled = busy;
      dialogTitle.textContent = t().remove;
      for (const [node, key] of [[chats,"chats"], [remove,"remove"], [approve,"approve"], [cancel,"cancel"], [warning,"warning"]]) {
        node.textContent = t()[key];
      }
    },
  };
}
