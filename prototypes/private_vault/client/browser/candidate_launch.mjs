import { postVaultJSON, postVaultJSONAfterAdmission } from "../vault_http.mjs";

const signedSeconds = 300;
const maxInitData = 16_384;

export function telegramLaunch(fragment = globalThis.location.hash, now = Date.now()) {
  // Telegram puts its raw signed assertion in the launch fragment, not in an API URL.
  if (fragment.length > maxInitData * 3 + 1024) return null;
  const [initData, ...duplicates] = new URLSearchParams(fragment.slice(1)).getAll("tgWebAppData");
  if (!initData || duplicates.length || initData.length > maxInitData) return null;
  const [authDate, ...moreDates] = new URLSearchParams(initData).getAll("auth_date");
  if (!/^[1-9][0-9]{0,11}$/.test(authDate ?? "") || moreDates.length) return null;
  const expires = (Number(authDate) + signedSeconds) * 1000;
  if (expires <= now || expires > now + (signedSeconds + 30) * 1000) return null;
  return { initData, expires };
}

export async function archiveLogin(initData, signal) {
  const value = await postVaultJSONAfterAdmission("/api/auth", { data: { init_data: initData }, signal });
  if (
    !Number.isSafeInteger(value?.user?.id) || value.user.id < 1 ||
    ![value.token, value.csrf].every((item) => typeof item === "string" && /^[\w-]{20,100}$/.test(item)) ||
    typeof value.locked !== "boolean" || typeof value.has_pin !== "boolean"
  ) throw new Error("Cannot open archive session");
  return {
    ownerId: value.user.id,
    session: { token: value.token, csrf: value.csrf, init_data: initData },
    hasPin: value.has_pin,
    autoLock: Number.isInteger(value.auto_lock) && value.auto_lock > 0 ? value.auto_lock : 300,
    locked: value.locked,
    locale: value.language === "en" ? "en" : "ru",
  };
}

export function unlockArchive(session, pin, signal) {
  if (!/^[0-9]{6,12}$/.test(pin)) throw new Error("Invalid archive PIN");
  return postVaultJSON("/api/unlock", { session, data: { pin }, signal });
}
