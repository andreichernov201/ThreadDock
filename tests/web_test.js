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
