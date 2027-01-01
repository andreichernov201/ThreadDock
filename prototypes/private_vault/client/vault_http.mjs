export class VaultHTTPError extends Error {
  constructor(status, retryAfter) {
    super("Private vault request was not accepted");
    this.status = status;
    if (typeof retryAfter === "string" && /^\d{1,6}$/.test(retryAfter)) this.retryAfter = Math.max(1, Number(retryAfter));
  }
}

const privatePath = /^\/api\/(?:private-vault\/v2\/(?:[a-z-]+\/)*[a-z-]+|auth|unlock|lock|logout)$/;

async function bodyJSON(response, maxBytes) {
  const size = Number(response.headers.get("Content-Length"));
  if (
    !response.body || size > maxBytes || !/^application\/json(?:;|$)/i.test(response.headers.get("Content-Type") ?? "")
  ) {
    await response.body?.cancel().catch(() => {});
    throw new Error("Cannot read private vault response");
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
      if (bytes > maxBytes) throw new Error("Private vault response exceeds its limit");
      json += decoder.decode(part.value, { stream: true });
    }
  } catch {
    await reader.cancel().catch(() => {});
    throw new Error("Cannot read private vault response");
  } finally {
    reader.releaseLock();
  }
}

export async function postVaultJSON(path, { session, data, signal, historyCache = false, maxBytes = 32 * 1024 }) {
  if (typeof path !== "string" || path.length > 120 || !privatePath.test(path)) {
    throw new Error("Cannot use private vault transport outside its origin");
  }
  const response = await fetch(path, {
    method: "POST",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    headers: {
      ...(path === "/api/auth" ? {} : {
        Authorization: "Bearer " + session.token,
        "X-CSRF-Token": session.csrf,
      }),
      ...(historyCache ? { "X-ThreadDock-Cache": "v1" } : {}),
      "Content-Type": "application/json",
    },
    body: JSON.stringify(data),
    signal,
  });
  if (!response.ok) {
    await response.body?.cancel().catch(() => {});
    throw new VaultHTTPError(response.status, response.headers.get("Retry-After"));
  }
  return bodyJSON(response, maxBytes);
}

export function postVaultJSONAfterAdmission(path, options) {
  return retryVaultAdmission(() => postVaultJSON(path, options), options.signal);
}

// A 429 with Retry-After denies admission before the request runs.
// Never repeat an ambiguous transport failure, or wait past the UI's budget.
export async function retryVaultAdmission(request, signal) {
  let remaining = 15;
  for (let attempt = 0; ; attempt++) {
    signal?.throwIfAborted();
    try {
      return await request();
    } catch (error) {
      if (!(error instanceof VaultHTTPError) || error.status !== 429 || !error.retryAfter
          || error.retryAfter > remaining || attempt >= 3) throw error;
      remaining -= error.retryAfter;
      await new Promise((resolve, reject) => {
        signal?.throwIfAborted();
        const abort = () => {
          clearTimeout(timer);
          reject(signal.reason);
        };
        const timer = setTimeout(() => {
          signal?.removeEventListener("abort", abort);
          resolve();
        }, error.retryAfter * 1000);
        signal?.addEventListener("abort", abort, { once: true });
      });
    }
  }
}
