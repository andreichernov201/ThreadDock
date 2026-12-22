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
    !payload || typeof payload.body !== "string" || typeof payload.protected !== "boolean" ||
    typeof payload.ephemeral !== "boolean" || !temporaryKinds.has(payload.temporary_kind) ||
    payload.ephemeral !== (payload.temporary_kind !== null) ||
    !Array.isArray(payload.media) || payload.media.length > 16
  ) {
    throw new Error("Invalid private timeline entry");
  }
  const view = Object.freeze({
    id: ref.record_id,
    kind: edited_update ? "edit" : "new",
    sent_at,
    changed_at,
    title,
    outgoing,
    body: payload.body,
    protected: payload.protected,
    ephemeral: payload.ephemeral,
    temporary_kind: payload.temporary_kind,
    media: Object.freeze(payload.media.map(attachment)),
  });
  return {
    message: JSON.stringify([ref.vault_id, connection_id, source_chat_id, telegram_id, sent_at]),
    expires: ref.expires_at,
    order: update_id ?? 0,
    reply: captured_from_reply,
    view,
  };
}

function compareId(a, b) {
  return a === b ? 0 : a < b ? -1 : 1;
}

function compareVersion(a, b) {
  return b.view.changed_at - a.view.changed_at || Number(a.reply) - Number(b.reply) ||
    b.order - a.order || Number(b.view.kind === "edit") - Number(a.view.kind === "edit") ||
    compareId(a.view.id, b.view.id);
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
