import {
  TIMELINE_CIPHERTEXT_BYTES,
  TIMELINE_PAGE_FORMAT,
  TimelineAccessLost,
  timelineScope,
  TimelineWindowExpired,
} from "./timeline_page.mjs";

const route = "/api/private-vault/v2/timeline/page";
// Allow the refs and envelope around the bounded base64 body.
const responseBytes = TIMELINE_CIPHERTEXT_BYTES + 32 * 1024;

async function responsePage(response) {
  const size = Number(response.headers.get("Content-Length"));
  if (
    !response.body || size > responseBytes ||
    !/^application\/json(?:;|$)/i.test(response.headers.get("Content-Type") ?? "")
  ) {
    await response.body?.cancel().catch(() => {});
    throw new Error("Cannot read private vault timeline");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let bytes = 0;
  let json = "";
  try {
    for (;;) {
      const part = await reader.read();
      if (part.done) return JSON.parse(json + decoder.decode());
      bytes += part.value.byteLength;
      if (bytes > responseBytes) throw new Error("Private timeline response is too large");
      json += decoder.decode(part.value, { stream: true });
    }
  } catch {
    await reader.cancel().catch(() => {});
    throw new Error("Cannot read private vault timeline");
  } finally {
    reader.releaseLock();
  }
}

export function timelineHttp({ context, session }) {
  const { vault_id, key_epoch } = timelineScope(context);
  const { token, csrf, init_data } = session;
  const headers = { Authorization: "Bearer " + token, "X-CSRF-Token": csrf, "Content-Type": "application/json" };
  return async ({ cursor, limit }, signal) => {
    const response = await fetch(route, {
      method: "POST",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      headers,
      body: JSON.stringify({ protocol: TIMELINE_PAGE_FORMAT, init_data, vault_id, key_epoch, cursor, limit }),
      signal,
    });
    if (!response.ok) {
      await response.body?.cancel().catch(() => {});
      if (response.status === 401 || response.status === 403 || response.status === 423) throw new TimelineAccessLost();
      if (response.status === 400) throw new TimelineWindowExpired();
      throw new Error("Cannot read private vault timeline");
    }
    return responsePage(response);
  };
}
