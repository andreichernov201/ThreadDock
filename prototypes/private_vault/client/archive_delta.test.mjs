import { test } from "node:test";
import assert from "node:assert/strict";
import { postVaultJSON, VaultHTTPError } from "./vault_http.mjs";
import { deltaHttp } from "./timeline_http.mjs";
import { readTimelinePage, TIMELINE_PAGE_FORMAT, TimelineWindowExpired, TimelineAccessLost } from "./timeline_page.mjs";
import { sameErasure, sameFreshness } from "./stats_cache.mjs";

const scope = { owner_id: 41, vault_id: "8f21c6ff32e447099cd605813a6852aa", key_epoch: 1 };
const parent = "00000000000040008000000000000001";
const child = "00000000000040008000000000000002";
const base = "a".repeat(64), target = "b".repeat(64), erasure = "c".repeat(64), fingerprint = "d".repeat(64);
const standard = { format: TIMELINE_PAGE_FORMAT, ...scope, cursor: "", next_cursor: null, records: [], available_attachments: [] };

test("delta verifies both revisions and normalizes only the first cursor", async () => {
  const previous = globalThis.fetch;
  try {
    let body;
    globalThis.fetch = async (path, request) => {
      assert.equal(path, "/api/private-vault/v2/timeline/delta");
      body = JSON.parse(request.body);
      return Response.json({ ...standard, base_revision: base, target_revision: target });
    };
    const page = deltaHttp({ context: scope, session: { init_data: "signed", token: "token", csrf: "csrf" } })(base, target);
    const result = await page({ cursor: null, limit: 192 });
    assert.equal(body.cursor, "");
    assert.equal(body.base_revision, base);
    assert.equal(body.target_revision, target);
    assert.equal(result.cursor, null);
    assert.deepEqual(readTimelinePage(result, scope, fingerprint, null, new Set([null]), 1, 192).available, new Set());
    globalThis.fetch = async () => Response.json({ ...standard, base_revision: base, target_revision: base });
    await assert.rejects(page({ cursor: null, limit: 192 }));
    globalThis.fetch = async () => new Response(null, { status: 409 });
    await assert.rejects(page({ cursor: null, limit: 192 }), TimelineWindowExpired);
    globalThis.fetch = async () => new Response(null, { status: 401 });
    await assert.rejects(page({ cursor: null, limit: 192 }), TimelineAccessLost);
  } finally { globalThis.fetch = previous; }
});

test("stored-file availability is parent-specific and refuses a witnessed tombstone conflict", () => {
  const page = { ...standard, cursor: null, available_attachments: [[parent, child]] };
  const verified = readTimelinePage(page, scope, fingerprint, null, new Set([null]), 1, 192);
  assert.ok(verified.available.has(parent + ":" + child));
  assert.ok(!verified.available.has(child + ":" + parent));
  assert.throws(() => readTimelinePage({ ...page, erased_attachments: [child] }, scope, fingerprint, null, new Set([null]), 1, 192));
  assert.throws(() => readTimelinePage({ ...page, available_attachments: [child] }, scope, fingerprint, null, new Set([null]), 1, 192));
});

test("only additive same-owner erasure and reading-mode state qualifies as a base", () => {
  const prior = { revision: base, erasure, until: Math.floor(Date.now() / 1000) + 60, ordinary: true };
  const current = { ...prior, revision: target };
  assert.ok(sameErasure(prior, current));
  assert.ok(!sameFreshness(prior, current));
  assert.ok(!sameErasure(prior, { ...current, ordinary: false }));
  assert.ok(!sameErasure(prior, { ...current, erasure: target }));
  assert.ok(!sameErasure({ ...prior, until: 1 }, current));
});


test("account activity preserves the server Retry-After without treating the request as authorized", async () => {
  const previous = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response(null, { status: 429, headers: { "Retry-After": "4" } });
    await assert.rejects(postVaultJSON("/api/private-vault/v2/activity", {
      session: { token: "token", csrf: "csrf" }, data: {},
    }), (error) => error instanceof VaultHTTPError && error.status === 429 && error.retryAfter === 4);
    assert.equal(new VaultHTTPError(429, "0").retryAfter, 1);
    assert.equal(new VaultHTTPError(429, "invalid").retryAfter, undefined);
  } finally { globalThis.fetch = previous; }
});
