import { postVaultJSON } from "./vault_http.mjs";

const encode = value => new TextEncoder().encode(value);
const hex = data => Array.from(new Uint8Array(data), b => b.toString(16).padStart(2, "0")).join("");

// A server cache hit is only a hint. Bind it to the authorized, immutable
// ciphertext and exact ref. Never send a Vault key or accept unsigned text.
export async function historySigner(identity, context) {
  const scope = JSON.stringify([context.owner_id, context.vault_id, context.key_epoch]);
  const input = await crypto.subtle.importKey("raw", encode(identity), "HKDF", false, ["deriveKey"]);
  const key = await crypto.subtle.deriveKey({
    name: "HKDF", hash: "SHA-256", salt: encode(scope), info: encode("ThreadDock/ordinary-history/v1"),
  }, input, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return async (...parts) => hex(await crypto.subtle.sign("HMAC", key, encode(JSON.stringify(parts))));
}

function ordinary(capture) {
  const p = capture?.payload;
  return !capture?.historical_event && p?.ephemeral === false && p.protected === false &&
    p.temporary_kind === null && Array.isArray(p.media) &&
    p.media.every(m => !m.ephemeral && !m.protected) &&
    (p.legacy_import?.media_metadata ?? []).every(m => m.ephemeral === false && m.protected === false);
}

export async function historyPage(option, sign, session, signal) {
  if (!option || !sign || option.consent !== await sign("allow-server-to-read-ordinary-history")) return;
  if (!/^[0-9a-f]{64}$/.test(option.key)) return;
  const raw = Uint8Array.from(option.key.match(/../g), b => parseInt(b, 16));
  const key = await crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
  raw.fill(0);
  const rows = Object.create(null);
  let bytes = 0;
  async function signature(row, value) {
    const body = row.ciphertext;
    const binding = body.startsWith("cached:") ? body :
      "cached:" + body.length + ":" + hex(await crypto.subtle.digest("SHA-256", encode(body)));
    return sign("capture", row.ref, binding, value);
  }
  return {
    async read(row) {
      const match = option.hits?.[row.ref.record_id];
      if (typeof match !== "string") return;
      try {
        const data = Uint8Array.from(atob(match), c => c.charCodeAt(0));
        const body = await crypto.subtle.decrypt({
          name: "AES-GCM", iv: data.subarray(0, 12), additionalData: encode(row.ref.record_id),
        }, key, data.subarray(12));
        const text = new TextDecoder().decode(body);
        const value = text.slice(64);
        if (text.slice(0, 64) !== await signature(row, value)) return;
        const capture = JSON.parse(value);
        if (ordinary(capture)) return capture;
      } catch { /* Invalid hints fall back to the original HPKE record. */ }
    },
    async add(row, capture) {
      if (!option.ticket || !ordinary(capture)) return;
      const value = JSON.stringify(capture);
      const size = 4 * Math.ceil((encode(value).length + 92) / 3) + 40;
      if (size > 65536 || bytes + size > 480 * 1024) return;
      bytes += size;
      const iv = crypto.getRandomValues(new Uint8Array(12));
      const data = await crypto.subtle.encrypt({
        name: "AES-GCM", iv, additionalData: encode(row.ref.record_id),
      }, key, encode(await signature(row, value) + value));
      const sealed = new Uint8Array(12 + data.byteLength);
      sealed.set(iv);
      sealed.set(new Uint8Array(data), 12);
      rows[row.ref.record_id] = btoa(String.fromCharCode(...sealed));
    },
    send() {
      if (!bytes || signal.aborted) return;
      // Cache writes never delay navigation or determine read success.
      postVaultJSON("/api/private-vault/v2/timeline/cache", {
        session, signal: AbortSignal.any([signal, AbortSignal.timeout(6000)]),
        data: { protocol: "threaddock.account.history-cache.v1", init_data: session.init_data, ticket: option.ticket, rows },
      }).catch(() => {});
    },
  };
}
