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
        if (error.status === 429) throw new TimelineRateLimited();
        if (error.status === 400) throw new TimelineWindowExpired();
      }
      throw error;
    }
  };
}
