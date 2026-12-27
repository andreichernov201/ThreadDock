import { postVaultJSON, VaultHTTPError } from "../vault_http.mjs";

const copy = {
  ru: {
    enable: "Установить PIN",
    change: "Изменить PIN",
    disable: "Отключить PIN",
    current: "Текущий PIN",
    next: "Новый PIN · 6–12 цифр",
    repeat: "Повторите новый PIN",
    cancel: "Отмена",
    mismatch: "Введённые PIN не совпадают.",
    hint: "PIN потребуется на всех устройствах. Восстановить забытый PIN нельзя.",
    saved: "PIN сохранён. Другие сеансы архива завершены.",
    removed: "PIN отключён.",
    failed: "Не удалось изменить PIN. Проверьте текущий PIN и повторите.",
    wait: "Слишком много попыток. Попробуйте через 5 минут.",
  },
  en: {
    enable: "Set PIN",
    change: "Change PIN",
    disable: "Disable PIN",
    current: "Current PIN",
    next: "New PIN · 6–12 digits",
    repeat: "Repeat new PIN",
    cancel: "Cancel",
    mismatch: "The PINs do not match.",
    hint: "You will need your PIN on every device. Forgotten PINs cannot be recovered.",
    saved: "PIN saved. Other archive sessions have ended.",
    removed: "PIN disabled.",
    failed: "Could not update your PIN. Check your current PIN and try again.",
    wait: "Too many attempts. Try again in 5 minutes.",
  },
};

function button(id, submit = false) {
  const node = document.createElement("button");
  node.type = submit ? "submit" : "button";
  node.id = "archive-pin-" + id;
  node.className = "button " + (submit ? "primary" : "subtle");
  return node;
}

function field(form, id) {
  const label = document.createElement("label");
  const input = document.createElement("input");
  Object.assign(input, {
    id: "archive-pin-" + id, type: "password", inputMode: "numeric", pattern: "[0-9]{6,12}",
    maxLength: 12, required: true, autocomplete: "off",
  });
  label.htmlFor = input.id;
  form.append(label, input);
  return { label, input };
}

export function mountPin(anchor, { run, login, changed }) {
  const edit = button("edit"), remove = button("remove"), save = button("save", true), cancel = button("cancel");
  const form = document.createElement("form");
  form.className = "panel";
  form.hidden = true;
  const hint = document.createElement("p");
  const message = document.createElement("div");
  message.setAttribute("role", "status");
  const current = field(form, "current"), next = field(form, "new"), repeat = field(form, "repeat");
  form.append(hint, save, cancel);
  anchor.before(edit, remove, form, message);

  let disabling = false;
  function clear() {
    form.reset();
    form.hidden = true;
    message.textContent = "";
  }

  function render(visible, busy) {
    const user = login();
    edit.hidden = !visible || !form.hidden;
    remove.hidden = edit.hidden || !user?.hasPin;
    if (!visible) return clear();
    const text = copy[user.locale];
    edit.textContent = user.hasPin ? text.change : text.enable;
    remove.textContent = text.disable;
    cancel.textContent = text.cancel;
    for (const control of [edit, remove, ...form.elements]) control.disabled = busy;
    current.input.disabled ||= !user.hasPin;
    next.input.disabled ||= disabling;
    repeat.input.disabled ||= disabling;
  }

  function open(disable) {
    clear();
    const user = login(), text = copy[user.locale];
    disabling = disable;
    current.label.textContent = text.current;
    next.label.textContent = text.next;
    repeat.label.textContent = text.repeat;
    current.input.hidden = current.label.hidden = !user.hasPin;
    for (const item of [next, repeat]) item.input.hidden = item.label.hidden = disable;
    hint.textContent = disable ? "" : text.hint;
    save.textContent = disable ? text.disable : edit.textContent;
    form.hidden = false;
    render(true, false);
    (user.hasPin ? current : next).input.focus();
  }

  edit.onclick = () => open(false);
  remove.onclick = () => open(true);
  cancel.onclick = () => { clear(); render(true, false); edit.focus(); };
  form.onsubmit = (event) => {
    event.preventDefault();
    if (form.hidden || save.disabled) return;
    const user = login(), text = copy[user.locale];
    if (!disabling && next.input.value !== repeat.input.value) {
      message.textContent = text.mismatch;
      repeat.input.select();
      return;
    }
    const currentPin = current.input.value;
    const newPin = disabling ? "" : next.input.value;
    form.reset();
    message.textContent = "";
    run(async (signal) => {
      try {
        const result = await postVaultJSON("/api/private-vault/v2/pin", {
          session: user.session, signal,
          data: {
            protocol: "threaddock.account.pin.v1", init_data: user.session.init_data,
            current_pin: currentPin, new_pin: newPin,
          },
        });
        signal.throwIfAborted();
        if (result.ok !== true) throw new Error();
        clear();
        changed(Boolean(newPin));
        message.textContent = newPin ? text.saved : text.removed;
      } catch (error) {
        if (!signal.aborted) {
          message.textContent = error instanceof VaultHTTPError && error.status === 429 ? text.wait : text.failed;
        }
        throw error;
      }
    }, "PIN_FAILED");
  };
  return { clear, render };
}
