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

// Draw a bounded still, never a remote URL. Discard the original after decoding.
async function thumbnail(file, signal) {
  if (file.type === livePhotoType) {
    const header = new DataView(await file.slice(0, 8).arrayBuffer());
    const end = header.getUint32(4) + 8;
    if (header.getUint32(0) !== 0x54444c31 || end <= 8 || end >= file.size) throw new Error();
    file = file.slice(8, end, "image/jpeg");
  }
  signal.throwIfAborted();
  const video = playableAttachmentKind(file.type) === "video";
  const source = document.createElement(video ? "video" : "img");
  const url = URL.createObjectURL(file);
  try {
    await new Promise((resolve, reject) => {
      source.onerror = reject;
      signal.addEventListener("abort", reject, { once: true });
      if (video) {
        source.playsInline = source.muted = true;
        source.preload = "auto";
        source.onloadeddata = resolve;
      } else source.onload = resolve;
      source.src = url;
    });
    signal.throwIfAborted();
    const w = source.videoWidth || source.naturalWidth, h = source.videoHeight || source.naturalHeight;
    const canvas = document.createElement("canvas");
    const scale = Math.min(1, 420 / Math.max(w, h));
    canvas.width = Math.max(1, Math.round(w * scale));
    canvas.height = Math.max(1, Math.round(h * scale));
    canvas.getContext("2d").drawImage(source, 0, 0, canvas.width, canvas.height);
    return canvas;
  } finally {
    source.removeAttribute("src");
    if (video) source.load();
    URL.revokeObjectURL(url);
  }
}

export function galleryPreviews(pace, accessLost) {
  const waiting = new Map(), active = new Map(), loaders = new WeakMap();
  function pump() {
    while (active.size < 1 && waiting.size) {
      const [node, load] = waiting.entries().next().value;
      waiting.delete(node);
      const controller = new AbortController();
      active.set(node, controller);
      draw(node, load, controller).finally(() => {
        if (active.get(node) === controller) active.delete(node);
        pump();
      });
    }
  }
  async function draw(node, load, controller) {
    try {
      await pace(controller.signal);
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]);
      const file = await load(signal);
      if (!file || signal.aborted) return;
      const canvas = await thumbnail(file, signal);
      if (!signal.aborted && node.isConnected) node.append(canvas);
    } catch (error) {
      if (!controller.signal.aborted && error instanceof TimelineAccessLost) accessLost();
    }
  }
  const observer = new IntersectionObserver(entries => {
    for (const { target, isIntersecting } of entries) {
      if (target.isConnected && isIntersecting && !active.has(target)) {
        waiting.set(target, loaders.get(target));
      } else if (!isIntersecting) {
        waiting.delete(target);
        active.get(target)?.abort();
        active.delete(target);
        target.querySelector("canvas")?.remove();
      }
    }
    pump();
  });
  return {
    add(node, item, load) {
      if (!["image", "video"].includes(playableAttachmentKind(item.mime_type))) return;
      loaders.set(node, load);
      observer.observe(node);
    },
    clear() {
      observer.disconnect();
      waiting.clear();
      for (const controller of active.values()) controller.abort();
      active.clear();
    },
  };
}
