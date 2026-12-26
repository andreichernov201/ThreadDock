import { openPrivateAttachment, playableAttachmentKind } from "../attachment_http.mjs";
import { createPairedVaultSession } from "../paired_session.mjs";
import { MAX_RECOVERY_FILE_BYTES } from "../recovery_file.mjs";
import { VaultHTTPError } from "../vault_http.mjs";
import { archiveLogin, telegramLaunch, unlockArchive } from "./candidate_launch.mjs";
import { candidateMedia } from "./candidate_media.mjs";
import { candidateText } from "./candidate_text.mjs";
import { timelinePanel } from "./timeline.mjs";

function mountCandidate(root) {
  const elements = new Map(Array.from(root.querySelectorAll("[id]"), (node) => [node.id, node]));
  const el = (id) => elements.get(id);
  const fields = ["vault-pin", "vault-backup", "vault-code"];
  const launch = telegramLaunch();
  let locale = (globalThis.navigator.language || "").startsWith("ru") ? "ru" : "en";
  let login, vault, operation, recoveryURL, expiry;
  let pin = false, ended = false, renderedScope;
  const text = (key) => candidateText(locale, key);
  const media = candidateMedia(el("vault-media"), text, accessLost);
  const timeline = timelinePanel(el("timeline"), accessLost, { media, locale: () => locale, lock: lockArchive });

  function translate() {
    document.documentElement.lang = locale;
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
    el("vault-scope-chats").replaceChildren(...(state?.scope?.chat_ids || []).map((id) => {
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
    el("vault-signout").hidden = !available;
    el("vault-settings").hidden = !available || pin || phase !== "ready";
    el("vault-retention").hidden = el("vault-retention-label").hidden = Boolean(state?.capture);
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
    const pending = operation;
    operation = undefined;
    pending?.abort();
    vault?.closeView();
    timeline.hide();
    media.close();
    clearCopy();
    for (const id of fields) el(id).value = "";
    el("vault-scope-confirm").checked = false;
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
        report("failed", failure);
      }
    } finally {
      if (operation === pending) operation = undefined;
      render();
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
        empty: ["empty", "KEY_SETUP"],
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
    () => run(async (signal) => enrollment(await vault.enroll(approvedScope()), signal), "COPY_FAILED"),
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

  el("vault-capture").addEventListener("click", () =>
    run(async (signal) => {
      const enabled = !vault.status().capture;
      const state = await vault.changeCapture(enabled, Number(el("vault-retention").value), approvedScope());
      signal.throwIfAborted();
      report(state.capture ? "capture-on" : "capture-paused", state.capture ? "CAPTURING" : "PAUSED");
    }, "CAPTURE_FAILED"));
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

  function backgrounded() {
    if (ended) return;
    if (!vault) {
      if (operation) accessLost();
      return;
    }
    const binding = ["locking", "signing_out"].includes(vault.status().phase);
    if (binding) return; // Local views were cleared before the transition.
    clearView();
    report("closed", "OPEN_DEVICE");
    render();
  }

  globalThis.addEventListener("pagehide", backgrounded);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) backgrounded();
  });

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
      vault = createPairedVaultSession({
        ...login,
        attachment: { open: openPrivateAttachment, accepts: playableAttachmentKind },
      });
      if (pin) report("pin", "PIN_NEEDED");
      else await openDevice(signal);
    });
  }
}

// The browser library stays inert on pages without the candidate app markup.
const root = globalThis.document?.querySelector("[data-private-vault-candidate]");
if (root) mountCandidate(root);
