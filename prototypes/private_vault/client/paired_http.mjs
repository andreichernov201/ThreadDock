import { postVaultJSON, postVaultJSONAfterAdmission } from "./vault_http.mjs";

const prefix = "/api/private-vault/v2";
export const PAIRED_PROTOCOL = "threaddock.private-vault.enrollment.paired.v1";

export function pairedHttp(session) {
  const current = { ...session };
  async function send(path, fields, signal) {
    const post = path === "/status" ? postVaultJSONAfterAdmission : postVaultJSON;
    const data = await post(prefix + path, {
      session: current,
      data: { protocol: PAIRED_PROTOCOL, init_data: current.init_data, ...fields },
      signal,
    });
    if (data?.protocol !== PAIRED_PROTOCOL) throw new Error("Cannot read paired private vault response");
    return data;
  }
  return Object.freeze({
    status: (signal) => send("/status", {}, signal),
    confirmScope: (fields, signal) => send("/scope/confirm", fields, signal),
    enroll: (recipients, signal) => send("/enrollment/begin", { recipients }, signal),
    recover: (signal) => send("/recovery/begin", {}, signal),
    confirm: (challenge_id, purpose, answers, signal) =>
      send("/proof/confirm", { challenge_id, purpose, answers }, signal),
    consent: (fields, signal) => send("/capture", fields, signal),
    lock: () => postVaultJSON("/api/lock", { session: current, data: {} }),
    logout: () => postVaultJSON("/api/logout", { session: current, data: {} }),
  });
}
