import { test } from "node:test";
import assert from "node:assert/strict";
import { postVaultJSON, postVaultJSONAfterAdmission, VaultHTTPError } from "./vault_http.mjs";
import { deltaHttp, timelineHttp } from "./timeline_http.mjs";
import { readTimelinePage, TIMELINE_PAGE_FORMAT, TimelineWindowExpired, TimelineAccessLost, TimelineRateLimited } from "./timeline_page.mjs";
import { sameErasure, sameFreshness } from "./stats_cache.mjs";
import { archiveLogin } from "./browser/candidate_launch.mjs";
import { pairedHttp, PAIRED_PROTOCOL } from "./paired_http.mjs";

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

const actionOptions = (signal) => ({
  session: { token: "token", csrf: "csrf" }, signal,
  data: { protocol: "threaddock.account.actions.v1", init_data: "signed", section: "history-mode", values: { mode: "vault", confirmation: null } },
});
const actionPath = "/api/private-vault/v2/actions";
const denied = (seconds) => new Response(null, { status: 429, headers: { "Retry-After": String(seconds) } });

test("account mode action retries only explicit admission denial with the same body", async () => {
  const previous = globalThis.fetch;
  const bodies = [];
  try {
    globalThis.fetch = async (path, request) => {
      assert.equal(path, actionPath);
      bodies.push(request.body);
      return bodies.length === 1 ? denied(1) : Response.json({ ordinary: false });
    };
    assert.deepEqual(await postVaultJSONAfterAdmission(actionPath, actionOptions(new AbortController().signal)), { ordinary: false });
    assert.equal(bodies.length, 2);
    assert.equal(bodies[0], bodies[1]);
  } finally { globalThis.fetch = previous; }
});

test("account mode admission retry is abortable and refuses unknown or excessive delays", async () => {
  const previous = globalThis.fetch;
  const controller = new AbortController();
  let calls = 0;
  try {
    globalThis.fetch = async () => {
      calls++;
      setTimeout(() => controller.abort(), 20);
      return denied(5);
    };
    await assert.rejects(postVaultJSONAfterAdmission(actionPath, actionOptions(controller.signal)), { name: "AbortError" });
    assert.equal(calls, 1);
    for (const response of [denied(16), new Response(null, { status: 429 }), new Response(null, { status: 503 })]) {
      globalThis.fetch = async () => { calls++; return response; };
      await assert.rejects(postVaultJSONAfterAdmission(actionPath, actionOptions(new AbortController().signal)), VaultHTTPError);
    }
    assert.equal(calls, 4);
    globalThis.fetch = async () => { calls++; throw new TypeError("Network failed"); };
    await assert.rejects(postVaultJSONAfterAdmission(actionPath, actionOptions(new AbortController().signal)), TypeError);
    assert.equal(calls, 5);
  } finally { globalThis.fetch = previous; }
});


test("cold login and paired status retry only explicitly denied admission", async () => {
  const previous = globalThis.fetch;
  const signal = new AbortController().signal;
  const requests = [];
  try {
    globalThis.fetch = async (path, request) => {
      requests.push(path);
      if (requests.filter(item => item === path).length === 1) return denied(1);
      if (path === "/api/auth") return Response.json({ user: { id: 41 }, token: "token".repeat(5), csrf: "csrf".repeat(5), locked: false, has_pin: false });
      return Response.json({ protocol: PAIRED_PROTOCOL, vault: null });
    };
    const login = await archiveLogin("signed", signal);
    assert.equal(login.ownerId, 41);
    const api = pairedHttp(login.session);
    assert.equal((await api.status(signal)).vault, null);
    assert.deepEqual(requests, ["/api/auth", "/api/auth", "/api/private-vault/v2/status", "/api/private-vault/v2/status"]);
    await assert.rejects(api.enroll({}, signal), error => error instanceof VaultHTTPError && error.status === 429);
    assert.equal(requests.filter(path => path.endsWith("/enrollment/begin")).length, 1);
  } finally { globalThis.fetch = previous; }
});

test("timeline page and delta preserve the server admission delay", async () => {
  const previous = globalThis.fetch;
  const signal = new AbortController().signal;
  const session = { init_data: "signed", token: "token", csrf: "csrf" };
  const request = { cursor: null, limit: 192 };
  try {
    globalThis.fetch = async () => denied(7);
    for (const load of [timelineHttp({ context: scope, session }), deltaHttp({ context: scope, session })(base, target)]) {
      await assert.rejects(load(request, signal), error => error instanceof TimelineRateLimited && error.retryAfter === 7);
    }
  } finally { globalThis.fetch = previous; }
});
