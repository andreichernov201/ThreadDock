import { historyPage } from "./ordinary_history.mjs";
import { publicRecordKey, readHpkeMessage } from "./hpke_vault.mjs";
import { searchTimeline, timelineEvents, timelineGroups, timelineVersion, viewWithMedia } from "./timeline_entry.mjs";
import {
  ACCOUNT_PAGE_SIZE,
  readTimelinePage,
  TIMELINE_PAGE_SIZE,
  TIMELINE_CIPHERTEXT_BYTES,
  TimelineAccessLost,
  TimelineRateLimited,
  timelineScope,
  timelineWindowFull,
  TimelineWindowExpired,
} from "./timeline_page.mjs";
import { isOpaqueId } from "./vault_format.mjs";
import { ciphertextBytes, publicKeyFingerprint } from "./vault_wire.mjs";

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
  { context, recordRecipient, keyPair, readPage, readDelta, readMedia, accountWindow = false, history, now = unixSeconds },
  seed,
) {
  const scope = timelineScope(context);
  const initialKeys = { publicKey: keyPair.publicKey, privateKey: keyPair.privateKey };
  const publicKey = await publicRecordKey(initialKeys.publicKey);
  if (publicKey !== recordRecipient || typeof readPage !== "function" || typeof now !== "function") {
    throw new Error("Cannot open private vault timeline");
  }
  const fingerprint = await publicKeyFingerprint(publicKey);
  let keys = initialKeys;
  let adapter = readPage, deltaAdapter = readDelta, mediaAdapter = readMedia;
  let operation, cursor = seed?.cursor ?? null, complete = seed?.complete ?? false,
    pages = seed?.pages ?? 0, bytes = seed?.bytes ?? 0;
  let seen = new Set(seed?.seen ?? [null]);
  let ordinaryMode = seed?.ordinaryMode ?? false;
  const versions = new Map(seed?.versions);
  const aliases = new Map(seed?.aliases);
  const seenRecords = new Set(seed?.seenRecords);
  const forks = new Set();

  function clearWindow(start = null) {
    ordinaryMode = false;
    versions.clear();
    aliases.clear();
    seenRecords.clear();
    cursor = start;
    complete = false;
    pages = bytes = 0;
    seen = new Set([start]);
  }

  let cacheRequests = new AbortController();
  function interrupt() {
    cacheRequests.abort();
    cacheRequests = new AbortController();
    const pending = operation;
    operation = undefined;
    pending?.abort();
  }

  function cancel() {
    interrupt();
    clearWindow();
  }

  function windowFull() {
    return timelineWindowFull(pages, bytes, accountWindow);
  }

  function lock() {
    keys = adapter = deltaAdapter = mediaAdapter = history = undefined;
    for (const child of forks) child.lock();
    forks.clear();
    cancel();
  }

  // Statistics can consume another bounded window without replacing the
  // live feed or fetching its already-opened first page again.
  async function fork(fromStart = false, revisions) {
    if (!keys || operation || revisions && !deltaAdapter) return null;
    const activeKeys = keys;
    const seed = fromStart || revisions ? undefined : { cursor, complete, pages, bytes, seen: new Set(seen), ordinaryMode,
      versions: new Map(versions), aliases: new Map(aliases), seenRecords: new Set(seenRecords) };
    const child = await openPrivateTimeline({ context: scope, recordRecipient, keyPair: keys,
      readPage: revisions ? deltaAdapter(revisions.base, revisions.target) : adapter,
      readMedia: mediaAdapter && { ...mediaAdapter, open: async () => null, thumbnail: undefined, prepare: undefined },
      accountWindow, history: revisions ? undefined : history, now }, seed);
    if (keys !== activeKeys) { child.lock(); return null; }
    forks.add(child);
    // The projected attachment links are required for counting available
    // files, not for opening them in this independent scan.
    return { view: child, release() { child.lock(); forks.delete(child); } };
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
      const limit = accountWindow ? ACCOUNT_PAGE_SIZE : TIMELINE_PAGE_SIZE;
      const options = { cursor: activeCursor, limit };
      const page = await adapter(history ? { ...options, historyCache: true } : options, pending.signal);
      if (!current()) return { status: "cancelled" };
      const option = page.ordinary;
      if (history) delete page.ordinary;
      let incoming = readTimelinePage(page, scope, fingerprint, activeCursor, seen, now(), limit);
      let cache = history && option
        ? await historyPage(option, history.sign, history.session, cacheRequests.signal).catch(() => undefined)
        : undefined;
      const restored = new Map();
      const charge = row => row.ciphertext.startsWith("cached:") ? Number(row.ciphertext.split(":")[1]) : row.ciphertext.length;
      const chargePage = () => incoming.records.reduce((sum, row) => sum + charge(row), 0);
      if (history && incoming.records.some(row => row.ciphertext.startsWith("cached:"))) {
        try {
          if (!cache || !(chargePage() <= TIMELINE_CIPHERTEXT_BYTES)) throw new Error();
          const hits = incoming.records.filter(row => row.ciphertext.startsWith("cached:"));
          for (let i = 0; i < hits.length; i += 6) {
            await Promise.all(hits.slice(i, i + 6).map(async row => {
              if (!/^cached:[1-9][0-9]{0,5}:[a-f0-9]{64}$/.test(row.ciphertext)) throw new Error();
              const capture = await cache.read(row);
              if (!capture) throw new Error();
              restored.set(row, capture);
            }));
            if (!current()) return { status: "cancelled" };
          }
        } catch {
          // Retry this cursor exactly once under the original Vault contract.
          if (!current()) return { status: "cancelled" };
          cache = undefined;
          const original = await adapter(options, pending.signal);
          if (!current()) return { status: "cancelled" };
          incoming = readTimelinePage(original, scope, fingerprint, activeCursor, seen, now(), limit);
          if (incoming.records.some(row => row.ciphertext.startsWith("cached:"))) throw new Error();
        }
      }
      const staged = [];
      let omitted = incoming.omitted;
      async function openRow(row) {
        try {
          const cached = restored.get(row);
          const capture = cached ?? await readHpkeMessage({
            keyPair: activeKeys,
            ciphertext: ciphertextBytes(row),
            expected: row.ref,
            ownerId: scope.owner_id,
          });
          if (!current()) return;
          const version = timelineVersion(row.ref, capture);
          if (!cached && cache) await cache.add(row, capture).catch(() => {});
          if (version.view.historical_event) {
            version.mediaLinks = [];
            version.stored = [];
            return version;
          }
          version.mediaLinks = mediaAdapter ? ordinaryLinks(row.ref, capture.payload, mediaAdapter.accepts) : [];
          if (mediaAdapter?.account) {
            const saved = version.view.saved_attachments;
            const source = saved ?? capture.payload.media;
            if (saved?.length) version.view = viewWithMedia(version.view, saved);
            version.stored = source.map(item => {
              const id = saved ? item.id : item.attachment_id;
              return isOpaqueId(id) && (incoming.available ? incoming.available.has(row.ref.record_id + ":" + id) : mediaAdapter.accepts(item.mime_type));
            });
            version.mediaLinks = source.map((item, index) => {
              const attachmentId = saved ? item.id : item.attachment_id;
              const { protected: protectedMedia, ephemeral } = saved ? item : capture.payload;
              if (!version.stored[index] || !mediaAdapter.accepts(item.mime_type)) return null;
              return { parentRef: row.ref, attachmentId, disposition: { protected: protectedMedia, ephemeral } };
            });
            // Witnessed attachment deletion masks the immutable original
            // metadata without changing its authenticated ciphertext.
            if (incoming.erased?.size) {
              const indexes = version.view.media.map((_, i) => i).filter(i => {
                const file = version.view.media[i];
                return !incoming.erased.has(file.attachment_id ?? file.id);
              });
              version.view = viewWithMedia(version.view, Object.freeze(indexes.map(i => version.view.media[i])));
              version.mediaLinks = indexes.map(i => version.mediaLinks[i]);
              version.stored = indexes.map(i => version.stored[i]);
            }
          } else version.stored = version.mediaLinks.map(Boolean);
          return version;
        } catch {
          omitted++;
        }
      }
      // Keep input order and make cancellation effective between small batches.
      for (let i = 0; i < incoming.records.length; i += 6) {
        const batch = await Promise.all(incoming.records.slice(i, i + 6).map(openRow));
        if (!current()) return { status: "cancelled" };
        staged.push(...batch.filter(Boolean));
      }
      ordinaryMode = Boolean(cache);
      cache?.send();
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
      bytes += chargePage();
      return { status: "loaded", opened, omitted, more: !complete, windowFull: windowFull() && !complete };
    } catch (error) {
      if (!current()) return { status: "cancelled" };
      if (error instanceof TimelineAccessLost) {
        lock();
        return { status: "locked" };
      }
      if (accountWindow && error instanceof TimelineRateLimited) return { status: "rate_limited", retryAfter: error.retryAfter };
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

  async function thumbnail(id, index, signal) {
    const link = playable(id, index);
    if (!link || !mediaAdapter?.thumbnail) return null;
    const blob = await mediaAdapter.thumbnail(link, signal);
    return !signal?.aborted && playable(id, index) === link ? blob : null;
  }

  async function prepareThumbnail(id, index, file, signal) {
    const link = playable(id, index);
    if (!link || link.disposition?.protected !== false || link.disposition?.ephemeral !== false || !mediaAdapter?.prepare) return false;
    const prepared = await mediaAdapter.prepare(link, file, signal);
    return Boolean(prepared && !signal?.aborted && playable(id, index) === link);
  }

  return Object.freeze({
    next,
    cancel,
    interrupt,
    lock,
    fork,
    media,
    thumbnail,
    prepareThumbnail,
    get ordinaryMode() { return ordinaryMode; },
    canPlay: (id, index) => Boolean(playable(id, index)),
    hasStored(id, index) {
      const version = versions.get(id);
      return Boolean(keys && version && (version.expires === null || version.expires > now()) && version.stored?.[index]);
    },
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
