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
        const retry = document.createElement("button");
        retry.className = "button subtle";
        retry.type = "button";
        retry.textContent = text("MEDIA_RETRY");
        retry.onclick = () => open(load, filename, inline);
        status.append(" ", retry);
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

export function galleryPreviews(pace, accessLost, ordinary = false) {
  // Retain only scaled frames from the current gallery. Never cache source files.
  const recent = new Map();
  const maxBytes = (ordinary ? 20 : 10) * 1024 * 1024;
  let bytes = 0, closed = false, paused = 0;
  function take(node) {
    const canvas = recent.get(node);
    if (canvas) {
      bytes -= canvas.width * canvas.height * 4;
      recent.delete(node);
    }
    return canvas;
  }
  function retain(node) {
    const canvas = node.querySelector("canvas");
    if (!canvas || recent.has(node)) return;
    recent.set(node, canvas);
    bytes += canvas.width * canvas.height * 4;
    while (bytes > maxBytes || recent.size > (ordinary ? 48 : 24)) {
      const oldest = take(recent.keys().next().value);
      oldest.remove();
      oldest.width = 0;
    }
  }
  const waiting = new Map(), active = new Map(), loaders = new WeakMap();
  const visible = new Set();
  function pump() {
    while (!paused && !closed && active.size < 1 && waiting.size) {
      const [node, load] = waiting.entries().next().value;
      waiting.delete(node);
      const controller = new AbortController();
      active.set(node, controller);
      draw(node, load, controller).finally(() => {
        active.delete(node);
        if (!closed && controller.signal.aborted && visible.has(node) && !node.querySelector("canvas")) {
          waiting.set(node, load);
        }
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
    if (closed) return;
    for (const { target, isIntersecting } of entries) {
      if (target.isConnected && isIntersecting) {
        visible.add(target);
        if (active.has(target)) continue;
        take(target);
        if (!target.querySelector("canvas")) waiting.set(target, loaders.get(target));
      } else if (!isIntersecting) {
        waiting.delete(target);
        active.get(target)?.abort();
        visible.delete(target);
        retain(target);
      }
    }
    pump();
  }, { rootMargin: ordinary ? "240px 0px" : "120px 0px" });
  return {
    async foreground(load) {
      paused++;
      for (const controller of active.values()) controller.abort();
      try { return await load(); }
      finally { paused--; pump(); }
    },
    add(node, item, load) {
      if (!["image", "video"].includes(playableAttachmentKind(item.mime_type))) return;
      loaders.set(node, load);
      observer.observe(node);
    },
    clear() {
      closed = true;
      observer.disconnect();
      for (const canvas of recent.values()) canvas.width = 0;
      recent.clear();
      bytes = 0;
      waiting.clear();
      visible.clear();
      for (const controller of active.values()) controller.abort();
      active.clear();
    },
  };
}
