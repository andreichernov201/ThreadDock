import { initialReadingMode, saveReadingMode } from "./account_settings.mjs";
import { mountHistoryTransfer } from "./archive_transfer.mjs";
import { accountArchive } from "./archive_ui.mjs";
import { mountPrivacy } from "./privacy.mjs";
import { mountPin } from "./account_pin.mjs";
import { startTelegram, telegramAccount } from "../account_keys.mjs";
import { openPrivateAttachment, playableAttachmentKind } from "../attachment_http.mjs";
import { createPairedVaultSession } from "../paired_session.mjs";
import { MAX_RECOVERY_FILE_BYTES } from "../recovery_file.mjs";
import { postVaultJSON, VaultHTTPError } from "../vault_http.mjs";
import { archiveLogin, telegramLaunch, unlockArchive } from "./candidate_launch.mjs";
import { candidateMedia } from "./candidate_media.mjs";
import { candidateText } from "./candidate_text.mjs";
import { timelinePanel } from "./timeline.mjs";
import { statsFreshness, sameErasure } from "../stats_cache.mjs";

function mountCandidate(root) {
  const elements = new Map(Array.from(root.querySelectorAll("[id]"), (node) => [node.id, node]));
  const el = (id) => elements.get(id);
  const fields = ["vault-pin", "vault-backup", "vault-code"];
  const launch = telegramLaunch();
  const account = root.hasAttribute("data-account");
  let locale = (globalThis.navigator.language || "").startsWith("ru") ? "ru" : "en";
  let login, vault, operation, recoveryURL, expiry;
  let confirmation, renderedScope, initialMode;
  let pin = false, ended = false, unavailable = false;
  const text = (key) => candidateText(locale, key);
  const media = candidateMedia(el("vault-media"), text, accessLost);
  const privacy = account ? mountPrivacy(el, {
    run, accessLost, login: () => login, state: () => vault.status(), locale: () => locale, end: accessLost, report,
    openSettings: () => timeline.openSettings?.(),
    purgeStats: async () => { await (await vault?.statisticsCache())?.clear(); },
    confirmOrdinary: () => vault.confirmOrdinary(), modeChanged: () => timeline.refresh(),
    preference(value) {
      run(async (signal) => {
        const session = login.session;
        const result = await postVaultJSON("/api/private-vault/v2/preferences", {
          session, signal, data: { protocol: "threaddock.account.preferences.v1", init_data: session.init_data, auto_lock: value },
        });
        signal.throwIfAborted();
        if (result?.ok !== true) throw new Error();
        if (login.hasPin && value < login.autoLock) {
          clearTimeout(pinTimer);
          pinTimer = setTimeout(lockArchive, Math.max(0, lockStarted + value * 1000 - Date.now()));
        }
        login.autoLock = value;
        report("ready", "READY");
      });
    },
  }) : null;
  const timelineOptions = { settings: privacy?.open, hasPin: () => login?.hasPin, exclude: privacy?.exclude, media,
    locale: () => locale, lock: lockArchive, eraseAttachment, checkFreshness: async (signal, retry = true) => {
      let fresh;
      for (let attempt = 0; attempt < (retry ? 3 : 1); attempt++) {
        signal?.throwIfAborted();
        fresh = await renew(false);
        if (fresh || !retry) break;
        const remaining = activityRetryUntil - Date.now();
        if (!(remaining > 0 && remaining <= 30000) || attempt === 2) break;
        await waitForActivity(remaining + 50, signal);
      }
      signal?.throwIfAborted();
      if (fresh && !fresh.authorized) {
        // A statistics refresh also learns about erasures. Clear the old
        // feed/player immediately, not on the next general activity ping.
        if (lastFreshness && !sameErasure(lastFreshness, fresh)) updateFreshness(fresh);
        else lastFreshness = fresh;
      }
      return fresh;
    }, cache: () => vault?.statisticsCache(),
  };
  const timeline = account
    ? accountArchive(root, el, accessLost, timelineOptions)
    : timelinePanel(el("timeline"), accessLost, timelineOptions);
  const historyTransfer = account ? mountHistoryTransfer(el("vault-history-transfer"), {
    locale: () => locale, accessLost, changed: () => timeline.refresh(),
  }) : null;

  let pinTimer, lockStarted, suspended, retryTimer, activity, lastFreshness;
  const reconnect = document.createElement("div");
  reconnect.className = "archive-reconnect";
  reconnect.setAttribute("role", "status");
  document.body.append(reconnect);
  let lastPing = 0, activityRetryUntil = 0;
  let pendingRenew;
  const localPinExpired = () => Boolean(login?.hasPin && lockStarted && Date.now() >= lockStarted + login.autoLock * 1000);
  function updateFreshness(fresh) {
    const revoked = lastFreshness && (!fresh || !sameErasure(lastFreshness, fresh));
    lastFreshness = fresh;
    if (revoked && timeline.hasLoadedRecords?.() !== false) timeline.refresh?.();
    timeline.setFreshness?.(fresh);
  }
  function cancelGrace() {
    clearTimeout(retryTimer);
    suspended = undefined;
    document.documentElement.classList.remove("archive-suspended", "archive-reconnecting");
    media.resumePreviews();
  }

  function waitForActivity(milliseconds, signal) {
    return new Promise((resolve, reject) => {
      signal?.throwIfAborted();
      const abort = () => { clearTimeout(timer); reject(signal.reason); };
      const timer = setTimeout(() => { signal?.removeEventListener("abort", abort); resolve(); }, milliseconds);
      signal?.addEventListener("abort", abort, { once: true });
    });
  }
  function renew(activeUse = true) {
    if (!account || !login || ended || pin || localPinExpired() || Date.now() < activityRetryUntil) return Promise.resolve(null);
    if (pendingRenew) return pendingRenew;
    const pending = new AbortController();
    activity = pending;
    const session = login.session;
    lastPing = Date.now();
    pendingRenew = (async () => {
      try {
        const result = await postVaultJSON("/api/private-vault/v2/activity", {
          session, signal: AbortSignal.any([pending.signal, AbortSignal.timeout(8000)]),
          data: { protocol: "threaddock.account.activity.v1", init_data: session.init_data },
        });
        if (pending.signal.aborted || ended || !Number.isSafeInteger(result.expires)) return null;
        activityRetryUntil = 0;
        launch.expires = result.expires * 1000;
        if (launch.expires <= Date.now()) return null;
        clearTimeout(expiry);
        expiry = setTimeout(accessLost, launch.expires - Date.now());
        if (activeUse && login.hasPin && !document.hidden) scheduleLock();
        return statsFreshness(result) ?? { authorized: true };
      } catch (error) {
        if (!pending.signal.aborted && error instanceof VaultHTTPError) {
          if (error.status === 429) activityRetryUntil = Date.now() + (error.retryAfter ?? 8) * 1000;
          else if (error.status === 423 && login?.hasPin) lockArchive();
          else if ([401, 403, 423].includes(error.status)) accessLost();
        }
        return null;
      } finally {
        if (activity === pending) {
          activity = undefined;
          pendingRenew = undefined;
        }
      }
    })();
    return pendingRenew;
  }

  async function interacted(event) {
    if (event.type === "timeupdate" && event.target.paused) return;
    if (!event.isTrusted || !account || !login || pin || operation || ended || document.hidden ||
      suspended || activity || vault?.status().phase !== "ready") return;
    if (localPinExpired()) return lockArchive();
    if (Date.now() - lastPing >= Math.min(30000, login.autoLock * 400)) {
      const fresh = await renew();
      if (fresh && !ended && !suspended) updateFreshness(fresh.authorized ? null : fresh);
    }
  }
  for (const name of ["pointerdown", "keydown", "wheel", "touchmove", "timeupdate"]) {
    document.addEventListener(name, interacted, { passive: true, capture: true });
  }

  function scheduleLock() {
    lockStarted = Date.now();
    clearTimeout(pinTimer);
    if (account && login.hasPin) pinTimer = setTimeout(lockArchive, login.autoLock * 1000);
  }
  const pinPanel = account ? mountPin(privacy.pin, {
    run, login: () => login,
    changed(hasPin) {
      login.hasPin = hasPin;
      timeline.updateLock();
      vault.invalidateProof();
      scheduleLock();
      report("ready", "READY");
    },
  }) : null;

  function translate() {
    document.documentElement.lang = locale;
    if (account) document.title = root.querySelector("h1").textContent = locale === "ru" ? "Архив" : "Archive";
    for (const node of root.querySelectorAll("[data-copy]")) node.textContent = text(node.dataset.copy);
    for (const node of root.querySelectorAll("[data-label]")) node.setAttribute("aria-label", text(node.dataset.label));
  }

  function report(result, key) {
    const status = el("vault-status");
    status.dataset.result = result;
    status.textContent = text(key);
  }

  function render() {
    const state = vault?.status();
    timeline.updateState?.(state);
    const phase = state?.phase;
    const available = Boolean(vault && !ended);
    const busy = Boolean(operation);
    const review = Boolean(state?.reviewRequired && available && !pin && ["empty", "ready"].includes(phase) && !state?.capture);
    const identity = review ? `${phase}:${state.scope?.scope_digest || ""}` : undefined;
    if (identity !== renderedScope) {
      el("vault-scope-confirm").checked = false;
      renderedScope = identity;
    }
    el("vault-scope").hidden = !review;
    el("vault-scope-unavailable").hidden = Boolean(state?.scope);
    el("vault-scope-confirm").disabled = busy || !state?.scope;
    el("vault-scope-chats").replaceChildren(...(review && state.scope?.chat_ids || []).map((id) => {
      const li = document.createElement("li");
      li.textContent = String(id);
      return li;
    }));
    const scopeReady = !state?.reviewRequired || Boolean(state.scope && el("vault-scope-confirm").checked);
    el("vault-access").hidden = !available;
    el("vault-open").hidden = !available || pin || !["closed", "device_locked", "pending"].includes(phase);
    el("vault-unlock").hidden = !available || !pin;
    el("vault-create").hidden = !available || pin || phase !== "empty";
    el("vault-restore").hidden = !available || pin || phase !== "recover";
    el("vault-signout").hidden = account || !available;
    el("vault-access").hidden ||= account && phase === "ready" && !pin;
    if (account) {
      el("vault-create").textContent = text("START_CAPTURE");
      el("vault-restore").hidden = true;
      const options = el("vault-options");
      const setup = phase === "empty" && !pin;
      if (setup && !options.children.length) {
        initialMode = initialReadingMode(locale);
        options.append(el("vault-retention-label"), el("vault-retention"), initialMode.label, initialMode.select, initialMode.note);
      } else if (!setup && options.children.length) {
        privacy.retention.append(el("vault-retention-label"), el("vault-retention"));
        options.replaceChildren();
        initialMode = undefined;
      }
      if (initialMode) initialMode.select.disabled = busy;
      el("vault-retention").disabled = busy;
      el("vault-capture").setAttribute("aria-checked", String(Boolean(state?.capture)));
      el("vault-settings").dataset.active = state?.capture ? "yes" : "no";
      el("vault-access").querySelector("h2").hidden = setup;
      if (state?.capture) el("vault-retention").value = String(state.retention);
    }
    el("vault-erase").hidden = !account || !available || pin || phase !== "ready";
    el("vault-erase").disabled = busy;
    if (phase !== "closed") unavailable = false;
    privacy?.render(available && !pin ? (unavailable ? "unavailable" : phase) : null, busy);
    pinPanel?.render(available && !pin && phase === "ready", busy);
    el("vault-settings").hidden = !available || pin || phase !== "ready";
    el("vault-retention").hidden = el("vault-retention-label").hidden = Boolean(state?.capture && (!account || state.reviewRequired));
    el("vault-capture-status").textContent = text(state?.capture ? state.captureApproved ? "CAPTURING" : "SCOPE_PAUSED" : "PAUSED");
    el("vault-capture").textContent = text(state?.capture ? "PAUSE" : "ENABLE");
    el("vault-copy-saved").hidden = phase !== "backup_required";
    el("vault-copy-hide").disabled = busy || phase === "backup_required";
    for (const id of ["vault-open", "vault-create", "vault-signout", "vault-capture", "vault-copy-saved"]) {
      el(id).disabled = busy;
    }
    el("vault-create").disabled ||= !scopeReady;
    el("vault-capture").disabled ||= !state?.capture && !scopeReady;
    for (const id of ["vault-unlock", "vault-restore"]) {
      el(id).querySelector('button[type="submit"]').disabled = busy;
    }
  }

  function clearCopy() {
    if (recoveryURL) URL.revokeObjectURL(recoveryURL);
    recoveryURL = undefined;
    el("vault-copy").hidden = true;
    el("vault-save").removeAttribute("href");
    el("vault-recovery-code").textContent = "";
  }

  function showCopy(recovery) {
    clearCopy();
    recoveryURL = URL.createObjectURL(new Blob([recovery.backup], { type: "application/octet-stream" }));
    el("vault-save").href = recoveryURL;
    el("vault-recovery-code").textContent = recovery.code;
    el("vault-copy").hidden = false;
  }

  function clearView() {
    activity?.abort();
    activity = pendingRenew = undefined;
    activityRetryUntil = 0;
    lastFreshness = undefined;
    cancelGrace();
    historyTransfer?.cancel();
    privacy?.clear();
    pinPanel?.clear();
    clearTimeout(pinTimer);
    const pending = operation;
    operation = undefined;
    pending?.abort();
    confirmation = undefined;
    el("vault-confirm").close();
    vault?.closeView();
    timeline.hide();
    media.close();
    clearCopy();
    for (const id of fields) el(id).value = "";
    el("vault-scope-confirm").checked = false;
    el("vault-scope-chats").replaceChildren();
    renderedScope = undefined;
  }

  function accessLost() {
    clearView();
    clearTimeout(expiry);
    ended = true;
    login = vault = undefined;
    report("entry", "FROM_TELEGRAM");
    render();
  }

  async function run(action, failure = "FAILED") {
    if (operation || ended) return;
    const pending = new AbortController();
    operation = pending;
    const { signal } = pending;
    render();
    report("working", "WORKING");
    try {
      await action(signal);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof VaultHTTPError && error.status === 401) {
        accessLost();
      } else if (error instanceof VaultHTTPError && error.status === 423) {
        clearView();
        pin = true;
        report("pin", "PIN_NEEDED");
      } else if (error instanceof VaultHTTPError && error.status === 429) {
        report("waiting", "WAIT_AND_RETRY");
      } else {
        unavailable = Boolean(vault?.status().recipients && vault.status().phase === "closed");
        report("failed", failure);
      }
    } finally {
      if (operation === pending) operation = undefined;
      render();
      if (suspended && !document.hidden) foregrounded();
    }
  }

  async function showTimeline(signal) {
    const view = await vault.timeline();
    if (signal.aborted) {
      view?.lock();
      signal.throwIfAborted();
    }
    if (!view) throw new Error();
    timeline.show(view);
    historyTransfer?.open(login.session);
    if (account) {
      const fresh = await renew(false);
      signal.throwIfAborted();
      if (fresh) updateFreshness(fresh.authorized ? null : fresh);
    }
  }

  async function openDevice(signal, interactive = false) {
    clearCopy();
    const state = await vault.open({ interactive });
    signal.throwIfAborted();
    if (state.phase === "ready") {
      await showTimeline(signal);
      report("ready", state.remembered ? "READY" : "DEVICE_ONLY");
    } else {
      const mode = {
        empty: ["empty", account ? "ACCOUNT_SETUP" : "KEY_SETUP"],
        recover: ["recover", "KEY_RESTORE"],
        device_locked: ["device-locked", "OPEN_DEVICE"],
      }[state.phase];
      if (!mode) throw new Error();
      report(...mode);
    }
  }

  function lockArchive() {
    if (!vault) return;
    clearView();
    run(async (signal) => {
      const result = await vault.lock();
      signal.throwIfAborted();
      pin = login.hasPin;
      const key = result.device
        ? result.server ? "CLOSED" : "SERVER_LOCK_FAILED"
        : result.server
        ? "LOCAL_LOCK_FAILED"
        : "LOCK_FAILED";
      report(result.device && result.server ? "locked" : "lock-incomplete", key);
    });
  }

  el("vault-open").addEventListener("click", () => run((signal) => openDevice(signal, true)));
  el("vault-unlock").addEventListener("submit", (event) => {
    event.preventDefault();
    run(async (signal) => {
      const field = el("vault-pin");
      const value = field.value;
      field.value = "";
      await unlockArchive(login.session, value, signal);
      signal.throwIfAborted();
      pin = false;
      scheduleLock();
      await openDevice(signal, true);
    }, "PIN_FAILED");
  });

  async function enrollment(result, signal) {
    signal.throwIfAborted();
    if (result.expired) {
      clearCopy();
      report("empty", "BACKUP_EXPIRED");
    } else if (result.phase === "ready") {
      if (result.recovery) showCopy(result.recovery);
      await showTimeline(signal);
      report("ready", result.remembered ? "BACKUP_READY" : "DEVICE_ONLY");
    } else {
      if (result.recovery) showCopy(result.recovery);
      report(
        result.phase === "backup_required" ? "backup-required" : "pending",
        result.phase === "backup_required" ? "BACKUP_REQUIRED" : "PENDING",
      );
    }
  }

  el("vault-scope-confirm").addEventListener("change", render);
  const approvedScope = () => el("vault-scope-confirm").checked ? vault.status().scope?.scope_digest : undefined;
  el("vault-create").addEventListener(
    "click",
    () => run(async (signal) => {
      const scope = approvedScope();
      const ordinary = initialMode?.select.value === "ordinary";
      const result = await vault.enroll(scope);
      signal.throwIfAborted();
      if (!account) return enrollment(result, signal);
      if (result.phase !== "ready") {
        report("pending", "ACCOUNT_RETRY");
        return;
      }
      await vault.changeCapture(true, Number(el("vault-retention").value), scope);
      signal.throwIfAborted();
      try {
        await saveReadingMode(login.session, ordinary, () => vault.confirmOrdinary(), signal);
      } catch (error) {
        signal.throwIfAborted();
        if (error instanceof VaultHTTPError && [401, 403, 423].includes(error.status)) throw error;
        await showTimeline(signal);
        timeline.openSettings();
        report("failed", "MODE_UNCONFIRMED");
        return;
      }
      signal.throwIfAborted();
      await showTimeline(signal);
      report("ready", "READY");
    }, account ? "ACCOUNT_FAILED" : "COPY_FAILED"),
  );
  el("vault-copy-saved").addEventListener(
    "click",
    () => run(async (signal) => enrollment(await vault.confirmSavedCopy(), signal), "COPY_FAILED"),
  );
  el("vault-copy-hide").addEventListener("click", clearCopy);
  el("vault-restore").addEventListener("submit", (event) => {
    event.preventDefault();
    run(async (signal) => {
      const file = el("vault-backup").files[0];
      const code = el("vault-code").value;
      el("vault-backup").value = el("vault-code").value = "";
      if (!file || file.size > MAX_RECOVERY_FILE_BYTES) throw new Error();
      const backup = new Uint8Array(await file.arrayBuffer());
      try {
        signal.throwIfAborted();
        const state = await vault.restore({ backup, code });
        signal.throwIfAborted();
        await showTimeline(signal);
        report("ready", state.remembered ? "READY" : "DEVICE_ONLY");
      } finally {
        backup.fill(0);
      }
    }, "RESTORE_FAILED");
  });

  if (account) el("vault-retention").addEventListener("change", (event) => {
    const next = Number(event.target.value);
    if (!vault?.status().capture) return;
    run(async (signal) => {
      await vault.changeCapture(true, next);
      signal.throwIfAborted();
      report("capture-on", "CAPTURING");
    }, "CAPTURE_FAILED");
  });

  el("vault-capture").addEventListener("click", () =>
    run(async (signal) => {
      const enabled = !vault.status().capture;
      const state = await vault.changeCapture(enabled, Number(el("vault-retention").value), approvedScope());
      signal.throwIfAborted();
      report(state.capture ? "capture-on" : "capture-paused", state.capture ? "CAPTURING" : "PAUSED");
    }, "CAPTURE_FAILED"));
  async function eraseAttachment({ attachmentId, removeEmpty }, signal) {
    if (!vault || vault.status().phase !== "ready") throw new Error();
    const session = login.session, { context, consent } = vault.status();
    const action = "erase-selected-attachment";
    function send(step, fields) {
      return postVaultJSON("/api/private-vault/v2/erase-attachment/" + step, {
        session, signal, data: { protocol: "threaddock.private-vault.erase-attachment.v1", init_data: session.init_data, ...fields },
      });
    }
    try {
      const plan = await send("prepare", { vault_id: context.vault_id, key_epoch: context.key_epoch,
        consent_epoch: consent, attachment_id: attachmentId, remove_empty_record: removeEmpty });
      signal.throwIfAborted();
      if (plan.action !== action || typeof plan.confirmation !== "string" ||
        plan.attachments !== 1 || ![0, 1].includes(plan.records) || (!removeEmpty && plan.records)) throw new Error();
      const result = await send("confirm", { confirmation: plan.confirmation, action });
      signal.throwIfAborted();
      if (result.protocol !== "threaddock.private-vault.erase-attachment.v1" || result.state !== "requested" ||
        typeof result.operation_id !== "string") throw new Error();
      const store = await vault.statisticsCache();
      await store?.clear();
      lastFreshness = undefined;
    } catch (error) {
      if (error instanceof VaultHTTPError && [401, 423].includes(error.status)) accessLost();
      throw error;
    }
  }

  function eraseRequest(step, fields, signal) {
    const session = login.session;
    return postVaultJSON("/api/private-vault/v2/clear-entire-vault/" + step, {
      session, signal, data: {
        protocol: "threaddock.private-vault.clear-entire-vault.v1", init_data: session.init_data, ...fields,
      },
    });
  }

  el("vault-erase").addEventListener("click", () => run(async (signal) => {
    const { context, consent } = vault.status();
    const plan = await eraseRequest("prepare", {
      vault_id: context.vault_id, key_epoch: context.key_epoch, consent_epoch: consent,
    }, signal);
    signal.throwIfAborted();
    if (plan.action !== "erase-all-saved-data-and-pause" || plan.vault_id !== context.vault_id ||
        plan.key_epoch !== context.key_epoch || plan.consent_epoch !== consent) throw new Error();
    confirmation = { action: plan.action, confirmation: plan.confirmation };
    report("ready", "READY");
    el("vault-confirm").showModal();
  }, "ERASE_FAILED"));
  el("vault-cancel").addEventListener("click", () => el("vault-confirm").close());
  el("vault-confirm").addEventListener("close", () => { confirmation = undefined; });
  el("vault-approve").addEventListener("click", () => run(async (signal) => {
    const plan = confirmation;
    el("vault-confirm").close();
    if (!plan) throw new Error();
    timeline.hide();
    historyTransfer?.cancel();
    media.close();
    await eraseRequest("confirm", plan, signal);
    await (await vault.statisticsCache())?.clear();
    signal.throwIfAborted();
    await openDevice(signal, true);
    report("erased", "ERASED");
  }, "ERASE_FAILED"));

  el("vault-signout").addEventListener("click", () => {
    if (!vault || operation) return;
    clearView();
    run(async (signal) => {
      const result = await vault.logout();
      signal.throwIfAborted();
      ended = true;
      login = vault = undefined;
      clearTimeout(expiry);
      report(
        result.device && result.server ? "signed-out" : "logout-incomplete",
        !result.device ? "FORGET_FAILED" : !result.server ? "LOGOUT_FAILED" : "SIGNED_OUT",
      );
    });
  });

  // Keep the authorized in-memory view while a WebView is briefly hidden.
  // Conceal it until the server rechecks the session and erasure state. Do
  // not restart a pending irreversible operation or extend a PIN idle limit.
  async function foregrounded() {
    if (!suspended || suspended.checking || document.hidden || ended || operation) return;
    const state = suspended;
    if (!launch || Date.now() >= launch.expires) return accessLost();
    if (!login || pin || vault?.status().phase !== "ready") return cancelGrace();
    if (localPinExpired()) return lockArchive();
    state.checking = true;
    reconnect.textContent = text("RECONNECT");
    document.documentElement.classList.add("archive-reconnecting");
    const fresh = await renew(false);
    if (suspended !== state || ended) return;
    state.checking = false;
    if (localPinExpired()) return lockArchive();
    if (fresh && !document.hidden) {
      updateFreshness(fresh.authorized ? null : fresh);
      cancelGrace();
      return;
    }
    if (!document.hidden) retryTimer = setTimeout(foregrounded, Math.max(3000, Math.min(2 ** 31 - 1, activityRetryUntil - Date.now())));
  }

  function backgrounded() {
    if (ended) return;
    if (!vault) { if (operation) accessLost(); return; }
    if (["locking", "signing_out"].includes(vault.status().phase)) return;
    if (account && login?.hasPin && !pin) return lockArchive();
    clearView();
    report("closed", "OPEN_DEVICE");
    render();
  }

  function conceal() {
    if (suspended || ended) return;
    if (!account) return backgrounded();
    // Do not cancel enrollment, mode changes, or a request that has already
    // been submitted merely because the display went to sleep.
    if (!operation && (!login || pin || vault?.status().phase !== "ready" || !timeline.canResume())) return;
    document.documentElement.classList.add("archive-suspended");
    media.pause();
    suspended = { checking: false };
    clearTimeout(retryTimer);
  }
  globalThis.addEventListener("pagehide", event => event.persisted ? conceal() : backgrounded());
  globalThis.addEventListener("pageshow", foregrounded);
  globalThis.addEventListener("online", foregrounded);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) conceal();
    else foregrounded();
  });
  // No-PIN archives can remain open during extended reading without forcing
  // a new Telegram launch, provided the same server session is still valid.
  setInterval(async () => {
    if (!account || !login || pin || operation || ended || document.hidden || suspended || activity ||
      vault?.status().phase !== "ready") return;
    if (localPinExpired()) return lockArchive();
    if (login.hasPin || Date.now() - lastPing < 45000) return;
    const fresh = await renew(false);
    if (fresh && !ended && !suspended) updateFreshness(fresh.authorized ? null : fresh);
  }, 30000);

  translate();
  render();
  if (!launch) {
    accessLost();
  } else if (!globalThis.isSecureContext || !globalThis.crypto?.subtle) {
    report("unsupported", "UNSUPPORTED");
  } else {
    expiry = setTimeout(accessLost, launch.expires - Date.now());
    run(async (signal) => {
      login = await archiveLogin(launch.initData, signal);
      signal.throwIfAborted();
      locale = login.locale;
      translate();
      pin = login.locked;
      if (account) { startTelegram(); if (!pin) scheduleLock(); }
      vault = createPairedVaultSession({
        ...(account ? { account, device: telegramAccount(login.session) } : {}),
        ...login,
        attachment: { open: openPrivateAttachment, accepts: playableAttachmentKind },
      });
      if (pin) report("pin", "PIN_NEEDED");
      else await openDevice(signal);
    }, account ? "ACCOUNT_FAILED" : "FAILED");
  }
}

// The browser library stays inert on pages without the candidate app markup.
const root = globalThis.document?.querySelector("[data-private-vault-candidate]");
if (root) mountCandidate(root);
