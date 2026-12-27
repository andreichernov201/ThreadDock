import { boundedMediaBlob, VIEWER_BYTES } from "./playback.js";

export class UserError extends Error {
  constructor(message, supportCode = "") {
    super(message);
    this.supportCode = supportCode;
  }
}

const errorCopy = {
  authentication: "SIGN_IN_AGAIN",
  401: "SIGN_IN_AGAIN",
  403: "ACCESS_DENIED",
  404: "ITEM_NOT_FOUND",
  429: "TRY_LATER",
  locked: "YOUR_ARCHIVE_IS_LOCKED",
  not_found: "ITEM_NOT_FOUND",
  internal: "ACTION_FAILED",
  pin_incorrect: "PIN_INCORRECT",
  biometric_invalid: "BIOMETRIC_FAILED",
  pin_length: "PIN_LENGTH",
  protected_media: "PROTECTED_FILE",
  remote_media: "REMOTE_MEDIA",
  ephemeral_copy_missing: "EPHEMERAL_COPY_MISSING",
  invalid_query: "INVALID_DETAILS",
  invalid_body: "INVALID_DETAILS",
  confirmation_required: "ACTION_FAILED",
  consent_required: "CONSENT_REQUIRED",
  private_archive_legacy_only: "PRIVATE_ARCHIVE_LEGACY_ONLY",
  export_format: "INVALID_DETAILS",
  retry_confirmation: "CHECK_TELEGRAM_FIRST",
  retry_stale: "CHECK_TELEGRAM_FIRST",
  vault_not_private: "VAULT_NOT_PRIVATE",
  vault_requirements: "VAULT_REQUIREMENTS",
  invalid_details: "INVALID_DETAILS",
  timezone_invalid: "TIMEZONE_INVALID",
  invalid_request: "INVALID_DETAILS",
};

function apiError(response, payload, copy) {
  const key = Object.hasOwn(errorCopy, payload.message_key)
    ? errorCopy[payload.message_key]
    : Object.hasOwn(errorCopy, payload.code)
    ? errorCopy[payload.code]
    : undefined;
  const operation = payload.operation_id ||
    response.headers.get("X-Operation-Id") || "";
  const supportCode = /^[a-f0-9]{32}$/.test(operation) ? operation : "";
  return new UserError(
    Object.hasOwn(copy, key) ? copy[key] : copy.ACTION_FAILED,
    supportCode,
  );
}

function staleResponse() {
  return new DOMException("Stale response", "AbortError");
}

// The Mini App owns session state and decides how to present a lock or sign-in.
export function createArchiveClient({
  getSession,
  getCopy,
  onSessionRejected,
  fetchResponse = (path, options) => fetch(path, options),
}) {
  function fetchPrivate(path, options) {
    return fetchResponse(path, {
      ...options,
      credentials: "omit",
      cache: "no-store",
    });
  }

  function isCurrent(epoch, signal) {
    // A reply from the previous session must not even change the login screen.
    return epoch === getSession().epoch && !signal?.aborted;
  }

  function requireCurrent(epoch, signal) {
    if (!isCurrent(epoch, signal)) throw staleResponse();
  }

  function responseError(response, payload) {
    if (response.status === 401) onSessionRejected("expired");
    if (response.status === 423) onSessionRejected("locked");
    return apiError(response, payload, getCopy());
  }

  async function request(path, options = {}) {
    const { epoch, token, csrf, language, readSignal } = getSession();
    const method = options.method || "GET";
    const signal = options.signal ||
      (method === "GET" ? readSignal : undefined);
    const headers = {
      Authorization: `Bearer ${token}`,
      "X-CSRF-Token": csrf,
      "Accept-Language": language,
      ...options.headers,
    };
    let body = options.body;
    if (body && !(body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    const response = await fetchPrivate(path, {
      method,
      headers,
      body,
      signal,
    });
    const data = await response.json().catch(() => null);
    requireCurrent(epoch, signal);
    if (!response.ok) throw responseError(response, data || {});
    if (!data) throw new UserError(getCopy().ACTION_FAILED);
    return data;
  }

  async function media(id, options = {}) {
    const { epoch, token, readSignal } = getSession();
    const {
      preview,
      head,
      maxBytes = VIEWER_BYTES,
      signal = readSignal,
    } = options;
    const response = await fetchPrivate(
      `/api/media/${id}/${preview ? "preview" : "file"}`,
      {
        method: head ? "HEAD" : "GET",
        headers: { Authorization: `Bearer ${token}` },
        signal,
      },
    );
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      requireCurrent(epoch, signal);
      throw responseError(response, data);
    }
    if (!isCurrent(epoch, signal)) {
      await response.body?.cancel().catch(() => {});
      throw staleResponse();
    }
    if (head || response.status === 204) return null;
    const blob = await boundedMediaBlob(response, maxBytes);
    requireCurrent(epoch, signal);
    return blob;
  }

  return { request, media };
}
