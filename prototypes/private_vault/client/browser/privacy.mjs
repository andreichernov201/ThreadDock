import { removeAccountKeys } from "../account_keys.mjs";
import { postVaultJSON } from "../vault_http.mjs";

const words = {
  ru: {
    chats: "Исключённые чаты", allow: "Вернуть", exclude: "Не сохранять этот чат",
    hint: "Чтобы исключить чат, откройте его сообщение в ленте. Ранее сохранённые записи останутся до истечения срока.",
    remove: "Удалить мои данные", cancel: "Отмена",
    warning: "Архив и прежняя история, PIN, настройки, звуки и задания бота будут удалены. Запись остановится на всех устройствах. Отменить удаление нельзя. Переписки в Telegram сохранятся.",
    approve: "Удалить безвозвратно", done: "Данные удалены. Закройте приложение.",
    partial: "Данные бота удалены. Telegram не подтвердил очистку своей копии ключей.",
  },
  en: {
    chats: "Excluded chats", allow: "Include", exclude: "Exclude this chat",
    hint: "Open a message in your timeline to exclude its chat. Saved entries will stay until they expire.",
    remove: "Delete my data", cancel: "Cancel",
    warning: "Your archive, legacy history, PIN, settings, sounds and bot jobs will be deleted permanently. Capture will stop on all devices. Telegram conversations will remain.",
    approve: "Delete permanently", done: "Data deleted. Close the app.",
    partial: "Bot data deleted. Telegram did not confirm removal of its encrypted keys.",
  },
};

export function mountPrivacy(el, { run, login, state, locale, end, report, openSettings }) {
  const button = (id) => {
    const node = document.createElement("button");
    node.id = "privacy-" + id;
    node.type = "button";
    node.className = "button subtle";
    return node;
  };
  const chats = button("chats"), remove = button("remove"), approve = button("approve"), cancel = button("cancel");
  const list = document.createElement("section"), dialog = document.createElement("dialog");
  const warning = document.createElement("p");
  dialog.id = "privacy-dialog";
  dialog.append(warning, cancel, approve);
  el("vault-erase").before(chats, list);
  el("vault-erase").after(remove, dialog);
  let token;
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
  remove.onclick = () => run(async (signal) => {
    const plan = await request("prepare", {}, signal);
    signal.throwIfAborted();
    token = plan.confirmation;
    report("ready", "READY");
    dialog.showModal();
  }, "ERASE_FAILED");
  cancel.onclick = () => dialog.close();
  dialog.onclose = () => { token = undefined; };
  approve.onclick = () => run(async (signal) => {
    const confirmation = token, current = state();
    dialog.close();
    if (!confirmation) throw new Error();
    const result = await request("confirm", { confirmation, action: "delete-account" }, signal);
    signal.throwIfAborted();
    if (!result.deleted) throw new Error();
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
    exclude(row, chat) {
      if (!(chat > 0)) return;
      const action = button("exclude");
      action.textContent = t().exclude;
      action.onclick = () => {
        openSettings?.();
        update(chat, true);
      };
      row.append(action);
    },
    clear() {
      list.replaceChildren();
      token = undefined;
      dialog.close();
    },
    render(phase, busy) {
      chats.hidden = list.hidden = phase !== "ready";
      remove.hidden = !["ready", "empty", "unavailable"].includes(phase);
      el("account-controls").hidden = remove.hidden;
      chats.disabled = remove.disabled = approve.disabled = busy;
      for (const [node, key] of [[chats,"chats"], [remove,"remove"], [approve,"approve"], [cancel,"cancel"], [warning,"warning"]]) {
        node.textContent = t()[key];
      }
    },
  };
}
