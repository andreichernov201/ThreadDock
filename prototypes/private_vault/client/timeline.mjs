import { publicRecordKey, readHpkeMessage } from "./hpke_vault.mjs";
import { searchTimeline, timelineEvents, timelineGroups, timelineVersion, viewWithMedia } from "./timeline_entry.mjs";
import {
  readTimelinePage,
  TIMELINE_PAGE_SIZE,
  TIMELINE_CIPHERTEXT_BYTES,
  TimelineAccessLost,
  TimelineRateLimited,
  timelineScope,
  TimelineWindowExpired,
} from "./timeline_page.mjs";
import { isOpaqueId } from "./vault_format.mjs";
import { ciphertextBytes, publicKeyFingerprint } from "./vault_wire.mjs";

const pairedPages = 8;
const accountPages = 32;
// Even if every page is full, the owner view never keeps more than this
// encoded-size equivalent of decrypted entries plus bounded object overhead.
const accountWindowBytes = 6 * 1024 * 1024;
const unixSeconds = () => Math.floor(Date.now() / 1000);

// Only freshly sealed ordinary capture links have the exact same expiry and epochs as their parent.
function ordinaryLinks(ref, payload, accepts) {
  if (payload.protected || payload.ephemeral || Object.hasOwn(payload, "legacy_import")) return [];
  return payload.media.map(({ attachment_id, mime_type }) =>
    isOpaqueId(attachment_id) && attachment_id !== ref.record_id &&
      payload.media.filter((item) => item.attachment_id === attachment_id).length === 1 &&
      accepts(mime_type)
      ? { parentRef: ref, attachmentId: attachment_id }
      : null
  );
}

// The adapter is already bound to the verified account. It receives only the
// page cursor and limit. Search and message details do not call the adapter.
export async function openPrivateTimeline(
  { context, recordRecipient, keyPair, readPage, readMedia, accountWindow = false, now = unixSeconds },
) {
  const scope = timelineScope(context);
  const initialKeys = { publicKey: keyPair.publicKey, privateKey: keyPair.privateKey };
  const publicKey = await publicRecordKey(initialKeys.publicKey);
  if (publicKey !== recordRecipient || typeof readPage !== "function" || typeof now !== "function") {
    throw new Error("Cannot open private vault timeline");
  }
  const fingerprint = await publicKeyFingerprint(publicKey);
  let keys = initialKeys;
  let adapter = readPage, mediaAdapter = readMedia;
  let operation, cursor = null, complete = false, pages = 0, bytes = 0;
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
    pages = bytes = 0;
    seen = new Set([start]);
  }

  function interrupt() {
    const pending = operation;
    operation = undefined;
    pending?.abort();
  }

  function cancel() {
    interrupt();
    clearWindow();
  }

  function windowFull() {
    return pages >= (accountWindow ? accountPages : pairedPages) ||
      (accountWindow && bytes > accountWindowBytes - TIMELINE_CIPHERTEXT_BYTES);
  }

  function lock() {
    keys = adapter = mediaAdapter = undefined;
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
    if (windowFull()) return { status: "window_full" };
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
          const version = timelineVersion(row.ref, capture);
          if (version.view.historical_event) {
            version.mediaLinks = [];
            staged.push(version);
            continue;
          }
          version.mediaLinks = mediaAdapter ? ordinaryLinks(row.ref, capture.payload, mediaAdapter.accepts) : [];
          if (mediaAdapter?.account) {
            const saved = version.view.saved_attachments;
            const source = saved ?? capture.payload.media;
            if (saved?.length) version.view = viewWithMedia(version.view, saved);
            version.mediaLinks = source.map((item) => {
              const attachmentId = saved ? item.id : item.attachment_id;
              const { protected: protectedMedia, ephemeral } = saved ? item : capture.payload;
              if (!isOpaqueId(attachmentId) || !mediaAdapter.accepts(item.mime_type)) return null;
              return { parentRef: row.ref, attachmentId, disposition: { protected: protectedMedia, ephemeral } };
            });
          }
          staged.push(version);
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
      bytes += incoming.records.reduce((sum, row) => sum + row.ciphertext.length, 0);
      return { status: "loaded", opened, omitted, more: !complete, windowFull: windowFull() && !complete };
    } catch (error) {
      if (!current()) return { status: "cancelled" };
      if (error instanceof TimelineAccessLost) {
        lock();
        return { status: "locked" };
      }
      if (error instanceof TimelineRateLimited) return { status: "rate_limited" };
      if (error instanceof TimelineWindowExpired) {
        clearWindow();
        return { status: "reset" };
      }
      return { status: "unavailable" };
    } finally {
      if (current()) operation = undefined;
    }
  }

  function playable(id, index) {
    const version = versions.get(id);
    return keys && mediaAdapter && (version?.expires === null || version?.expires > now())
      ? version.mediaLinks[index] ?? null
      : null;
  }

  async function media(id, index, signal) {
    const link = playable(id, index);
    if (!link) return null;
    const blob = await mediaAdapter.open(link, signal);
    return !signal?.aborted && playable(id, index) === link ? blob : null;
  }

  return Object.freeze({
    next,
    cancel,
    interrupt,
    lock,
    media,
    canPlay: (id, index) => Boolean(playable(id, index)),
    expiresSoonest() {
      let earliest = Infinity;
      for (const { expires } of versions.values()) {
        if (expires !== null && expires > now()) earliest = Math.min(earliest, expires);
      }
      return earliest;
    },
    get canAdvanceWindow() {
      return Boolean(keys && !operation && !complete && windowFull());
    },
    nextWindow() {
      if (!keys || operation || complete || !windowFull()) return false;
      clearWindow(cursor);
      return true;
    },
    search(query = "") {
      return keys && typeof query === "string" ? searchTimeline(groups(), query) : [];
    },
    snapshot() {
      return keys ? groups() : [];
    },
    events() {
      return keys ? timelineEvents(groups()) : [];
    },
    details(id) {
      return keys ? groups().find((group) => group.id === id) ?? null : null;
    },
  });
}
