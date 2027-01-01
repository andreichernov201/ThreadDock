import { reportingKey, sourceChat } from "../timeline_entry.mjs";

const categories = Object.freeze({
  edited: "edited",
  deleted: "deleted",
  unknown_deleted: "deleted",
  view_once: "view_once",
  disappearing: "view_once",
  reply_media: "view_once",
  protected_media: "view_once",
  profile: "profile",
});

export const archiveCategories = Object.freeze(["deleted", "edited", "view_once", "profile"]);

function currentCategory(version) {
  if (version.kind === "edit") return "edited";
  if (version.kind === "deleted") return "deleted";
  if (version.temporary_kind === "view_once") return "view_once";
  if (version.temporary_kind === "disappearing") return "disappearing";
  return version.protected ? "protected_media" : "new";
}

// Standalone 0.5.0 clients don't have the historical event projection yet.
// Keep their already admitted live records visible without inventing legacy events.
function liveEvents(groups) {
  return groups.flatMap(({ id, versions }) => versions.map((version) => ({
    id: version.id,
    group_id: id,
    kind: currentCategory(version),
    occurred_at: version.changed_at,
    title: version.title,
    version,
    chat_id: sourceChat(version),
    favorite: false,
  })));
}

export function archiveData(model) {
  const snapshot = model?.snapshot?.() ?? (model?.search() ?? []).map(({ id }) => model.details(id));
  const groups = new Map(snapshot.map((group) => [group.id, group]));
  const chats = new Map(), files = new Map();
  for (const [group, entry] of groups) {
    // Older versions remain playable from Details; the gallery contains one
    // entry for each known stored attachment, including different versions.
    const chat = sourceChat(entry.versions[0]);
    if (chat) chats.set(chat, entry.versions[0].title);
    for (const version of entry.versions) {
      for (let index = 0; index < version.media.length; index++) {
        const attachment = version.media[index];
        const available = model.canPlay(version.id, index);
        const saved = model.hasStored?.(version.id, index) ?? available;
        if (!available && !saved && version !== entry.versions[0]) continue;
        const id = attachment.id ?? attachment.attachment_id ?? version.id + ":" + index;
        const prior = files.get(id);
        if (!prior || !prior.saved && saved || !prior.available && available) {
          files.set(id, { group, version, attachment, index, available, saved });
        }
      }
    }
  }
  const keywords = [];
  const events = (model?.events?.() ?? liveEvents(
    Array.from(groups, ([id, group]) => ({ id, versions: group.versions })),
  )).flatMap((event) => {
    const group = groups.get(event.group_id);
    if (!group || !Number.isFinite(event.occurred_at)) return [];
    const chat = event.chat_id ?? sourceChat(event.version) ?? sourceChat(group.versions[0]);
    if (chat) chats.set(chat, event.title);
    const category = Object.hasOwn(categories, event.kind) ? categories[event.kind] : "new";
    // Keep originals searchable, including those from an imported archive.
    if (event.kind === "keyword") {
      keywords.push({ id: event.id, occurred_at: event.occurred_at, category: "keyword", chat });
      return [];
    }
    // Sort by the actual event, independently of the revision displayed.
    const order = reportingKey(event.version)?.order ?? 0;
    // A live deletion is a marker, not a blank revision. Only show its
    // preceding still-authorized version from this same message.
    if (event.kind === "deleted" && event.version?.kind === "deleted") {
      const index = group.versions.findIndex(v => v.id === event.version.id);
      const prior = index >= 0 && group.versions[index + 1];
      if (prior && prior.kind !== "deleted") return [{ ...event, version: prior, chat, category, order }];
    }
    return [{ ...event, chat, category, order }];
  }).sort((a, b) => b.occurred_at - a.occurred_at ||
    (b.source_event_id ?? 0) - (a.source_event_id ?? 0) ||
    b.order - a.order || a.id.localeCompare(b.id));
  const gallery = [...files.values()];
  gallery.sort((a, b) => b.version.changed_at - a.version.changed_at ||
    (reportingKey(b.version)?.order ?? 0) - (reportingKey(a.version)?.order ?? 0));
  return { groups, events, chats, gallery, keywords };
}

export function calendarKey(timestamp) {
  const stamp = new Date(timestamp * 1000);
  return [
    String(stamp.getFullYear()).padStart(4, "0"),
    String(stamp.getMonth() + 1).padStart(2, "0"),
    String(stamp.getDate()).padStart(2, "0"),
  ].join("-");
}

const contains = (parts, query) => parts.some((value) =>
  typeof value === "string" && value.normalize("NFC").toLowerCase().includes(query));

export function matchingEvents(events, { mode = "all", chat = "", query = "", from = "", to = "" } = {}) {
  const term = query.trim().slice(0, 200).normalize("NFC").toLowerCase();
  return events.filter((event) => {
    // Same event set as 0.4.5 FEED_CATEGORIES. A regular message is
    // context for edits and deletions, not another activity notification.
    if (event.category === "new" && !term && mode !== "favorites") return false;
    if (chat && String(event.chat) !== chat) return false;
    if (mode === "favorites" ? !event.favorite : mode !== "all" && event.category !== mode) return false;
    if (from || to) {
      const day = calendarKey(event.occurred_at);
      if ((from && day < from) || (to && day > to)) return false;
    }
    const version = event.version;
    return !term || contains([
      event.title, version?.body, event.before?.body,
      event.before?.title, event.before?.username, event.after?.title, event.after?.username,
      ...(version?.media ?? []).map((file) => file.filename),
    ], term);
  });
}
