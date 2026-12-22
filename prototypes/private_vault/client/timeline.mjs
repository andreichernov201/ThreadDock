import { publicRecordKey, readHpkeMessage } from "./hpke_vault.mjs";
import { searchTimeline, timelineGroups, timelineVersion } from "./timeline_entry.mjs";
import {
  readTimelinePage,
  TIMELINE_PAGE_SIZE,
  TimelineAccessLost,
  timelineScope,
  TimelineWindowExpired,
} from "./timeline_page.mjs";
import { ciphertextBytes, publicKeyFingerprint } from "./vault_wire.mjs";

const maxPages = 8;
const unixSeconds = () => Math.floor(Date.now() / 1000);

// The adapter is already bound to the verified account. It receives only the
// page cursor and limit. Search and message details do not call the adapter.
export async function openPrivateTimeline({ context, recordRecipient, keyPair, readPage, now = unixSeconds }) {
  const scope = timelineScope(context);
  const initialKeys = { publicKey: keyPair.publicKey, privateKey: keyPair.privateKey };
  const publicKey = await publicRecordKey(initialKeys.publicKey);
  if (publicKey !== recordRecipient || typeof readPage !== "function" || typeof now !== "function") {
    throw new Error("Cannot open private vault timeline");
  }
  const fingerprint = await publicKeyFingerprint(publicKey);
  let keys = initialKeys;
  let adapter = readPage;
  let operation, cursor = null, complete = false, pages = 0;
  let seen = new Set([null]);
  const versions = new Map();
  const aliases = new Map();
  const seenRecords = new Set();

  function clearWindow(start = null) {
    versions.clear();
    aliases.clear();
    seenRecords.clear();
    cursor = start;
    complete = false;
    pages = 0;
    seen = new Set([start]);
  }

  function cancel() {
    const pending = operation;
    operation = undefined;
    clearWindow();
    pending?.abort();
  }

  function lock() {
    keys = adapter = undefined;
    cancel();
  }

  function groups() {
    const time = now();
    for (const [id, version] of versions) {
      if (version.expires !== null && version.expires <= time) versions.delete(id);
    }
    return timelineGroups(versions.values(), aliases);
  }

  function add(version) {
    const { message, view } = version;
    if (seenRecords.has(view.id)) return false;
    seenRecords.add(view.id);
    if (!aliases.has(message)) aliases.set(message, view.id);
    versions.set(view.id, version);
    return true;
  }

  async function next() {
    if (!keys) return { status: "locked" };
    if (operation) return { status: "busy" };
    if (complete) return { status: "complete" };
    if (pages >= maxPages) return { status: "window_full" };
    const pending = new AbortController();
    operation = pending;
    const activeKeys = keys;
    const activeCursor = cursor;
    const current = () => operation === pending && !pending.signal.aborted;
    try {
      const page = await adapter({ cursor: activeCursor, limit: TIMELINE_PAGE_SIZE }, pending.signal);
      if (!current()) return { status: "cancelled" };
      const incoming = readTimelinePage(page, scope, fingerprint, activeCursor, seen, now());
      const staged = [];
      let omitted = incoming.omitted;
      for (const row of incoming.records) {
        try {
          const capture = await readHpkeMessage({
            keyPair: activeKeys,
            ciphertext: ciphertextBytes(row),
            expected: row.ref,
            ownerId: scope.owner_id,
          });
          if (!current()) return { status: "cancelled" };
          staged.push(timelineVersion(row.ref, capture));
        } catch {
          omitted++;
        }
        if (!current()) return { status: "cancelled" };
      }
      const time = now();
      let opened = 0;
      for (const version of staged) {
        if (version.expires !== null && version.expires <= time) omitted++;
        else if (add(version)) opened++;
      }
      cursor = incoming.next;
      complete = cursor === null;
      if (!complete) seen.add(cursor);
      pages++;
      return { status: "loaded", opened, omitted, more: !complete, windowFull: pages >= maxPages && !complete };
    } catch (error) {
      if (!current()) return { status: "cancelled" };
      if (error instanceof TimelineAccessLost) {
        lock();
        return { status: "locked" };
      }
      if (error instanceof TimelineWindowExpired) {
        clearWindow();
        return { status: "reset" };
      }
      return { status: "unavailable" };
    } finally {
      if (current()) operation = undefined;
    }
  }

  return Object.freeze({
    next,
    cancel,
    lock,
    nextWindow() {
      if (!keys || operation || complete || pages < maxPages) return false;
      clearWindow(cursor);
      return true;
    },
    search(query = "") {
      return keys && typeof query === "string" ? searchTimeline(groups(), query) : [];
    },
    details(id) {
      return keys ? groups().find((group) => group.id === id) ?? null : null;
    },
  });
}
