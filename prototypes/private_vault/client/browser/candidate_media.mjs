import { livePhotoType, playableAttachmentKind } from "../attachment_http.mjs";
import { TimelineAccessLost } from "../timeline_page.mjs";

// Native controls play a verified local copy. No download link or remote player is needed.
export function candidateMedia(root, text, accessLost) {
  const body = root.querySelector("#vault-media-body");
  const status = root.querySelector("#vault-media-status");
  let operation, url, poster, player;

  function reset() {
    operation?.abort();
    operation = undefined;
    if (player instanceof HTMLMediaElement) {
      player.pause();
      player.removeAttribute("poster");
      player.removeAttribute("src");
      player.load();
    } else {
      player?.removeAttribute("src");
    }
    player = undefined;
    body.className = "archive-media-stage";
    body.replaceChildren();
    if (body.parentNode !== root) root.append(status, body);
    status.textContent = "";
    if (url) URL.revokeObjectURL(url);
    if (poster) URL.revokeObjectURL(poster);
    poster = url = undefined;
  }

  function close() {
    reset();
    if (root.open) root.close();
  }

  root.addEventListener("close", () => {
    if (!root.open && body.parentNode === root) reset();
  });
  root.addEventListener("cancel", close);

  async function open(load, filename, inline) {
    reset();
    if (inline) inline.append(status, body);
    else if (!root.open) root.showModal();
    const pending = new AbortController();
    operation = pending;
    status.textContent = text("MEDIA_OPENING");
    try {
      let file = await load(pending.signal);
      if (operation !== pending) return;
      if (!(file instanceof Blob)) throw new Error();
      const kind = playableAttachmentKind(file.type);
      if (!kind) throw new Error();
      const element = document.createElement(kind === "image" ? "img" : kind);
      if (element instanceof HTMLMediaElement) {
        element.className = "archive-av";
        element.controls = true;
        element.preload = "metadata";
        element.disableRemotePlayback = true;
        element.setAttribute("controlsList", "nodownload noremoteplayback");
      }
      if (element instanceof HTMLVideoElement) {
        element.playsInline = true;
        element.disablePictureInPicture = true;
      }
      if (element instanceof HTMLImageElement) element.alt = filename;
      element.setAttribute("aria-label", filename || text("MEDIA"));
      element.addEventListener("error", () => {
        if (operation === pending) status.textContent = text("MEDIA_FAILED");
      }, { signal: pending.signal, once: true });
      if (file.type === livePhotoType) {
        const header = new DataView(await file.slice(0, 8).arrayBuffer());
        if (operation !== pending) return;
        const split = 8 + header.getUint32(4);
        if (header.getUint32(0) !== 0x54444c31 || split <= 8 || split >= file.size) throw new Error();
        poster = URL.createObjectURL(file.slice(8, split, "image/jpeg"));
        element.poster = poster;
        file = file.slice(split, file.size, "video/mp4");
      }
      url = URL.createObjectURL(file);
      player = element;
      body.classList.add("archive-media-" + kind);
      element.src = url;
      body.replaceChildren(element);
      status.textContent = "";
    } catch (error) {
      if (operation !== pending) return;
      if (error instanceof TimelineAccessLost) {
        close();
        accessLost();
      } else {
        status.textContent = text("MEDIA_FAILED");
      }
    }
  }

  return { open, close };
}
