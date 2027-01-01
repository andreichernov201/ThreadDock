import assert from "node:assert/strict";
import { test } from "node:test";
import { timelineGroups, timelineVersion } from "./timeline_entry.mjs";

const scope = {
  vault_id: "8f21c6ff32e447099cd605813a6852aa",
  expires_at: 300,
};
const original = {
  connection_id: "fixture connection",
  source_chat_id: 17,
  title: "Synthetic chat",
  telegram_id: 42,
  sent_at: 100,
  changed_at: 100,
  outgoing: false,
  edited_update: false,
  captured_from_reply: false,
  update_id: 1,
  payload: {
    body: "Synthetic original",
    media: [],
    protected: false,
    ephemeral: false,
    temporary_kind: null,
  },
};

function version(record_id, value = {}) {
  return timelineVersion({ ...scope, record_id }, { ...original, ...value });
}

test("deletion stays in the same history and sorts ahead of the live version", () => {
  const received = version("original");
  const edit = version("edited", {
    changed_at: 110,
    update_id: 2,
    edited_update: true,
  });
  const deleted = version("deleted", {
    changed_at: 110,
    update_id: 3,
    deleted_update: true,
    payload: { ...original.payload, body: "" },
  });
  const [history] = timelineGroups(
    [received, edit, deleted],
    new Map([[received.message, received.view.id]]),
  );
  assert.deepEqual(history.versions.map((row) => row.kind), [
    "deleted",
    "edit",
    "new",
  ]);
  assert.equal(history.versions[0].body, "");
  assert.equal(history.versions.at(-1).body, original.payload.body);
});

test("only an authenticated edit can mark an original as missing", () => {
  const row = version("edited", {
    changed_at: 110,
    edited_update: true,
    original_missing: true,
  });
  assert.equal(row.view.original_missing, true);
  assert.throws(() => version("new", { original_missing: true }));
  assert.throws(() =>
    version("edit", {
      edited_update: true,
      original_missing: true,
      update_id: null,
    })
  );
  assert.throws(() =>
    version("broken", { deleted_update: true, edited_update: true })
  );
});

test("equal-second live edits use update order, imports use their exact source position", () => {
  const oldest = version("z-oldest", {
    edited_update: true,
    changed_at: 110,
    update_id: 7,
  });
  const latest = version("a-latest", {
    edited_update: true,
    changed_at: 110,
    update_id: 8,
  });
  const source = (position, update_id, record_id, sequence = -1 - position) =>
    version(record_id, {
      edited_update: true,
      changed_at: 110,
      update_id,
      payload: {
        ...original.payload,
        legacy_import: {
          format: "threaddock.private-vault.legacy-metadata.v1",
          sequence,
          position_from_latest: position,
          ...(position === 0 && { media_metadata: [] }),
        },
      },
    });
  const importedOld = source(1, 99, "imported-old");
  const importedNew = source(0, 9, "imported-new");
  const [history] = timelineGroups(
    [oldest, importedOld, latest, importedNew],
    new Map([[oldest.message, oldest.view.id]]),
  );
  assert.deepEqual(history.versions.map((row) => row.id), [
    "a-latest",
    "z-oldest",
    "imported-new",
    "imported-old",
  ]);
  for (const invalid of [false, "1", 1.5, 2 ** 53, -(2 ** 53)]) {
    assert.throws(() => source(0, 10, "bad-sequence", invalid));
  }
  assert.throws(() => source(-1, 10, "bad-import"));
});

test("canonical imported event projection retains source chronology without guessing versions", async () => {
  const { timelineEvents } = await import("./timeline_entry.mjs");
  const metadata = (id, version, kind, occurred_at) => ({ id, version_id: version, kind, occurred_at, payload: {} });
  const first = metadata(11, 1, "new", 100), edit = metadata(12, 2, "edited", 105);
  const deletion = metadata(13, 2, "deleted", 105);
  const source = (position, version_id, events) => version("source-" + version_id, {
    update_id: null, changed_at: version_id === 2 ? 105 : 100, edited_update: version_id === 2,
    payload: {
      ...original.payload, body: version_id === 2 ? "After" : "Before",
      legacy_import: {
        format: "threaddock.private-vault.legacy-metadata.v1",
        sequence: version_id, position_from_latest: position, message: 7, chat: 2, version: version_id,
        favorite: true, version_events: events,
        ...(position === 0 && { events: [first, edit, deletion], media_metadata: [] }),
      },
    },
  });
  const old = source(1, 1, [first]), latest = source(0, 2, [edit, deletion]);
  const aliases = new Map([[old.message, old.view.id]]);
  let canonical = timelineEvents(timelineGroups([latest], aliases));
  assert.deepEqual(canonical.map((event) => [event.source_event_id, event.kind]), [[13,"deleted"],[12,"edited"],[11,"new"]]);
  assert.equal(canonical[1].before, null);
  assert.equal(canonical[2].version, null);
  assert.equal(canonical[2].version_missing, true);
  canonical = timelineEvents(timelineGroups([old, latest], aliases));
  assert.equal(canonical[1].before.body, "Before");
  assert.equal(canonical[1].after.body, "After");
  assert.equal(canonical[2].version.body, "Before");
  assert.ok(canonical.every((event) => event.favorite));
});

test("available and missing legacy attachments coexist without locators for missing files", () => {
  const savedId = "eddfd7f0e2e9415480d9a094fd02a371";
  const media = { kind: "document", filename: "available.txt", mime_type: "text/plain", size: 12,
    protected: false, ephemeral: false, copied_bytes: true, attachment_record_id: savedId };
  const unavailable = { ...media, filename: "missing.txt", copied_bytes: false };
  delete unavailable.attachment_record_id;
  unavailable.attachment_id = savedId;
  unavailable.file_id = "fixture-never-exposed";
  const imported = (attachments) => version("source-2", {
    update_id: null,
    payload: {
      ...original.payload,
      legacy_import: {
        format: "threaddock.private-vault.legacy-metadata.v1", sequence: 2, position_from_latest: 0,
        message: 7, chat: 2, version: 2, favorite: false, events: [], media_metadata: attachments,
      },
    },
  }).view;
  const mixed = imported([unavailable, media]);
  assert.deepEqual(mixed.media.map(item => [item.filename, item.attachment_id]), [
    ["missing.txt", undefined], ["available.txt", savedId],
  ]);
  assert.equal(Object.hasOwn(mixed.media[0], "file_id"), false);
  assert.deepEqual(mixed.saved_attachments.map(item => item.id), [savedId]);
  assert.throws(() => imported([{ ...unavailable, attachment_record_id: savedId }]));
});
