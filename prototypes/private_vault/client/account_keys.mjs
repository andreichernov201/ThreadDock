import { decodePrivateKeyset, encodePrivateKeyset } from "./private_keyset.mjs";
import { parseEnvelope, publicKeyFingerprint } from "./vault_wire.mjs";
import { postVaultJSONAfterAdmission } from "./vault_http.mjs";

const pending = new Map();

function receiveEvent(event, data) {
  if (event === "custom_method_invoked") pending.get(data?.req_id)?.(data);
}

// Only the native cloud bridge. Never log bridge parameters or persist initData.
function post(eventType, eventData) {
  const message = JSON.stringify({ eventType, eventData });
  if (window.TelegramWebviewProxy?.postEvent) {
    window.TelegramWebviewProxy.postEvent(eventType, JSON.stringify(eventData));
  } else if (window.external?.notify) {
    window.external.notify(message);
  } else if (window.parent !== window) {
    window.parent.postMessage(message, "https://web.telegram.org");
  } else {
    throw new Error("Telegram bridge unavailable");
  }
}

export function startTelegram() {
  window.Telegram ??= {};
  window.Telegram.WebView = { receiveEvent };
  window.TelegramGameProxy = { receiveEvent };
  window.TelegramGameProxy_receiveEvent = receiveEvent;
  window.addEventListener("message", (event) => {
    if (event.origin !== "https://web.telegram.org" || event.source !== window.parent) return;
    try {
      const { eventType, eventData } = JSON.parse(event.data);
      receiveEvent(eventType, eventData);
    } catch { /* Unrelated host message. */ }
  });
  post("web_app_ready", {});
  post("web_app_expand", {});
}

function cloud(method, params, signal) {
  signal.throwIfAborted();
  const id = hex(crypto.getRandomValues(new Uint8Array(16)));
  let timer, abort;
  return new Promise((resolve, reject) => {
    abort = () => reject(new Error("Telegram storage unavailable"));
    timer = setTimeout(abort, 8000);
    signal.addEventListener("abort", abort, { once: true });
    pending.set(id, (data) => data.error ? abort() : resolve(data.result));
    post("web_app_invoke_custom_method", { req_id: id, method, params });
  }).finally(() => {
    pending.delete(id);
    clearTimeout(timer);
    signal.removeEventListener("abort", abort);
  });
}

function hex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function accountBinding({ owner_id, vault_id, key_epoch }, recipients) {
  return JSON.stringify(["ThreadDock/account/v1", owner_id, vault_id, key_epoch, recipients.record, recipients.attachment]);
}

export async function removeAccountKeys({ context, recipients }, signal) {
  const key = "td1_" + await publicKeyFingerprint(accountBinding(context, recipients));
  if (!await cloud("deleteStorageValues", { keys: [key] }, signal)) throw new Error();
}

export function telegramAccount(session) {
  // Telegram keeps only the wrapped keyset. The archive never receives this value.
  async function scope(context, recipients, signal) {
    const { owner_id } = context;
    const binding = accountBinding(context, recipients);
    const key = "td1_" + await publicKeyFingerprint(binding);
    const data = { protocol: "threaddock.account.v1", init_data: session.init_data };
    const reply = await postVaultJSONAfterAdmission("/api/private-vault/v2/account", { session, data, signal });
    if (!/^[0-9a-f]{64}$/.test(reply.wrap) || reply.owner !== owner_id) throw new Error();
    const raw = Uint8Array.from(reply.wrap.match(/../g), (b) => parseInt(b, 16));
    const aes = await crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
    raw.fill(0);
    return { key, aes, additionalData: new TextEncoder().encode(binding) };
  }

  async function read({ key, aes, additionalData }, recipients, signal) {
    const result = await cloud("getStorageValues", { keys: [key] }, signal);
    const value = result?.[key];
    if (typeof value !== "string" || value.length > 4096 || !value.startsWith("1.")) throw new Error();
    const bytes = Uint8Array.from(atob(value.slice(2)), (c) => c.charCodeAt(0));
    const algorithm = { name: "AES-GCM", iv: bytes.slice(0, 12), additionalData };
    const clear = new Uint8Array(await crypto.subtle.decrypt(algorithm, aes, bytes.slice(12)));
    try {
      return await decodePrivateKeyset(parseEnvelope(clear), recipients);
    } finally {
      clear.fill(0);
    }
  }

  return {
    async save({ context, recipients, keys, signal }) {
      const account = await scope(context, recipients, signal);
      const { slots } = await encodePrivateKeyset(keys);
      const clear = new TextEncoder().encode(JSON.stringify(slots));
      try {
        const iv = crypto.getRandomValues(new Uint8Array(12));
        const algorithm = { name: "AES-GCM", iv, additionalData: account.additionalData };
        const sealed = new Uint8Array(await crypto.subtle.encrypt(algorithm, account.aes, clear));
        const value = "1." + btoa(String.fromCharCode(...iv, ...sealed));
        if (value.length > 4096) throw new Error();
        await cloud("saveStorageValue", { key: account.key, value }, signal);
        await read(account, recipients, signal);
        return true;
      } finally {
        clear.fill(0);
      }
    },
    async load({ context, recipients, signal }) {
      const account = await scope(context, recipients, signal);
      return { status: "ready", keys: await read(account, recipients, signal) };
    },
    async setLocked() { return true; },
    async forget() { return true; },
  };
}
