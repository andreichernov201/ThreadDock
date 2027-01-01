import { isOpaqueId } from "./vault_format.mjs";

const temporaryKinds = new Set([null, "view_once", "disappearing"]);

function boundedText(value, limit) {
  return typeof value === "string" && value.length <= limit;
}

function sourceTime(value) {
  return Number.isFinite(value) && value > 0 && value <= 253402300799;
}

function attachment(item, linked = true) {
  if (
    !item || !boundedText(item.kind, 32) || !boundedText(item.filename, 320) ||
    !boundedText(item.mime_type, 256) || !Number.isSafeInteger(item.size) || item.size < 0
  ) {
    throw new Error("Invalid private timeline attachment");
  }
  return Object.freeze({ kind: item.kind, filename: item.filename, mime_type: item.mime_type, size: item.size,
    ...(linked && isOpaqueId(item.attachment_id) && { attachment_id: item.attachment_id }),
    ...(linked && /^[0-9a-f]{64}$/.test(item.source_media_key ?? "") && { source_media_key: item.source_media_key }) });
}

const legacyFormat = "threaddock.private-vault.legacy-metadata.v1";

const linkedKinds = new Set(["new", "edited", "deleted", "keyword", "view_once", "reply_media", "protected_media"]);

function linkedEvents(items) {
  if (!Array.isArray(items) || items.length > 128) throw new Error("Invalid imported event index");
  const seen = new Set();
  return Object.freeze(items.map((event) => {
    if (!exactFields(event, ["id", "version_id", "kind", "occurred_at", "payload"]) || !positive(event.id) ||
        seen.has(event.id) || !linkedKinds.has(event.kind) ||
        !(event.version_id === null || positive(event.version_id)) || !sourceTime(event.occurred_at) ||
        !event.payload || typeof event.payload !== "object" || Array.isArray(event.payload)) {
      throw new Error("Invalid archived event");
    }
    seen.add(event.id);
    return Object.freeze({ ...event, payload: Object.freeze({ ...event.payload }) });
  }));
}

function linkedSource(item) {
  if (!Object.hasOwn(item, "message") && !Object.hasOwn(item, "version")) return null;
  if (!positive(item.message) || !positive(item.chat) || !positive(item.version) || typeof item.favorite !== "boolean")
    throw new Error("Invalid archived source relationship");
  const events = Object.hasOwn(item, "events") ? linkedEvents(item.events) : Object.freeze([]);
  const versionEvents = Object.hasOwn(item, "version_events") ? linkedEvents(item.version_events) : Object.freeze([]);
  if (item.position_from_latest !== 0 && events.length ||
      versionEvents.some((event) => event.version_id !== item.version)) throw new Error("Unexpected archived event linkage");
  const all = new Map(events.map((event) => [event.id, event]));
  for (const event of versionEvents) {
    if (all.has(event.id) && JSON.stringify(all.get(event.id)) !== JSON.stringify(event))
      throw new Error("Conflicting archived event");
    all.set(event.id, event);
  }
  return Object.freeze({ message: item.message, chat: item.chat, version: item.version,
    favorite: item.favorite, position: item.position_from_latest,
    events: Object.freeze(Array.from(all.values())) });
}

function importedHistory(payload) {
  if (!Object.hasOwn(payload, "legacy_import")) return null;
  const item = payload.legacy_import;
  if (
    !item || item.format !== legacyFormat || !Number.isSafeInteger(item.position_from_latest) ||
    item.position_from_latest < 0 ||
    !(item.sequence === null || Number.isSafeInteger(item.sequence))
  ) {
    throw new Error("Invalid imported private timeline position");
  }
  if (item.position_from_latest !== 0) {
    if (Object.hasOwn(item, "media_metadata")) throw new Error("Unexpected saved attachment index");
    return { position: item.position_from_latest, saved: [], source: linkedSource(item) };
  }
  if (!Array.isArray(item.media_metadata) || item.media_metadata.length > 128) {
    throw new Error("Invalid saved attachment index");
  }
  const seen = new Set();
  const saved = [];
  const attachments = item.media_metadata.map((media) => {
    if (!media || typeof media.copied_bytes !== "boolean" ||
        typeof media.protected !== "boolean" || typeof media.ephemeral !== "boolean") {
      throw new Error("Invalid saved attachment");
    }
    const descriptor = { ...attachment(media, false), protected: media.protected, ephemeral: media.ephemeral };
    if (!media.copied_bytes) {
      if (Object.hasOwn(media, "attachment_record_id")) throw new Error("Invalid unavailable attachment");
      return Object.freeze(descriptor);
    }
    const id = media.attachment_record_id;
    if (!isOpaqueId(id) || seen.has(id)) throw new Error("Invalid saved attachment");
    seen.add(id);
    const available = Object.freeze({ ...descriptor, id, attachment_id: id });
    saved.push(available);
    return available;
  });
  return { position: item.position_from_latest, saved, attachments, source: linkedSource(item) };
}

const historicalFormat = "threaddock.private-vault.historical-event.v1";
const positive = (id) => Number.isSafeInteger(id) && id > 0 && id < 2 ** 52;
const exactFields = (value, fields) =>
  value && typeof value === "object" && !Array.isArray(value) &&
  Object.keys(value).length === fields.length && fields.every((name) => Object.hasOwn(value, name));
const aliasList = (values) => Array.isArray(values) && values.length <= 128 &&
  values.every((id, i) => positive(id) && (i === 0 || values[i - 1] < id));
const profilePart = (value) => exactFields(value, ["title", "username"]) &&
  boundedText(value.title, 500) && boundedText(value.username, 500);

function historicalVersion(ref, capture) {
  const { owner_id, connection_id, source_chat_id, title, username, historical_event: event } = capture;
  if (
    !exactFields(capture, ["owner_id", "connection_id", "source_chat_id", "title", "username", "historical_event"]) ||
    !positive(owner_id) || !positive(source_chat_id) || owner_id === source_chat_id ||
    !boundedText(connection_id, 512) || !connection_id ||
    !boundedText(title, 500) || !boundedText(username, 500) ||
    !exactFields(event, ["format", "kind", "source_event_id", "source_chat_row_id", "occurred_at", "telegram_id",
      "source_message_id", "favorite", "profile", "chat_aliases", "message_aliases"]) ||
    event.format !== historicalFormat || !positive(event.source_event_id) || !positive(event.source_chat_row_id) ||
    !sourceTime(event.occurred_at) || typeof event.favorite !== "boolean" ||
    !aliasList(event.chat_aliases) || !aliasList(event.message_aliases)
  ) {
    throw new Error("Invalid historical event");
  }
  let profile = null;
  switch (event.kind) {
    case "unknown_deleted":
      if (!positive(event.telegram_id) || !positive(event.source_message_id) || event.profile !== null)
        throw new Error("Invalid historical deletion");
      break;
    case "profile":
      if (event.telegram_id !== null || event.source_message_id !== null || event.favorite || event.message_aliases.length ||
          !exactFields(event.profile, ["before", "after"]) || !profilePart(event.profile.before) ||
          !profilePart(event.profile.after) ||
          (event.profile.before.title === event.profile.after.title && event.profile.before.username === event.profile.after.username))
        throw new Error("Invalid historical profile change");
      profile = Object.freeze({ before: Object.freeze({ ...event.profile.before }), after: Object.freeze({ ...event.profile.after }) });
      break;
    default:
      throw new Error("Unknown historical event type");
  }
  const view = Object.freeze({
    id: ref.record_id,
    kind: event.kind,
    sent_at: null,
    changed_at: event.occurred_at,
    occurred_at: event.occurred_at,
    source_event_id: event.source_event_id,
    source_message_id: event.source_message_id,
    source_chat_row_id: event.source_chat_row_id,
    telegram_id: event.telegram_id,
    title,
    username,
    favorite: event.favorite,
    chat_aliases: Object.freeze(event.chat_aliases.slice()),
    message_aliases: Object.freeze(event.message_aliases.slice()),
    body: "",
    outgoing: null,
    sender_id: null,
    media: Object.freeze([]),
    historical_event: true,
    ...(profile && { profile }),
  });
  sourceChats.set(view, source_chat_id);
  return {
    message: JSON.stringify(["historical-event", ref.vault_id, event.source_event_id]),
    expires: ref.expires_at,
    order: 0,
    importedPosition: null,
    reply: false,
    view,
  };
}

export function timelineVersion(ref, capture) {
  if (Object.hasOwn(capture, "historical_event")) return historicalVersion(ref, capture);
  const {
    connection_id,
    source_chat_id,
    telegram_id,
    sent_at,
    changed_at,
    title,
    outgoing,
    edited_update,
    deleted_update = false,
    original_missing = false,
    captured_from_reply,
    update_id,
    payload,
  } = capture;
  if (
    !boundedText(connection_id, 512) || !connection_id ||
    !Number.isSafeInteger(source_chat_id) || source_chat_id === 0 ||
    !Number.isSafeInteger(telegram_id) || telegram_id < 1 ||
    !sourceTime(sent_at) || !sourceTime(changed_at) || changed_at < sent_at ||
    !boundedText(title, 500) || typeof outgoing !== "boolean" ||
    typeof edited_update !== "boolean" || typeof captured_from_reply !== "boolean" ||
    !(update_id === null || Number.isSafeInteger(update_id) && update_id > 0) ||
    typeof deleted_update !== "boolean" || typeof original_missing !== "boolean" ||
    (deleted_update && (edited_update || original_missing)) || (original_missing && !edited_update) ||
    !payload || typeof payload.body !== "string" || typeof payload.protected !== "boolean" ||
    typeof payload.ephemeral !== "boolean" || !temporaryKinds.has(payload.temporary_kind) ||
    payload.ephemeral !== (payload.temporary_kind !== null) ||
    !Array.isArray(payload.media) || payload.media.length > 16
  ) {
    throw new Error("Invalid private timeline entry");
  }
  const history = importedHistory(payload);
  if ((deleted_update || original_missing) && (history || update_id === null)) {
    throw new Error("Invalid live private timeline event");
  }
  const view = Object.freeze({
    id: ref.record_id,
    kind: deleted_update ? "deleted" : edited_update ? "edit" : "new",
    sent_at,
    changed_at,
    title,
    ...(boundedText(capture.username, 500) && capture.username && { username: capture.username }),
    outgoing,
    body: payload.body,
    protected: payload.protected,
    ephemeral: payload.ephemeral,
    temporary_kind: payload.temporary_kind,
    media: Object.freeze(history?.attachments?.length
      ? history.attachments : payload.media.map(item => attachment(item, !history))),
    ...(history && { saved_attachments: Object.freeze(history.saved) }),
    ...(history?.source && { legacy_source: history.source }),
    ...(original_missing ? { original_missing: true } : {}),
  });
  sourceChats.set(view, source_chat_id);
  const message = JSON.stringify([ref.vault_id, connection_id, source_chat_id, telegram_id, sent_at]);
  reporting.set(view, { message, reply: positive(payload.reply_to), order: update_id ?? 0,
    position: history?.position ?? null, fromReply: captured_from_reply });
  return {
    message,
    expires: ref.expires_at,
    order: update_id ?? 0,
    importedPosition: history?.position ?? null,
    reply: captured_from_reply,
    view,
  };
}

const sourceChats = new WeakMap();
const reporting = new WeakMap();
export function reportingKey(version) { return reporting.get(version); }
export function sourceChat(version) { return sourceChats.get(version); }
export function viewWithMedia(view, media) {
  const result = Object.freeze({ ...view, media });
  sourceChats.set(result, sourceChat(view));
  reporting.set(result, reporting.get(view));
  return result;
}

function compareId(a, b) {
  return a === b ? 0 : a < b ? -1 : 1;
}

function compareVersion(a, b) {
  const time = b.view.changed_at - a.view.changed_at;
  if (time) return time;
  // Imported equal-second edits retain the source SQL order. Keep the
  // live-update tiebreaker unchanged and deterministic in mixed windows.
  const source = Number(a.importedPosition !== null) - Number(b.importedPosition !== null);
  if (source) return source;
  const position = (a.importedPosition ?? 0) - (b.importedPosition ?? 0);
  return position || Number(b.view.kind === "deleted") - Number(a.view.kind === "deleted") ||
    Number(a.reply) - Number(b.reply) || b.order - a.order ||
    Number(b.view.kind === "edit") - Number(a.view.kind === "edit") || compareId(a.view.id, b.view.id);
}

export function timelineGroups(versions, aliases) {
  const grouped = new Map();
  for (const version of versions) {
    const id = aliases.get(version.message);
    const group = grouped.get(id);
    if (group) group.push(version);
    else grouped.set(id, [version]);
  }
  return Array.from(grouped, ([id, group]) => ({
    id,
    versions: group.sort(compareVersion).map((entry) => entry.view),
  })).sort((a, b) =>
    (b.versions[0].sent_at ?? b.versions[0].changed_at) - (a.versions[0].sent_at ?? a.versions[0].changed_at) ||
    (b.versions[0].source_event_id ?? 0) - (a.versions[0].source_event_id ?? 0) || compareId(a.id, b.id));
}

// Only decrypted source events in the currently loaded window are projected.
// Missing versions and unknown authors remain explicit; never substitute the
// latest body for a different version or manufacture a new historical event.
export function timelineEvents(groups) {
  const events = new Map();
  const add = (key, event, context) => {
    const category = { unknown_deleted: "deleted", reply_media: "disappearing", protected_media: "attachment" };
    events.set(key, Object.freeze({ ...event,
      message_id: event.group_id,
      chat_id: sourceChat(context),
      category: category[event.kind] ?? event.kind,
      view: event.version,
    }));
  };
  for (const { id: group_id, versions } of groups) {
    const linked = versions.filter((item) => item.legacy_source);
    const byVersion = new Map(linked.map((item) => [item.legacy_source.version, item]));
    const groupFavorite = linked.find((item) => item.legacy_source.position === 0)?.legacy_source.favorite ??
      linked[0]?.legacy_source.favorite ?? false;
    for (const view of versions) {
      if (view.historical_event) {
        add("legacy:" + view.source_event_id, {
          id: "legacy:" + view.source_event_id, group_id, source_event_id: view.source_event_id,
          kind: view.kind, occurred_at: view.occurred_at, title: view.title, favorite: view.favorite,
          version: view, before: view.profile?.before ?? null, after: view.profile?.after ?? null,
          version_missing: false,
        }, view);
        continue;
      }
      if (!view.legacy_source) {
        if (view.saved_attachments) continue;  // A legacy record without source IDs is not a canonical event.
        const kind = view.kind === "edit" ? "edited" :
          view.kind === "deleted" ? "deleted" :
          view.ephemeral ? (view.temporary_kind === "view_once" ? "view_once" : "reply_media") :
          view.protected && view.media.length ? "protected_media" : "new";
        add("record:" + view.id, {
          id: "record:" + view.id, group_id, source_event_id: null, kind, occurred_at: view.changed_at,
          title: view.title, favorite: false, version: view, before: null, after: null, version_missing: false,
        }, view);
        continue;
      }
      for (const event of view.legacy_source.events) {
        const version = byVersion.get(event.version_id) ?? null;
        const before = event.kind === "edited" && version
          ? linked.find((candidate) => candidate.legacy_source.position === version.legacy_source.position + 1) ?? null
          : null;
        const key = "legacy:" + event.id;
        add(key, {
          id: key, group_id, source_event_id: event.id, kind: event.kind, occurred_at: event.occurred_at,
          source_version_id: event.version_id, title: version?.title ?? view.title, favorite: groupFavorite,
          version, before, after: version, version_missing: !version, payload: event.payload,
        }, view);
      }
    }
  }
  return Array.from(events.values()).sort((a, b) => b.occurred_at - a.occurred_at ||
    (b.source_event_id ?? 0) - (a.source_event_id ?? 0) || compareId(a.id, b.id));
}

function normalized(text) {
  return text.normalize("NFC").toLowerCase();
}

export function searchTimeline(groups, query) {
  const term = normalized(query.slice(0, 200).trim());
  return groups.flatMap(({ id, versions }) => {
    const matched = term
      ? versions.find((item) =>
        [item.body, item.title, ...(item.profile ? [
          item.profile.before.title, item.profile.before.username, item.profile.after.title, item.profile.after.username,
        ] : []), ...item.media.map((file) => file.filename)].some((text) =>
          normalized(text).includes(term)
        )
      )
      : versions[0];
    return matched ? [{ id, latest: versions[0], matches: matched.id, version_count: versions.length }] : [];
  });
}
