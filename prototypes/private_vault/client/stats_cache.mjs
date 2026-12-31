// A summary contains numeric observations, not message text. Nevertheless it
// belongs to the archive and is encrypted with a key derived only on-device.
// A server-verified revision must match before any saved summary is used.
const encoder = new TextEncoder(), decoder = new TextDecoder();
const fields = ["messages", "activity", "deletions", "files"];
const format = 1;

function database() {
  return new Promise((resolve, reject) => {
    if (!globalThis.indexedDB) return reject(new Error());
    const request = indexedDB.open("threaddock-archive-stats", 1);
    let closed = false;
    function fail() { closed = true; clearTimeout(timer); reject(new Error()); }
    const timer = setTimeout(fail, 1500);
    request.onupgradeneeded = () => request.result.createObjectStore("summaries");
    request.onerror = request.onblocked = fail;
    request.onsuccess = () => {
      clearTimeout(timer);
      if (closed) request.result.close();
      else resolve(request.result);
    };
  });
}

async function transaction(mode, action) {
  const db = await database();
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction("summaries", mode);
      const req = action(tx.objectStore("summaries"));
      tx.oncomplete = () => resolve(req.result);
      tx.onabort = tx.onerror = () => reject(new Error());
    });
  } finally { db.close(); }
}

export function statsFreshness(value) {
  const revision = value?.timeline_revision, until = value?.timeline_valid_until;
  if (typeof revision !== "string" || !/^[\w.:-]{1,256}$/.test(revision) ||
    !(until === null || Number.isSafeInteger(until) && until > Date.now() / 1000) ||
    typeof value.ordinary !== "boolean") return null;
  const erasure = value.timeline_erasure_revision;
  if (typeof erasure !== "string" || !/^[\w.:-]{1,256}$/.test(erasure)) return null;
  return { revision, until, ordinary: value.ordinary, erasure, orderComplete: value.timeline_order_complete !== false };
}

export function sameErasure(a, b) {
  return Boolean(a && b && a.erasure === b.erasure && a.ordinary === b.ordinary &&
    (a.until === null || a.until > Date.now() / 1000));
}

export function sameFreshness(a, b) {
  return Boolean(a && b && a.revision === b.revision && a.until === b.until && sameErasure(a, b) &&
    (a.until === null || a.until > Date.now() / 1000));
}

export async function statisticsCache(identity, context) {
  const scope = JSON.stringify([context.owner_id, context.vault_id, context.key_epoch]);
  const id = String(context.owner_id);
  const input = await crypto.subtle.importKey("raw", encoder.encode(identity), "HKDF", false, ["deriveKey"]);
  const key = await crypto.subtle.deriveKey({ name: "HKDF", hash: "SHA-256", salt: encoder.encode(scope),
    info: encoder.encode("ThreadDock/archive-statistics/v1") }, input, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
  const binding = freshness => encoder.encode(JSON.stringify([format, scope, freshness.revision, freshness.erasure, freshness.until, freshness.ordinary]));
  return {
    async get(freshness) {
      if (!sameFreshness(freshness, freshness)) return undefined;
      try {
        const saved = await transaction("readonly", store => store.get(id));
        if (!saved) return undefined;
        const data = await crypto.subtle.decrypt({ name: "AES-GCM", iv: saved.iv,
          additionalData: binding(freshness) }, key, saved.data);
        const index = JSON.parse(decoder.decode(data));
        const expires = index.expires === null ? Infinity : index.expires;
        if (!(expires > Date.now() / 1000) || !fields.every(field => Array.isArray(index[field]))) return undefined;
        return { complete: true, expires, ...Object.fromEntries(fields.map(field => [field, new Map(index[field])])) };
      } catch { return undefined; }
    },
    async save(index, freshness, signal) {
      if (!index.complete || !(index.expires > Date.now() / 1000) || !sameFreshness(freshness, freshness) || signal?.aborted) return;
      try {
        const iv = crypto.getRandomValues(new Uint8Array(12));
        const value = encoder.encode(JSON.stringify({ expires: Number.isFinite(index.expires) ? index.expires : null,
          ...Object.fromEntries(fields.map(field => [field, Array.from(index[field])])) }));
        const data = await crypto.subtle.encrypt({ name: "AES-GCM", iv, additionalData: binding(freshness) }, key, value);
        value.fill(0);
        if (!signal?.aborted) await transaction("readwrite", store => store.put({ iv, data }, id));
      } catch { /* Device storage may be disabled or full. Session still works. */ }
    },
    async clear() {
      try { await transaction("readwrite", store => store.delete(id)); } catch { /* Unavailable storage. */ }
    },
  };
}
