import { createArchiveClient, UserError } from "../archive/web/archive-api.js";
import { catalogs, fill, messageCount } from "../archive/web/texts.js";
import { createArchiveFixture } from "./archive_fixture.mjs";
import {
  boundedMediaBlob,
  MediaTooLarge,
  playbackKind,
} from "../archive/web/playback.js";

const COPY = catalogs.ru;

function assert(value, message) {
  if (!value) throw new Error(message);
}

Deno.test("UI copy references exist and copy stays outside app logic", async () => {
  for (const filename of ["app.js", "statistics.js"]) {
    const source = await Deno.readTextFile(`archive/web/${filename}`);
    assert(!/[\u0400-\u04ff]/.test(source), `${filename} contains inline copy`);
    for (const match of source.matchAll(/COPY\.([A-Z][A-Z0-9_]*)/g)) {
      assert(match[1] in COPY, `Missing copy key: ${match[1]}`);
    }
    for (const match of source.matchAll(/COPY\["([^"]+)"\]/g)) {
      assert(match[1] in COPY, `Missing copy key: ${match[1]}`);
    }
  }
});

Deno.test("Template interpolation never interprets values as placeholders", () => {
  assert(fill("<p>{{0}}</p>{{1}}", "{{1}}", "safe") === "<p>{{1}}</p>safe");
});

Deno.test("Templates reject missing or extra arguments", () => {
  for (
    const [template, args] of [["{{0}}{{1}}", ["one"]], ["{{0}}", [
      "one",
      "extra",
    ]]]
  ) {
    let mismatch = false;
    try {
      fill(template, ...args);
    } catch (error) {
      mismatch = error instanceof TypeError;
    }
    assert(mismatch, "Invalid template arguments were accepted");
  }
});

Deno.test("Archive filters keep events within the selected conversation", async () => {
  const api = createArchiveFixture();
  const all = await api.request("/api/events?kind=all&chat=0");
  assert(all.items.length > 0, "Unscoped feed is empty");
  const scoped = await api.request("/api/events?kind=all&chat=1");
  assert(scoped.items.length > 0, "Selected conversation has no events");
  assert(
    scoped.items.every((item) => item.chat_id === 1),
    "Foreign conversation in scoped feed",
  );
  const gallery = await api.request("/api/gallery?chat=0");
  assert(gallery.items.length > 0, "All-conversation gallery is empty");
});

Deno.test("Archive fixture isolates changes", async () => {
  const first = createArchiveFixture(), second = createArchiveFixture();
  const originalPaused = (await first.request("/api/session")).owner.paused;
  await first.request("/api/settings", {
    method: "PATCH",
    body: { paused: true },
  });
  const changed = await first.request("/api/session");
  const independent = await second.request("/api/session");
  assert(changed.owner.paused === true, "Demo setting was not updated");
  assert(
    independent.owner.paused === originalPaused,
    "Demo leaked across instances",
  );
});

Deno.test("English copy has the same keys and interpolation slots", () => {
  function check(ru, en, key) {
    if (typeof ru === "object") {
      const expected = key === "MESSAGE_FORMS"
        ? ["one", "other"]
        : Object.keys(ru);
      assert(
        JSON.stringify(expected.sort()) ===
          JSON.stringify(Object.keys(en).sort()),
        key,
      );
      for (const child of expected) check(ru[child], en[child], child);
      return;
    }
    assert(typeof en === "string" && !/[\u0400-\u04ff]/.test(en), key);
    const slots = (text) =>
      [...text.matchAll(/\{\{\d+\}\}/g)].map((v) => v[0]).sort().join();
    assert(slots(ru) === slots(en), key);
  }
  check(catalogs.ru, catalogs.en, "catalogs");
});

Deno.test("Message counts use the selected locale’s plural forms", () => {
  const cases = {
    0: "сообщений",
    1: "сообщение",
    2: "сообщения",
    5: "сообщений",
    11: "сообщений",
    21: "сообщение",
    22: "сообщения",
  };
  for (const [amount, word] of Object.entries(cases)) {
    assert(messageCount("ru", Number(amount)) === `${amount} ${word}`, amount);
  }
  assert(messageCount("en", 21) === "21 messages");
});

Deno.test("Modal media is size-bounded even without Content-Length", async () => {
  let cancelled = false;
  const bytes = new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array(8));
    },
    cancel() {
      cancelled = true;
    },
  });
  const response = new Response(bytes);
  try {
    await boundedMediaBlob(response, 4);
    throw new Error("Oversized body was accepted");
  } catch (error) {
    assert(error instanceof MediaTooLarge, "Oversized body had wrong error");
  }
  assert(cancelled, "Oversized stream continued");
  const file = await boundedMediaBlob(
    new Response(new Uint8Array(4), {
      headers: { "Content-Type": "video/mp4" },
    }),
    4,
  );
  assert(
    file.size === 4 && file.type === "video/mp4",
    "Valid media was changed",
  );
  assert(playbackKind(file.type) === "video", "Video was not recognized");
  assert(
    playbackKind("image/svg+xml") === "file",
    "Untrusted SVG was treated as previewable",
  );
});

function testArchiveClient(fetchResponse) {
  const reads = new AbortController();
  const session = {
    epoch: 1,
    token: "fixture-token",
    csrf: "fixture-csrf",
    language: "ru",
    readSignal: reads.signal,
  };
  const rejections = [];
  const api = createArchiveClient({
    getSession: () => session,
    getCopy: () => COPY,
    onSessionRejected: (reason) => rejections.push(reason),
    fetchResponse,
  });
  return { api, reads, session, rejections };
}

async function checkFailure(promise, check) {
  try {
    await promise;
  } catch (error) {
    check(error);
    return;
  }
  throw new Error("Expected the API request to fail");
}

Deno.test("Archive JSON requests share private transport and preserve write bodies", async () => {
  const calls = [];
  const { api, reads } = testArchiveClient((path, options) => {
    calls.push({ path, ...options });
    return Response.json({ ok: true });
  });
  assert((await api.request("/api/session")).ok);
  await api.request("/api/settings", {
    method: "PATCH",
    body: { paused: true },
  });
  const form = new FormData();
  const signal = new AbortController().signal;
  await api.request("/api/settings", { method: "POST", body: form, signal });

  for (const { headers, cache, credentials } of calls) {
    assert(headers.Authorization === "Bearer fixture-token");
    assert(headers["X-CSRF-Token"] === "fixture-csrf");
    assert(headers["Accept-Language"] === "ru");
    assert(cache === "no-store" && credentials === "omit");
  }
  const [read, write, multipart] = calls;
  assert(read.path === "/api/session" && read.method === "GET");
  assert(read.signal === reads.signal && write.signal === undefined);
  assert(write.method === "PATCH" && write.body === '{"paused":true}');
  assert(write.headers["Content-Type"] === "application/json");
  assert(multipart.signal === signal && multipart.body === form);
  assert(!("Content-Type" in multipart.headers));
});

Deno.test("Archive media keeps preview and file paths, bearer-only headers and byte limits", async () => {
  const calls = [];
  const { api, reads } = testArchiveClient((path, options) => {
    calls.push({ path, ...options });
    if (path.endsWith("/preview")) return new Response(null, { status: 204 });
    if (options.method === "HEAD") return new Response(null);
    return new Response(new Uint8Array(4), {
      headers: { "Content-Type": "video/mp4" },
    });
  });
  assert(await api.media("asset", { preview: true }) === null);
  assert(await api.media("asset", { head: true }) === null);
  const blob = await api.media("asset", { maxBytes: 4 });
  assert(blob.size === 4 && blob.type === "video/mp4");
  await checkFailure(api.media("asset", { maxBytes: 3 }), (error) => {
    assert(error instanceof MediaTooLarge);
  });
  for (const { headers, cache, credentials, signal } of calls) {
    assert(Object.keys(headers).length === 1);
    assert(headers.Authorization === "Bearer fixture-token");
    assert(cache === "no-store" && credentials === "omit");
    assert(signal === reads.signal);
  }
  assert(
    calls[0].path === "/api/media/asset/preview" && calls[0].method === "GET",
  );
  assert(
    calls[1].path === "/api/media/asset/file" && calls[1].method === "HEAD",
  );
});

Deno.test("Archive JSON and media failures report the same trusted errors", async () => {
  const operation = "a".repeat(32);
  const cases = [
    [
      401,
      { message_key: "authentication" },
      "expired",
      COPY.SIGN_IN_AGAIN,
      operation,
    ],
    [
      423,
      { message_key: "locked" },
      "locked",
      COPY.YOUR_ARCHIVE_IS_LOCKED,
      operation,
    ],
    [404, { code: 404 }, undefined, COPY.ITEM_NOT_FOUND, operation],
    [
      500,
      { message_key: "constructor", operation_id: "not-an-id" },
      undefined,
      COPY.ACTION_FAILED,
      "",
    ],
  ];
  for (const [status, payload, reason, message, supportCode] of cases) {
    for (
      const call of [
        (api) => api.request("/api/session"),
        (api) => api.media("asset"),
      ]
    ) {
      const { api, rejections } = testArchiveClient(() =>
        Response.json({ ...payload, error: "private server details" }, {
          status,
          headers: { "X-Operation-Id": operation },
        })
      );
      await checkFailure(call(api), (error) => {
        assert(error instanceof UserError && error.message === message);
        assert(error.supportCode === supportCode);
      });
      assert(
        rejections.length === (reason ? 1 : 0) && rejections[0] === reason,
      );
    }
  }
});

Deno.test("Cancelled and previous-session requests cannot lock a new session", async () => {
  for (
    const [call, invalidate] of [
      [(api) => api.request("/api/session"), ({ reads }) => reads.abort()],
      [(api) => api.media("asset"), ({ session }) => session.epoch++],
    ]
  ) {
    let respond;
    const context = testArchiveClient(() =>
      new Promise((resolve) => respond = resolve)
    );
    const result = call(context.api);
    invalidate(context);
    respond(Response.json({ message_key: "locked" }, { status: 423 }));
    await checkFailure(result, (error) => assert(error.name === "AbortError"));
    assert(context.rejections.length === 0);
  }
});

Deno.test("Archive media aborts an old response and ignores a file that finished after reset", async () => {
  let respond;
  const first = testArchiveClient(() =>
    new Promise((resolve) => respond = resolve)
  );
  const pending = first.api.media("asset");
  let cancelled = false;
  first.session.epoch++;
  respond(new Response(new ReadableStream({ cancel: () => cancelled = true })));
  await checkFailure(pending, (error) => assert(error.name === "AbortError"));
  assert(cancelled, "Old media stream was not cancelled");

  let read;
  const started = new Promise((resolve) => read = resolve);
  let body;
  const second = testArchiveClient(() =>
    new Response(
      new ReadableStream({
        start(controller) {
          body = controller;
        },
        pull() {
          read();
        },
      }, { highWaterMark: 0 }),
    )
  );
  const downloading = second.api.media("asset");
  await started;
  second.session.epoch++;
  body.enqueue(new Uint8Array([0]));
  body.close();
  await checkFailure(
    downloading,
    (error) => assert(error.name === "AbortError"),
  );
});
