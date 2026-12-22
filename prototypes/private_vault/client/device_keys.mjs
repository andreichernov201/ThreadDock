import { accountRecipients, decodePrivateKeyset, encodePrivateKeyset } from "./private_keyset.mjs";
import { recoveryContext } from "./recovery_file.mjs";
import { hasFields, parseEnvelope, publicKeyFingerprint, sameFields } from "./vault_wire.mjs";

const storeName = "keysets";
const lockStore = "owner-locks";
const ownerIndex = "by-owner";
const format = "threaddock.private-vault.device.v2";
const maxKeysetsPerOwner = 8;
const roles = ["attachment", "record"];
const maxBytes = 8192;
export const DEVICE_VAULT_DATABASE = "threaddock-private-vault-device";

async function binding(context, recipients) {
  const scope = recoveryContext(context);
  const expected = accountRecipients(recipients);
  const fingerprints = await Promise.all(
    roles.map((role) => publicKeyFingerprint(expected[role])),
  );
  const key = [
    scope.owner_id,
    scope.vault_id,
    scope.key_epoch,
    ...fingerprints,
  ];
  return {
    owner: scope.owner_id,
    expected,
    key,
    aad: new TextEncoder().encode(JSON.stringify([format, ...key])),
  };
}

function openDatabase(factory) {
  return new Promise((resolve, reject) => {
    const request = factory.open(DEVICE_VAULT_DATABASE, 2);
    let blocked = false;
    request.onupgradeneeded = () => {
      const db = request.result;
      // The unshipped v1 rehearsal rows had no complete keyset identity.
      if (db.objectStoreNames.contains(storeName)) {
        db.deleteObjectStore(storeName);
      }
      db.createObjectStore(storeName).createIndex(ownerIndex, "owner");
      db.createObjectStore(lockStore);
    };
    request.onerror = () => reject(new Error("Device vault is unavailable"));
    request.onblocked = () => {
      blocked = true;
      reject(new Error("Device vault is unavailable"));
    };
    request.onsuccess = () => {
      if (blocked) request.result.close();
      else resolve(request.result);
    };
  });
}

async function transaction(factory, stores, mode, action, signal) {
  signal?.throwIfAborted();
  const db = await openDatabase(factory);
  try {
    signal?.throwIfAborted();
    return await new Promise((resolve, reject) => {
      const tx = db.transaction(stores, mode);
      let result;
      const abort = () => {
        try {
          tx.abort();
        } catch {
          // A transaction that has already committed cannot be aborted.
        }
      };
      signal?.addEventListener("abort", abort, { once: true });
      const cleanup = () => signal?.removeEventListener("abort", abort);
      tx.oncomplete = () => {
        cleanup();
        if (signal?.aborted) reject(signal.reason);
        else resolve(result);
      };
      tx.onabort = tx.onerror = () => {
        cleanup();
        reject(new Error("Device vault is unavailable"));
      };
      try {
        action(tx, (value) => {
          result = value;
        });
      } catch {
        abort();
        cleanup();
        reject(new Error("Device vault is unavailable"));
      }
    });
  } finally {
    db.close();
  }
}

function aes(iv, aad) {
  return { name: "AES-GCM", iv, additionalData: aad, tagLength: 128 };
}

function isDeviceRow(row, owner) {
  if (!hasFields(row, ["format", "owner", "deviceKey", "iv", "sealed"])) {
    return false;
  }
  const key = row.deviceKey;
  return row.format === format && row.owner === owner &&
    key instanceof CryptoKey && key.type === "secret" && !key.extractable &&
    key.algorithm.name === "AES-GCM" && key.algorithm.length === 256 &&
    key.usages.length === 2 && key.usages.includes("decrypt") &&
    key.usages.includes("encrypt") &&
    row.iv instanceof Uint8Array && row.iv.length === 12 &&
    row.sealed instanceof ArrayBuffer && row.sealed.byteLength > 16 &&
    row.sealed.byteLength <= maxBytes;
}

// Only the nonextractable device key and its AEAD ciphertext are stored.
// This is an origin-local convenience, not a boundary against code on the origin.
export function createDeviceKeyStore(factory = globalThis.indexedDB) {
  async function save({ context, recipients, keys, signal }) {
    let clear;
    try {
      signal?.throwIfAborted();
      const { owner, expected, key, aad } = await binding(
        context,
        recipients,
      );
      const packet = await encodePrivateKeyset(keys);
      if (!sameFields(packet.recipients, expected, roles)) {
        throw new Error();
      }
      clear = new TextEncoder().encode(JSON.stringify(packet.slots));
      if (clear.length + 16 > maxBytes) throw new Error();
      const deviceKey = await crypto.subtle.generateKey(
        { name: "AES-GCM", length: 256 },
        false,
        [
          "encrypt",
          "decrypt",
        ],
      );
      const iv = crypto.getRandomValues(new Uint8Array(12));
      const sealed = await crypto.subtle.encrypt(
        aes(iv, aad),
        deviceKey,
        clear,
      );
      clear.fill(0);
      clear = undefined;
      return await transaction(
        factory,
        [storeName],
        "readwrite",
        (tx, result) => {
          const store = tx.objectStore(storeName);
          const existing = store.getKey(key);
          existing.onsuccess = () => {
            const count = store.index(ownerIndex).count(owner);
            count.onsuccess = () => {
              if (
                existing.result === undefined &&
                count.result >= maxKeysetsPerOwner
              ) {
                result(false);
                return;
              }
              store.put(
                { format, owner, deviceKey, iv, sealed },
                key,
              );
              result(true);
            };
          };
        },
        signal,
      );
    } catch {
      return false;
    } finally {
      clear?.fill(0);
    }
  }

  async function load({ context, recipients, allowLocked = false, signal }) {
    let clear;
    try {
      const { owner, expected, key, aad } = await binding(
        context,
        recipients,
      );
      const { row, locked } = await transaction(
        factory,
        [storeName, lockStore],
        "readonly",
        (tx, result) => {
          const get = tx.objectStore(storeName).get(key);
          const lock = tx.objectStore(lockStore).get(owner);
          lock.onsuccess = () =>
            result({
              row: get.result,
              locked: lock.result === true,
            });
        },
        signal,
      );
      if (row === undefined) return { status: "missing" };
      if (!isDeviceRow(row, owner)) return { status: "recover" };
      if (locked && !allowLocked) return { status: "locked" };
      clear = new Uint8Array(
        await crypto.subtle.decrypt(
          aes(row.iv, aad),
          row.deviceKey,
          row.sealed,
        ),
      );
      const slots = parseEnvelope(clear);
      clear.fill(0);
      clear = undefined;
      const keys = await decodePrivateKeyset(slots, expected);
      signal?.throwIfAborted();
      return { status: "ready", keys };
    } catch {
      return { status: "recover" };
    } finally {
      clear?.fill(0);
    }
  }

  async function setLocked(ownerId, locked, signal) {
    try {
      await transaction(factory, [lockStore], "readwrite", (tx) => {
        const locks = tx.objectStore(lockStore);
        if (locked) locks.put(true, ownerId);
        else locks.delete(ownerId);
      }, signal);
      return true;
    } catch {
      return false;
    }
  }

  async function forget(ownerId) {
    try {
      await transaction(
        factory,
        [storeName, lockStore],
        "readwrite",
        (tx) => {
          tx.objectStore(lockStore).delete(ownerId);
          const keys = tx.objectStore(storeName);
          const cursor = keys.index(ownerIndex).openKeyCursor(
            ownerId,
          );
          cursor.onsuccess = () => {
            const item = cursor.result;
            if (!item) return;
            keys.delete(item.primaryKey);
            item.continue();
          };
        },
      );
      return true;
    } catch {
      return false;
    }
  }

  return Object.freeze({ save, load, setLocked, forget });
}
