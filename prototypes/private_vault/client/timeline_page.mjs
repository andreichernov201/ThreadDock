import { isOpaqueId, validRecordRef } from "./vault_format.mjs";
import { hasFields } from "./vault_wire.mjs";

export const TIMELINE_PAGE_FORMAT = "threaddock.private-vault.timeline-page.v1";
export const TIMELINE_PAGE_SIZE = 32;
export const ACCOUNT_PAGE_SIZE = 192;
const pageFields = ["format", "owner_id", "vault_id", "key_epoch", "cursor", "next_cursor", "records"];
export const TIMELINE_CIPHERTEXT_BYTES = 512 * 1024;
export const ACCOUNT_TIMELINE_WINDOW_PAGES = 32;
const accountWindowBytes = 6 * 1024 * 1024;

export function timelineWindowFull(pages, bytes, accountWindow) {
  return pages >= (accountWindow ? ACCOUNT_TIMELINE_WINDOW_PAGES : 8) ||
    (accountWindow && bytes > accountWindowBytes - TIMELINE_CIPHERTEXT_BYTES);
}
export class TimelineRateLimited extends Error {
  constructor(retryAfter) {
    super("Archive requests are temporarily limited");
    this.retryAfter = retryAfter;
  }
}
export class TimelineAccessLost extends Error {}
export class TimelineWindowExpired extends Error {}

export function timelineScope(value) {
  const { owner_id, vault_id, key_epoch } = value;
  if (
    !Number.isSafeInteger(owner_id) || owner_id < 1 || !isOpaqueId(vault_id) ||
    !Number.isSafeInteger(key_epoch) || key_epoch < 1
  ) throw new Error("Invalid private timeline scope");
  return { owner_id, vault_id, key_epoch };
}

function validCursor(value) {
  return value === null ||
    (typeof value === "string" && value.length <= 256 && /^[A-Za-z0-9_-]+$/.test(value));
}

export function readTimelinePage(page, scope, fingerprint, cursor, seen, now, limit = TIMELINE_PAGE_SIZE) {
  const extended = Object.hasOwn(page ?? {}, "erased_attachments");
  const availability = Object.hasOwn(page ?? {}, "available_attachments");
  const fields = [...pageFields, ...(extended ? ["erased_attachments"] : []), ...(availability ? ["available_attachments"] : [])];
  if (
    !hasFields(page, fields) || page.format !== TIMELINE_PAGE_FORMAT ||
    page.owner_id !== scope.owner_id || page.vault_id !== scope.vault_id || page.key_epoch !== scope.key_epoch ||
    page.cursor !== cursor || !validCursor(page.next_cursor) ||
    (page.next_cursor !== null && seen.has(page.next_cursor)) ||
    !Array.isArray(page.records) || page.records.length > limit ||
    (extended && (!Array.isArray(page.erased_attachments) || page.erased_attachments.length > limit * 128 ||
      !page.erased_attachments.every(isOpaqueId))) ||
    (availability && (!Array.isArray(page.available_attachments) || page.available_attachments.length > limit * 128 ||
      !page.available_attachments.every(pair => Array.isArray(pair) && pair.length === 2 && pair.every(isOpaqueId))))
  ) {
    throw new Error("Invalid private timeline page");
  }
  let bytes = 0;
  const records = [];
  for (const row of page.records) {
    if (typeof row?.ciphertext === "string") {
      bytes += row.ciphertext.length;
      if (bytes > TIMELINE_CIPHERTEXT_BYTES) throw new Error("Private timeline page is too large");
    }
    if (!hasFields(row, ["ref", "ciphertext"]) || typeof row.ciphertext !== "string" || !validRecordRef(row.ref)) {
      continue;
    }
    const ref = { ...row.ref };
    if (
      ref.vault_id === scope.vault_id && ref.key_epoch === scope.key_epoch &&
      ref.recipient_fingerprint === fingerprint && (ref.expires_at === null || ref.expires_at > now)
    ) {
      records.push({ ref, ciphertext: row.ciphertext });
    }
  }
  const erased = extended ? new Set(page.erased_attachments) : undefined;
  const available = availability ? new Set(page.available_attachments.map(pair => pair.join(":"))) : undefined;
  if (availability && page.available_attachments.some(pair => erased?.has(pair[1]))) throw new Error("Conflicting attachment state");
  return { records, next: page.next_cursor, omitted: page.records.length - records.length,
    ...(extended && { erased }), ...(availability && { available }) };
}
