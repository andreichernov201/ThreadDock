import { isOpaqueId } from "./vault_format.mjs";

const temporaryKinds = new Set([null, "view_once", "disappearing"]);

function boundedText(value, limit) {
  return typeof value === "string" && value.length <= limit;
}

function sourceTime(value) {
  return Number.isFinite(value) && value > 0 && value <= 253402300799;
}

function attachment(item) {
  if (
    !item || !boundedText(item.kind, 32) || !boundedText(item.filename, 320) ||
    !boundedText(item.mime_type, 256) || !Number.isSafeInteger(item.size) || item.size < 0
  ) {
    throw new Error("Invalid private timeline attachment");
  }
  return Object.freeze({ kind: item.kind, filename: item.filename, mime_type: item.mime_type, size: item.size });
}

const legacyFormat = "threaddock.private-vault.legacy-metadata.v1";

function importedHistory(payload) {
  if (!Object.hasOwn(payload, "legacy_import")) return null;
  const item = payload.legacy_import;
  if (
    !item || item.format !== legacyFormat || !Number.isSafeInteger(item.position_from_latest) ||
    item.position_from_latest < 0 ||
    !(item.sequence === null || Number.isSafeInteger(item.sequence) && item.sequence >= 0)
  ) {
    throw new Error("Invalid imported private timeline position");
  }
  if (item.position_from_latest !== 0) {
    if (Object.hasOwn(item, "media_metadata")) throw new Error("Unexpected saved attachment index");
    return { position: item.position_from_latest, saved: [] };
  }
  if (!Array.isArray(item.media_metadata) || item.media_metadata.length > 128) {
    throw new Error("Invalid saved attachment index");
  }
  const seen = new Set();
  const saved = [];
  for (const media of item.media_metadata) {
    if (!media || typeof media.copied_bytes !== "boolean") throw new Error("Invalid saved attachment");
    if (!media.copied_bytes) continue;
    const id = media.attachment_record_id;
    if (!isOpaqueId(id) || seen.has(id) || typeof media.protected !== "boolean" || typeof media.ephemeral !== "boolean") {
      throw new Error("Invalid saved attachment");
    }
    seen.add(id);
    saved.push(Object.freeze({ id, ...attachment(media), protected: media.protected, ephemeral: media.ephemeral }));
  }
  return { position: item.position_from_latest, saved };
}

export function timelineVersion(ref, capture) {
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
    outgoing,
    body: payload.body,
    protected: payload.protected,
    ephemeral: payload.ephemeral,
    temporary_kind: payload.temporary_kind,
    media: Object.freeze(payload.media.map(attachment)),
    ...(history && { saved_attachments: Object.freeze(history.saved) }),
    ...(original_missing ? { original_missing: true } : {}),
  });
  sourceChats.set(view, source_chat_id);
  return {
    message: JSON.stringify([ref.vault_id, connection_id, source_chat_id, telegram_id, sent_at]),
    expires: ref.expires_at,
    order: update_id ?? 0,
    importedPosition: history?.position ?? null,
    reply: captured_from_reply,
    view,
  };
}

const sourceChats = new WeakMap();
export function sourceChat(version) { return sourceChats.get(version); }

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
  })).sort((a, b) => b.versions[0].sent_at - a.versions[0].sent_at || compareId(a.id, b.id));
}

function normalized(text) {
  return text.normalize("NFC").toLowerCase();
}

export function searchTimeline(groups, query) {
  const term = normalized(query.slice(0, 200).trim());
  return groups.flatMap(({ id, versions }) => {
    const matched = term
      ? versions.find((item) =>
        [item.body, item.title, ...item.media.map((file) => file.filename)].some((text) =>
          normalized(text).includes(term)
        )
      )
      : versions[0];
    return matched ? [{ id, latest: versions[0], matches: matched.id, version_count: versions.length }] : [];
  });
}
