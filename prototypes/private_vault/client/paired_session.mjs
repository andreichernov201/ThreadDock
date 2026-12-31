import { generateIdentity } from "age-encryption";
import { createDeviceKeyStore } from "./device_keys.mjs";
import { generateRecordKey } from "./hpke_vault.mjs";
import { pairedHttp } from "./paired_http.mjs";
import { openPairedChallenge } from "./paired_proof.mjs";
import { historySigner } from "./ordinary_history.mjs";
import { statisticsCache } from "./stats_cache.mjs";
import { openPrivateThumbnail, preparePrivateThumbnail } from "./attachment_http.mjs";
import { accountRecipients, recoveryRecipients } from "./private_keyset.mjs";
import { exportRecoveryBundle, importRecoveryBundle } from "./recovery_bundle.mjs";
import { openPrivateTimeline } from "./timeline.mjs";
import { timelineHttp, deltaHttp } from "./timeline_http.mjs";
import { isOpaqueId } from "./vault_format.mjs";
import { hasFields, publicKeyFingerprint, sameFields } from "./vault_wire.mjs";

const scopeFields = ["owner_id", "vault_id", "key_epoch"];
const roles = ["attachment", "record"];
const statusFields = [
  "context",
  "recipients",
  "consent_epoch",
  "capture_enabled",
  "retention_seconds",
];
const proofFields = ["challenge_id", ...scopeFields];
const unixSeconds = () => Math.floor(Date.now() / 1000);

function count(value, min = 0) {
  return Number.isSafeInteger(value) && value >= min;
}

function readVault(ownerId, reply) {
  const value = reply.vault;
  if (value === null) return null;
  if (!hasFields(value, statusFields)) {
    throw new Error("Invalid private vault state");
  }
  const {
    context,
    recipients,
    consent_epoch,
    capture_enabled,
    retention_seconds,
  } = value;
  if (
    !hasFields(context, scopeFields) || context.owner_id !== ownerId ||
    !isOpaqueId(context.vault_id) ||
    !count(context.key_epoch) || !count(consent_epoch) ||
    typeof capture_enabled !== "boolean" ||
    !(retention_seconds === null || count(retention_seconds, 1)) ||
    (recipients === null ? context.key_epoch !== 0 || capture_enabled : context.key_epoch === 0)
  ) {
    throw new Error("Invalid private vault state");
  }
  return {
    context: { ...context },
    recipients: recipients === null ? null : accountRecipients(recipients),
    consent_epoch,
    capture_enabled,
    retention_seconds,
  };
}

function requireKeyset(state, context, recipients) {
  if (
    !state || !sameFields(state.context, context, scopeFields) ||
    !sameFields(state.recipients, recipients, roles)
  ) {
    throw new Error("Private vault generation changed");
  }
}

export function createPairedVaultSession(
  { ownerId, session, device = createDeviceKeyStore(), account = false, attachment, now = unixSeconds },
) {
  if (!count(ownerId, 1)) throw new Error("Invalid private vault account");
  let credentials = { ...session };
  let api = pairedHttp(credentials);
  let state, keys, proof, viewer, active, unbound, closing, scope;
  let reviewRequired = false, captureApproved = false;
  let phase = "closed";
  let remembered = false, requireInteraction = false;

  function receive(reply) {
    reviewRequired = Object.hasOwn(reply, "scope");
    const value = reply.scope;
    if (reviewRequired && value !== null && (
      !hasFields(value, ["scope_digest", "chat_ids"]) ||
      !/^[0-9a-f]{64}$/.test(value.scope_digest) || !Array.isArray(value.chat_ids) ||
      !value.chat_ids.length || !value.chat_ids.every((id, i, all) => count(id, 1) && (i === 0 || all[i - 1] < id))
    )) throw new Error("Invalid private scope");
    if (reviewRequired && typeof reply.scope_capture_approved !== "boolean") throw new Error("Invalid private approval");
    scope = value ? { scope_digest: value.scope_digest, chat_ids: [...value.chat_ids] } : null;
    captureApproved = reviewRequired ? reply.scope_capture_approved : true;
    return readVault(ownerId, reply);
  }

  async function confirmScope(server, approved, purpose, epoch, retention, signal) {
    if (!reviewRequired) return;
    if (!scope || approved !== scope.scope_digest) throw new Error("Review the current private chat scope");
    const reply = await server.confirmScope({ ...scope, purpose, expected_epoch: epoch, retention_seconds: retention }, signal);
    if (reply.confirmed !== true) throw new Error("Private scope was not confirmed");
  }

  function status() {
    return {
      phase,
      remembered,
      context: state?.context ? { ...state.context } : null,
      recipients: state?.recipients ? { ...state.recipients } : null,
      consent: state?.consent_epoch,
      capture: state?.capture_enabled ?? false,
      retention: state?.retention_seconds ?? null,
      reviewRequired,
      scope: scope ? { ...scope, chat_ids: [...scope.chat_ids] } : null,
      captureApproved,
    };
  }

  function discard() {
    const operation = active;
    active = undefined;
    keys = proof = unbound = scope = undefined;
    captureApproved = false;
    viewer?.lock();
    viewer = undefined;
    if (!closing && phase !== "signed_out") phase = "closed";
    operation?.abort();
  }

  async function run(action) {
    if (!api || active || closing) {
      throw new Error("Private vault session is not ready");
    }
    const controller = new AbortController();
    active = controller;
    try {
      return await action(controller.signal);
    } finally {
      if (active === controller) active = undefined;
    }
  }

  async function confirm(owned, server, signal) {
    signal.throwIfAborted();
    const ref = owned.ref;
    const { proof: receipt } = await server.confirm(
      ref.challenge_id,
      ref.purpose,
      owned.answers,
      signal,
    );
    const epoch = ref.purpose === "enroll" ? ref.key_epoch + 1 : ref.key_epoch;
    if (
      !hasFields(receipt, proofFields) ||
      receipt.owner_id !== ref.owner_id ||
      receipt.vault_id !== ref.vault_id ||
      receipt.challenge_id !== ref.challenge_id ||
      receipt.key_epoch !== epoch
    ) {
      throw new Error("Private vault proof changed");
    }
    signal.throwIfAborted();
    return {
      ...receipt,
      expires: ref.expires_at,
      consent: ref.consent_epoch,
    };
  }

  async function recoverProof(candidate, vault, server, signal) {
    const wire = await server.recover(signal);
    const opened = await openPairedChallenge({
      keys: candidate,
      wire,
      expected: {
        ...vault.context,
        consent_epoch: vault.consent_epoch,
        purpose: "recover",
      },
      now: now(),
    });
    return confirm(opened, server, signal);
  }

  async function bindEnrollment(plan, server, signal) {
    try {
      const receipt = await confirm(plan.owned, server, signal);
      const current = receive(await server.status(signal));
      requireKeyset(current, plan.context, plan.recipients);
      signal.throwIfAborted();
      state = current;
      keys = plan.candidate;
      proof = receipt;
      remembered = plan.saved;
      phase = "ready";
    } catch {
      signal.throwIfAborted();
      // The server may have bound the keys even if the reply was lost.
      phase = "pending";
      remembered = plan.saved;
    }
    return { ...status(), recovery: plan.recovery };
  }

  async function closeSession(forget) {
    if (closing) throw new Error("Private vault session is closing");
    const server = api;
    discard();
    requireInteraction = true;
    phase = forget ? "signing_out" : "locking";
    if (forget) credentials = api = state = undefined;
    closing = Promise.allSettled([
      forget ? device.forget(ownerId) : device.setLocked(ownerId, true),
      forget ? server?.logout() : server?.lock(),
    ]);
    try {
      const [storage, reply] = await closing;
      return {
        device: storage.status === "fulfilled" &&
          storage.value === true,
        server: Boolean(server) && reply.status === "fulfilled",
      };
    } finally {
      closing = undefined;
      phase = forget ? "signed_out" : "closed";
    }
  }

  return Object.freeze({
    status,
    closeView: discard,
    invalidateProof() { proof = undefined; },

    open({ interactive = false } = {}) {
      if (closing) throw new Error("Private vault session is closing");
      discard();
      return run(async (signal) => {
        const current = receive(await api.status(signal));
        signal.throwIfAborted();
        state = current;
        remembered = false;
        if (!current?.recipients) {
          phase = "empty";
          return status();
        }
        if (requireInteraction && !interactive) {
          phase = "device_locked";
          return status();
        }
        const loaded = await device.load({
          context: current.context,
          recipients: current.recipients,
          allowLocked: interactive,
          signal,
        });
        signal.throwIfAborted();
        if (loaded.status === "ready") {
          remembered = !interactive ||
            await device.setLocked(ownerId, false, signal);
          signal.throwIfAborted();
          keys = loaded.keys;
          requireInteraction = false;
          phase = "ready";
        } else {
          phase = loaded.status === "locked" ? "device_locked" : "recover";
        }
        return status();
      });
    },

    enroll(approvedScope) {
      if (phase !== "empty") {
        throw new Error("Private vault already has keys");
      }
      return run(async (signal) => {
        const server = api;
        const old = state;
        const [attachmentIdentity, recordKeyPair] = await Promise.all([
          generateIdentity(),
          generateRecordKey(),
        ]);
        const candidate = { attachmentIdentity, recordKeyPair };
        const recipients = await recoveryRecipients(candidate);
        signal.throwIfAborted();
        await confirmScope(server, approvedScope, "enrollment", null, null, signal);
        const wire = await server.enroll(recipients, signal);
        const expected = {
          owner_id: ownerId,
          key_epoch: 0,
          consent_epoch: old?.consent_epoch ?? 0,
          purpose: "enroll",
          ...(old ? { vault_id: old.context.vault_id } : {}),
        };
        const owned = await openPairedChallenge({
          keys: candidate,
          wire,
          expected,
          now: now(),
        });
        const context = {
          owner_id: ownerId,
          vault_id: owned.ref.vault_id,
          key_epoch: owned.ref.key_epoch + 1,
        };
        const recovery = account ? null : await exportRecoveryBundle({
          keys: candidate,
          context,
        });
        signal.throwIfAborted();
        const saved = await device.save({
          context,
          recipients,
          keys: candidate,
          signal,
        });
        signal.throwIfAborted();
        const plan = {
          owned,
          context,
          recipients,
          recovery,
          candidate,
          saved,
        };
        if (account && !saved) throw new Error("Telegram storage unavailable");
        if (saved) return bindEnrollment(plan, server, signal);
        // Binding is irreversible for this key generation. If the device
        // cannot keep its keys, wait for the owner to keep the recovery copy.
        unbound = plan;
        phase = "backup_required";
        return { ...status(), recovery };
      });
    },

    confirmSavedCopy() {
      if (phase !== "backup_required" || !unbound) {
        throw new Error("No private vault backup awaits confirmation");
      }
      return run((signal) => {
        const plan = unbound;
        unbound = undefined;
        if (plan.owned.ref.expires_at <= now()) {
          phase = "empty";
          return { ...status(), recovery: null, expired: true };
        }
        return bindEnrollment(plan, api, signal);
      });
    },

    restore({ backup, code }) {
      if (phase !== "recover" || !state?.recipients) {
        throw new Error("Private vault recovery is not available");
      }
      return run(async (signal) => {
        const current = state;
        const server = api;
        const candidate = await importRecoveryBundle({
          backup,
          code,
          context: current.context,
          recipients: current.recipients,
        });
        signal.throwIfAborted();
        const receipt = await recoverProof(
          candidate,
          current,
          server,
          signal,
        );
        const saved = await device.save({
          context: current.context,
          recipients: current.recipients,
          keys: candidate,
          signal,
        });
        signal.throwIfAborted();
        proof = receipt;
        keys = candidate;
        remembered = saved;
        phase = "ready";
        return status();
      });
    },

    changeCapture(enabled, retention, approvedScope) {
      if (
        !state?.recipients || typeof enabled !== "boolean" ||
        (enabled &&
          (!keys || !count(retention, 1) ||
            retention > 3650 * 24 * 3600))
      ) {
        throw new Error("Private vault consent is not available");
      }
      return run(async (signal) => {
        const current = state;
        const server = api;
        let receipt = proof;
        if (
          enabled &&
          (!receipt || receipt.consent !== current.consent_epoch ||
            receipt.expires <= now())
        ) {
          receipt = await recoverProof(keys, current, server, signal);
        }
        if (enabled) await confirmScope(server, approvedScope, "capture", current.consent_epoch, retention, signal);
        const reply = await server.consent({
          expected_epoch: current.consent_epoch,
          enabled,
          retention_seconds: enabled ? retention : null,
          proof_id: enabled ? receipt.challenge_id : null,
        }, signal);
        const next = receive(reply);
        requireKeyset(next, current.context, current.recipients);
        if (next.capture_enabled !== enabled) {
          throw new Error("Private vault consent changed");
        }
        signal.throwIfAborted();
        state = next;
        proof = undefined;
        return status();
      });
    },

    async confirmOrdinary() {
      if (!account || !keys || phase !== "ready") throw new Error();
      const sign = await historySigner(keys.attachmentIdentity, state.context);
      return sign("allow-server-to-read-ordinary-history");
    },

    async statisticsCache() {
      if (!account || !keys || !state?.context) return undefined;
      const activeKeys = keys;
      const cache = await statisticsCache(keys.attachmentIdentity, state.context);
      return keys === activeKeys ? cache : undefined;
    },

    async timeline() {
      if (!keys || !state?.recipients || !credentials) return null;
      const activeKeys = keys;
      const current = state;
      const activeSession = credentials;
      const attachmentFingerprint = await publicKeyFingerprint(current.recipients.attachment);
      const next = await openPrivateTimeline({
        context: current.context,
        keyPair: activeKeys.recordKeyPair,
        recordRecipient: current.recipients.record,
        accountWindow: account,
        history: account && { sign: await historySigner(activeKeys.attachmentIdentity, current.context), session: activeSession },
        readPage: timelineHttp({
          context: current.context,
          session: activeSession,
        }),
        readDelta: account ? deltaHttp({ context: current.context, session: activeSession }) : undefined,
        readMedia: attachment && {
          accepts: attachment.accepts,
          account,
          thumbnail: ({ parentRef, attachmentId }, signal) => openPrivateThumbnail({ ownerId, keyPair: activeKeys.recordKeyPair,
            parentRef, attachmentRef: { ...parentRef, record_id: attachmentId, recipient_fingerprint: attachmentFingerprint },
            session: activeSession, signal }),
          prepare: ({ parentRef, attachmentId }, file, signal) => preparePrivateThumbnail({ ownerId, keyPair: activeKeys.recordKeyPair,
            parentRef, attachmentRef: { ...parentRef, record_id: attachmentId, recipient_fingerprint: attachmentFingerprint },
            session: activeSession, file, signal }),
          open: ({ parentRef, attachmentId, disposition }, signal) =>
            attachment.open({
              ownerId,
              identity: activeKeys.attachmentIdentity,
              disposition,
              parentRef,
              attachmentRef: {
                ...parentRef,
                record_id: attachmentId,
                recipient_fingerprint: attachmentFingerprint,
              },
              session: activeSession,
              signal,
            }),
        },
        now,
      });
      if (keys !== activeKeys || !credentials) {
        next.lock();
        return null;
      }
      viewer?.lock();
      viewer = next;
      return viewer;
    },

    lock: () => closeSession(false),
    logout: () => closeSession(true),
  });
}
