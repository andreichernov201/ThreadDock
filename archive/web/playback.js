const mediaTypes = {
  image: new Set([
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/avif",
  ]),
  video: new Set(["video/mp4", "video/webm"]),
  audio: new Set(["audio/ogg", "audio/mpeg", "audio/mp4"]),
};

// Standard Bot API archive copies default to 20 MB. Larger files need a separate streaming path.
export const VIEWER_BYTES = 128 * 1024 * 1024;
export const THUMBNAIL_BYTES = 1024 * 1024;

export class MediaTooLarge extends Error {}

export function playbackKind(type) {
  return Object.keys(mediaTypes).find((kind) => mediaTypes[kind].has(type)) ||
    "file";
}

export async function boundedMediaBlob(response, limit) {
  const stream = response.body;
  if (!stream) return null;
  if (Number(response.headers.get("Content-Length")) > limit) {
    await stream.cancel().catch(() => {});
    throw new MediaTooLarge();
  }
  const reader = stream.getReader(), chunks = [];
  let bytes = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > limit) throw new MediaTooLarge();
      chunks.push(value);
    }
    const type = (response.headers.get("Content-Type") || "").split(";", 1)[0]
      .trim();
    return bytes ? new Blob(chunks, { type }) : null;
  } finally {
    // Cancel also on a short read, an aborted session or a body larger than advertised.
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

let playerReady;

export function loadPlaybackControls() {
  if (
    !globalThis.customElements ||
    !globalThis.ShadowRoot || !("adoptedStyleSheets" in document) ||
    !("adoptedStyleSheets" in ShadowRoot.prototype) ||
    !globalThis.CSSStyleSheet?.prototype.replaceSync
  ) return Promise.resolve(false);

  playerReady ??= import("./videojs-10.9.0.js").then(() => true, () => false);
  return playerReady;
}

export async function controlsWithin(promise) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((resolve) => {
        timer = setTimeout(() => resolve(false), 1200);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

export function preparePlayback(media, kind, url, options) {
  const element = document.createElement(kind);
  element.controls = true;
  element.preload = "metadata";
  element.className = "archive-av";
  element.setAttribute("aria-label", media.filename);
  element.setAttribute("controlsList", "nodownload noremoteplayback");
  element.setAttribute("disableremoteplayback", "");
  if (kind === "video") {
    element.playsInline = true;
    element.setAttribute("x-webkit-airplay", "deny");
    element.setAttribute("disablepictureinpicture", "");
  }
  element.addEventListener("error", options.onError, {
    once: true,
    signal: options.signal,
  });
  element.src = url;
  return element;
}

export function showPlayback(target, element, kind, lang, enhanced) {
  target.dataset.playback = "native";
  const playerName = kind + "-player", skinName = kind + "-skin";
  if (
    enhanced && customElements.get(playerName) &&
    customElements.get(skinName) &&
    customElements.get("media-i18n")
  ) {
    const locale = document.createElement("media-i18n");
    const player = document.createElement(playerName);
    const skin = document.createElement(skinName);
    locale.lang = lang;
    skin.append(element);
    player.append(skin);
    locale.append(player);
    target.replaceChildren(locale);
    // Keep the native controls if the custom skin couldn't initialize.
    if (skin.shadowRoot?.querySelector("media-play-button")) {
      element.controls = false;
      target.dataset.playback = "videojs";
      return;
    }
  }
  target.replaceChildren(element);
}

export function stopPlayback(element) {
  if (element instanceof HTMLMediaElement) {
    element.pause();
    element.removeAttribute("src");
    element.load();
  } else {
    element?.removeAttribute("src");
  }
  element?.remove();
}
