import {
  TIMELINE_CIPHERTEXT_BYTES,
  TIMELINE_PAGE_FORMAT,
  TimelineAccessLost,
  TimelineRateLimited,
  timelineScope,
  TimelineWindowExpired,
} from "./timeline_page.mjs";
import { postVaultJSON, VaultHTTPError } from "./vault_http.mjs";

const route = "/api/private-vault/v2/timeline/page";
// Allow the refs and envelope around the bounded base64 body.
const responseBytes = TIMELINE_CIPHERTEXT_BYTES + 96 * 1024 + 700 * 1024;

export function timelineHttp({ context, session }) {
  const { vault_id, key_epoch } = timelineScope(context);
  const credentials = { ...session };
  return async ({ cursor, limit, historyCache }, signal) => {
    try {
      return await postVaultJSON(route, {
        session: credentials,
        historyCache,
        data: { protocol: TIMELINE_PAGE_FORMAT, init_data: credentials.init_data, vault_id, key_epoch, cursor, limit },
        signal,
        maxBytes: responseBytes,
      });
    } catch (error) {
      if (error instanceof VaultHTTPError) {
        if ([401, 403, 423].includes(error.status)) throw new TimelineAccessLost();
        if (error.status === 429) throw new TimelineRateLimited(error.retryAfter);
        if (error.status === 400) throw new TimelineWindowExpired();
      }
      throw error;
    }
  };
}

const deltaProtocol = "threaddock.private-vault.timeline-delta.v1";
export function deltaHttp({ context, session }) {
  const { vault_id, key_epoch } = timelineScope(context);
  const credentials = { ...session };
  return (base, target) => async ({ cursor, limit }, signal) => {
    const sentCursor = cursor ?? "";
    try {
      const page = await postVaultJSON("/api/private-vault/v2/timeline/delta", {
        session: credentials, signal, maxBytes: responseBytes,
        data: { protocol: deltaProtocol, init_data: credentials.init_data, vault_id, key_epoch,
          base_revision: base, target_revision: target, cursor: sentCursor, limit },
      });
      if (page?.base_revision !== base || page.target_revision !== target || page.cursor !== sentCursor) throw new Error();
      const { base_revision, target_revision, ...standard } = page;
      return { ...standard, cursor };
    } catch (error) {
      if (error instanceof VaultHTTPError) {
        if ([401, 403, 423].includes(error.status)) throw new TimelineAccessLost();
        if (error.status === 429) throw new TimelineRateLimited(error.retryAfter);
        if ([400, 404, 409].includes(error.status)) throw new TimelineWindowExpired();
      }
      throw error;
    }
  };
}
