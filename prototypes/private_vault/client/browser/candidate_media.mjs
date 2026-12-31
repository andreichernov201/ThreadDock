import { livePhotoType, playableAttachmentKind } from "../attachment_http.mjs";
import { TimelineAccessLost } from "../timeline_page.mjs";

// Native controls play a verified local copy. No download link or remote player is needed.
export function candidateMedia(root, text, accessLost) {
  const body = root.querySelector("#vault-media-body");
  const status = root.querySelector("#vault-media-status");
  let operation, url, poster, player;
  // Fetch only the prepared encrypted thumbnail for visible cards, never a
  // full original in the background. Older files get a still after opening.
  const thumbnails = new Map(), previewURLs = new Map(), previewTargets = new Map();
  const loaders = new Map(), visible = new Set(), prefetch = new Map(), missing = new Set(), attempted = new Set();
  let thumbnailBytes = 0, hidden = false;

  function stopPrefetch() { for (const controller of prefetch.values()) controller.abort(); }
  function pump() {
    if (operation || hidden) return;
    for (const node of visible) {
      if (prefetch.size >= 2) break;
      const key = previewTargets.get(node), load = loaders.get(node);
      if (!node.isConnected || !key || !load || missing.has(key) || thumbnails.has(key) || prefetch.has(node) || attempted.has(node)) continue;
      const controller = new AbortController();
      prefetch.set(node, controller);
      attempted.add(node);
      (async () => {
        try {
          const file = await load(AbortSignal.any([controller.signal, AbortSignal.timeout(16000)]));
          if (controller.signal.aborted || previewTargets.get(node) !== key) return;
          if (file) cachePreview(key, file);
          else missing.add(key);
        } catch (error) {
          if (!controller.signal.aborted) {
            if (error instanceof TimelineAccessLost) accessLost();
            // Don't hammer an unavailable preview. Opening the attachment or
            // refreshing its authorized window remains available.
            missing.add(key);
          }
        } finally {
          if (controller.signal.aborted) attempted.delete(node);
          prefetch.delete(node);
          pump();
        }
      })();
    }
  }
  const observer = new IntersectionObserver(entries => {
    for (const { target, isIntersecting } of entries) {
      if (isIntersecting && target.isConnected) visible.add(target);
      else { visible.delete(target); attempted.delete(target); prefetch.get(target)?.abort(); }
    }
    pump();
  });

  function dropPreviewURL(node) {
    const item = previewURLs.get(node);
    if (!item) return;
    item.image.remove();
    URL.revokeObjectURL(item.url);
    previewURLs.delete(node);
  }

  function detachPreview(node) {
    previewTargets.delete(node);
    loaders.delete(node);
    visible.delete(node);
    attempted.delete(node);
    observer.unobserve(node);
    prefetch.get(node)?.abort();
    dropPreviewURL(node);
  }

  function clearPreviews() {
    for (const node of previewURLs.keys()) dropPreviewURL(node);
    previewTargets.clear();
    loaders.clear();
    visible.clear();
    attempted.clear();
    observer.disconnect();
    stopPrefetch();
    missing.clear();
    thumbnails.clear();
    thumbnailBytes = 0;
  }

  function showPreview(node, key, load) {
    previewTargets.set(node, key);
    if (load && !loaders.has(node)) { loaders.set(node, load); observer.observe(node); }
    const file = thumbnails.get(key);
    if (!file) return dropPreviewURL(node);
    if (previewURLs.get(node)?.file === file) return;
    dropPreviewURL(node);
    thumbnails.delete(key);
    thumbnails.set(key, file);
    const image = document.createElement("img");
    const url = URL.createObjectURL(file);
    image.alt = "";
    image.src = url;
    node.append(image);
    previewURLs.set(node, { image, url, file, key });
  }

  function cachePreview(key, file) {
    if (!(file instanceof Blob) || file.size > 80 * 1024 || thumbnails.has(key)) return;
    thumbnails.set(key, file);
    missing.delete(key);
    thumbnailBytes += file.size;
    while (thumbnailBytes > 4 * 1024 * 1024 || thumbnails.size > 64) {
      const oldest = thumbnails.keys().next().value;
      thumbnailBytes -= thumbnails.get(oldest).size;
      thumbnails.delete(oldest);
      for (const [node, item] of previewURLs) if (item.key === oldest) dropPreviewURL(node);
    }
    for (const [node, selected] of previewTargets) if (selected === key && node.isConnected) showPreview(node, key);
  }

  function retain(key, element, pending) {
    if (!key || pending.signal.aborted || thumbnails.has(key)) return;
    const width = element.videoWidth || element.naturalWidth;
    const height = element.videoHeight || element.naturalHeight;
    if (!(width > 0 && height > 0)) return;
    const scale = Math.min(1, 360 / Math.max(width, height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    try {
      canvas.getContext("2d").drawImage(element, 0, 0, canvas.width, canvas.height);
      canvas.toBlob(file => {
        canvas.width = canvas.height = 0;
        if (!pending.signal.aborted) cachePreview(key, file);
      }, "image/webp", .72);
    } catch { canvas.width = canvas.height = 0; }
  }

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
    pump();
  }

  root.addEventListener("close", () => {
    if (!root.open && body.parentNode === root) { reset(); pump(); }
  });
  root.addEventListener("cancel", close);

  async function open(load, filename, inline, previewKey) {
    reset();
    if (inline && root.open) root.close();
    if (inline) inline.append(status, body);
    else if (!root.open) root.showModal();
    const pending = new AbortController();
    operation = pending;
    stopPrefetch();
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
      if (previewKey && (kind === "image" || kind === "video")) {
        element.addEventListener(kind === "image" ? "load" : "loadeddata", () => retain(previewKey, element, pending),
          { signal: pending.signal, once: true });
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
        retry.onclick = () => open(load, filename, inline, previewKey);
        status.append(" ", retry);
      }
    }
  }

  return { open, close, showPreview, detachPreview, clearPreviews,
    pause() { hidden = true; stopPrefetch(); if (player instanceof HTMLMediaElement) player.pause(); },
    resumePreviews() { hidden = false; pump(); },
  };
}
