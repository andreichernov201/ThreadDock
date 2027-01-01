import { livePhotoType, playableAttachmentKind } from "../attachment_http.mjs";
import { TimelineAccessLost } from "../timeline_page.mjs";
import { backgroundPhoto, backgroundPreview, encodePreview, BACKFILL_MAX_BYTES, BACKFILL_MAX_ITEMS } from "./prepared_preview.mjs";
import { THUMBNAIL_JPEG_BYTES } from "../hpke_vault.mjs";

// Native controls play a verified local copy. No download link or remote player is needed.
export function candidateMedia(root, text, accessLost) {
  const body = root.querySelector("#vault-media-body");
  const status = root.querySelector("#vault-media-status");
  let operation, url, poster, loadingURL, player;
  // Prepared previews come first. The legacy fallback is confined to one
  // small visible ordinary photo at a time; large media use explicit opens.
  const thumbnails = new Map(), previewURLs = new Map(), previewTargets = new Map();
  const loaders = new Map(), visible = new Set(), prefetch = new Map(), missing = new Set(), attempted = new Set();
  const legacy = new Map(), confirmedMissing = new Set(), backfilled = new Set(), writes = new Map();
  let thumbnailBytes = 0, hidden = false, epoch = 0, backfillTimer, backfillJob, writeJob,
    backfillBytes = 0, backfillItems = 0;

  function stopPrefetch(preserve) {
    for (const controller of prefetch.values()) controller.abort();
    clearTimeout(backfillTimer);
    backfillTimer = undefined;
    if (backfillJob && backfillJob !== preserve) backfillJob.controller.abort();
  }

  function stopWrites() { writes.clear(); writeJob?.controller.abort(); }

  function pumpWrites() {
    if (hidden || writeJob || !writes.size) return;
    const [key, job] = writes.entries().next().value;
    writes.delete(key);
    if (job.epoch !== epoch) return pumpWrites();
    const controller = new AbortController();
    writeJob = { key, controller };
    Promise.resolve().then(() => job.persist(job.file, AbortSignal.any([controller.signal, AbortSignal.timeout(12000)])))
      .catch(error => { if (!controller.signal.aborted && error instanceof TimelineAccessLost) accessLost(); })
      .finally(() => { writeJob = undefined; pumpWrites(); });
  }

  function persistPreview(key, file, persist) {
    if (hidden || !persist || file.type !== "image/jpeg" || file.size > THUMBNAIL_JPEG_BYTES || writes.has(key) || writeJob?.key === key) return;
    if (writes.size >= 4) return;
    writes.set(key, { file, persist, epoch });
    pumpWrites();
  }

  function scheduleBackfill() {
    if (hidden || operation || prefetch.size || backfillJob || backfillTimer || backfillItems >= BACKFILL_MAX_ITEMS) return;
    const node = [...visible].find(candidate => {
      const key = previewTargets.get(candidate), plan = legacy.get(candidate);
      return candidate.isConnected && key && plan && confirmedMissing.has(key) && !backfilled.has(key) &&
        !thumbnails.has(key) && backfillBytes + plan.size <= BACKFILL_MAX_BYTES;
    });
    if (!node) return;
    // Do not fetch a source just because a card appeared during fast scrolling.
    backfillTimer = setTimeout(() => {
      backfillTimer = undefined;
      const key = previewTargets.get(node), plan = legacy.get(node);
      if (hidden || operation || prefetch.size || !visible.has(node) || !node.isConnected || !key || !plan ||
        backfilled.has(key) || thumbnails.has(key)) return pump();
      const controller = new AbortController();
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(25000)]);
      const job = { node, key, controller, promoted: false, epoch, file: Promise.resolve().then(() => plan.load(signal)) };
      backfillJob = job;
      backfilled.add(key);
      backfillItems++;
      backfillBytes += plan.size;
      (async () => {
        try {
          const original = await job.file;
          if (job.promoted || controller.signal.aborted || job.epoch !== epoch) return;
          const file = await backgroundPreview(original, signal);
          if (file && !job.promoted && !signal.aborted && job.epoch === epoch && visible.has(node)) {
            cachePreview(key, file);
            persistPreview(key, file, plan.persist);
          }
        } catch (error) {
          if (!controller.signal.aborted && error instanceof TimelineAccessLost) accessLost();
        } finally { if (backfillJob === job) backfillJob = undefined; pump(); }
      })();
    }, 1000);
  }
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
          else { missing.add(key); if (file === null) confirmedMissing.add(key); }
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
    scheduleBackfill();
  }
  const observer = new IntersectionObserver(entries => {
    for (const { target, isIntersecting } of entries) {
      if (isIntersecting && target.isConnected) visible.add(target);
      else {
        visible.delete(target); attempted.delete(target); prefetch.get(target)?.abort();
        if (backfillJob?.node === target && !backfillJob.promoted) backfillJob.controller.abort();
      }
    }
    pump();
  });

  function dropPreviewURL(node) {
    const item = previewURLs.get(node);
    if (!item) return;
    item.image.remove();
    node.classList.remove("has-preview");
    URL.revokeObjectURL(item.url);
    previewURLs.delete(node);
  }

  function detachPreview(node) {
    previewTargets.delete(node);
    loaders.delete(node);
    legacy.delete(node);
    visible.delete(node);
    attempted.delete(node);
    observer.unobserve(node);
    prefetch.get(node)?.abort();
    if (backfillJob?.node === node && !backfillJob.promoted) backfillJob.controller.abort();
    dropPreviewURL(node);
  }

  function clearPreviews() {
    epoch++;
    stopWrites();
    for (const node of previewURLs.keys()) dropPreviewURL(node);
    previewTargets.clear();
    loaders.clear();
    legacy.clear();
    confirmedMissing.clear();
    backfilled.clear();
    backfillItems = backfillBytes = 0;
    visible.clear();
    attempted.clear();
    observer.disconnect();
    stopPrefetch();
    missing.clear();
    thumbnails.clear();
    thumbnailBytes = 0;
  }

  function showPreview(node, key, load, plan) {
    previewTargets.set(node, key);
    if (plan && backgroundPhoto(plan.mime, plan.size)) legacy.set(node, plan);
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
    previewURLs.set(node, { image, url, file, key });
    image.addEventListener("load", () => {
      if (previewURLs.get(node)?.image === image) node.classList.add("has-preview");
    }, { once: true });
    image.addEventListener("error", () => {
      if (previewURLs.get(node)?.image === image) dropPreviewURL(node);
    }, { once: true });
    image.src = url;
    node.append(image);
  }

  function cachePreview(key, file) {
    if (!(file instanceof Blob) || file.size > 80 * 1024 || thumbnails.has(key)) return;
    thumbnails.set(key, file);
    missing.delete(key);
    confirmedMissing.delete(key);
    thumbnailBytes += file.size;
    while (thumbnailBytes > 4 * 1024 * 1024 || thumbnails.size > 64) {
      const oldest = thumbnails.keys().next().value;
      thumbnailBytes -= thumbnails.get(oldest).size;
      thumbnails.delete(oldest);
      for (const [node, item] of previewURLs) if (item.key === oldest) dropPreviewURL(node);
    }
    for (const [node, selected] of previewTargets) if (selected === key && node.isConnected) showPreview(node, key);
  }

  async function retain(key, element, pending, persist) {
    if (!key || pending.signal.aborted || thumbnails.has(key)) return;
    const generation = epoch;
    try {
      const file = await encodePreview(element);
      // Closing the player is allowed; closing/locking the archive or moving
      // to background cancels the scoped preview before it can be retained.
      if (!file || generation !== epoch || hidden) return;
      cachePreview(key, file);
      persistPreview(key, file, persist);
    } catch { /* An unsupported image/decoder does not break the player. */ }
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
    if (loadingURL) URL.revokeObjectURL(loadingURL);
    loadingURL = poster = url = undefined;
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

  async function open(load, filename, inline, previewKey, persist, attachmentKind) {
    reset();
    if (inline && root.open) root.close();
    if (inline) inline.append(status, body);
    else if (!root.open) root.showModal();
    const pending = new AbortController();
    operation = pending;
    // If the user opens a photo already being fetched for a legacy preview,
    // promote that exact source request instead of downloading it twice.
    const promoted = backfillJob && backfillJob.key === previewKey && !backfillJob.controller.signal.aborted ? backfillJob : undefined;
    if (promoted) {
      promoted.promoted = true;
      pending.signal.addEventListener("abort", () => promoted.controller.abort(), { once: true });
    }
    stopPrefetch(promoted);
    status.textContent = text("MEDIA_OPENING");
    // Only the already-authorized in-memory still is reused. An unopened
    // original is not fetched merely to populate the player or gallery.
    let loadingImage;
    function loadingStill(source, rendered) {
      loadingImage?.remove();
      loadingImage = document.createElement("img");
      loadingImage.className = "archive-media-loading-still";
      loadingImage.alt = "";
      if (rendered) loadingImage.addEventListener("load", rendered, { signal: pending.signal, once: true });
      loadingImage.src = source;
      body.prepend(loadingImage);
      body.classList.add("archive-media-waiting");
      return loadingImage;
    }
    const cached = previewKey && thumbnails.get(previewKey);
    if (cached) {
      loadingURL = URL.createObjectURL(cached);
      loadingStill(loadingURL);
    }
    if (["video", "live_photo", "video_note", "animation"].includes(attachmentKind)) {
      body.classList.add("archive-media-video");
      if (attachmentKind === "video_note") body.classList.add("archive-media-circle");
    }
    try {
      let file = await (promoted ? promoted.file : load(pending.signal));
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
        // The entire verified blob is already local. Decode its first frame
        // before showing native controls; metadata alone can paint a blank.
        element.preload = "auto";
      }
      if (element instanceof HTMLImageElement) element.alt = filename;
      element.setAttribute("aria-label", filename || text("MEDIA"));
      element.addEventListener("error", () => {
        if (operation === pending) status.textContent = text("MEDIA_FAILED");
      }, { signal: pending.signal, once: true });
      const livePhoto = file.type === livePhotoType;
      if (livePhoto) {
        const header = new DataView(await file.slice(0, 8).arrayBuffer());
        if (operation !== pending) return;
        const split = 8 + header.getUint32(4);
        if (header.getUint32(0) !== 0x54444c31 || split <= 8 || split >= file.size) throw new Error();
        poster = URL.createObjectURL(file.slice(8, split, "image/jpeg"));
        element.poster = poster;
        loadingStill(poster, previewKey ? event => retain(previewKey, event.currentTarget, pending, persist) : undefined);
        file = file.slice(split, file.size, "video/mp4");
      }
      if (previewKey && !livePhoto && (kind === "image" || kind === "video")) {
        element.addEventListener(kind === "image" ? "load" : "loadeddata", () => retain(previewKey, element, pending, persist),
          { signal: pending.signal, once: true });
      }
      url = URL.createObjectURL(file);
      player = element;
      body.classList.add("archive-media-" + kind);
      if (kind === "image" || kind === "video") {
        body.classList.add("archive-media-waiting");
        const ready = () => {
          if (operation !== pending) return;
          body.classList.remove("archive-media-waiting");
          loadingImage?.remove();
          if (loadingURL) URL.revokeObjectURL(loadingURL);
          loadingURL = undefined;
          status.textContent = "";
        };
        element.addEventListener(kind === "image" ? "load" : "loadeddata", ready,
          { signal: pending.signal, once: true });
        if (kind === "video") element.addEventListener("canplay", ready,
          { signal: pending.signal, once: true });
      } else {
        loadingImage?.remove();
        body.classList.remove("archive-media-waiting");
        status.textContent = "";
      }
      body.append(element);
      element.src = url;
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
        retry.onclick = () => open(load, filename, inline, previewKey, persist, attachmentKind);
        status.append(" ", retry);
      }
    }
  }

  return { open, close, showPreview, detachPreview, clearPreviews,
    pause() { hidden = true; stopPrefetch(); stopWrites(); if (player instanceof HTMLMediaElement) player.pause(); },
    resumePreviews() { hidden = false; pump(); pumpWrites(); },
  };
}
