import { generateIdentity } from "age-encryption";
import { createDeviceKeyStore } from "../device_keys.mjs";
import { generateRecordKey, readHpkeMessage } from "../hpke_vault.mjs";
import { createPairedVaultSession } from "../paired_session.mjs";
import { readAttachment } from "../read_attachment.mjs";
import { exportRecoveryBundle, importRecoveryBundle, recoveryRecipients } from "../recovery_bundle.mjs";
import { MAX_RECOVERY_FILE_BYTES } from "../recovery_file.mjs";
import { openPrivateTimeline } from "../timeline.mjs";
import { ciphertextBytes } from "../vault_wire.mjs";
import { timelinePanel } from "./timeline.mjs";

const create = document.querySelector("#create");
const save = document.querySelector("#save");
const shownCode = document.querySelector("#recovery-code");
const hideCode = document.querySelector("#hide-code");
const recover = document.querySelector("#recover");
const backup = document.querySelector("#backup");
const code = document.querySelector("#code");
const status = document.querySelector("#status");
const pairedSettings = document.querySelector("#paired-settings");
const pairedCopySaved = document.querySelector("#paired-copy-saved");
const pairedOpen = document.querySelector("#paired-open");
const pairedRetention = document.querySelector("#paired-retention");
const pairedCapture = document.querySelector("#paired-capture");
const pairedLogout = document.querySelector("#paired-logout");
let account, keys, download, activeOperation, paired;
const timeline = timelinePanel(
  document.querySelector("#timeline"),
  async () => {
    const current = paired;
    clearDevice();
    updateActions();
    if (current) {
      const pending = current.lock();
      updateActions();
      const saved = await pending;
      if (paired !== current) return;
      updateActions();
      if (!saved.device) {
        report(
          "device-lock-failed",
          saved.server
            ? "Архив закрыт в этой вкладке. Устройство не сохранило блокировку."
            : "Архив закрыт в этой вкладке. Устройство и сервер не подтвердили блокировку.",
        );
      } else {
        report(
          "device-closed",
          saved.server ? "Архив закрыт." : "Архив закрыт здесь. Сервер не подтвердил блокировку.",
        );
      }
    }
  },
);

function report(result, text) {
  status.dataset.result = result;
  status.textContent = text;
}

function hideRecoveryCode() {
  shownCode.textContent = "";
  shownCode.hidden = hideCode.hidden = true;
}

function clearDevice() {
  timeline.hide();
  keys = activeOperation = undefined;
  code.value = backup.value = "";
  hideRecoveryCode();
  if (download) URL.revokeObjectURL(download);
  download = undefined;
  save.removeAttribute("href");
  save.hidden = true;
}

function updateActions() {
  const busy = Boolean(activeOperation) ||
    ["locking", "signing_out"].includes(paired?.status().phase);
  if (!paired) {
    create.disabled = !account || Boolean(account.recipients || busy);
    recover.disabled = !account?.recipients || busy;
    pairedSettings.hidden = true;
    return;
  }
  pairedSettings.hidden = false;
  const state = paired.status();
  create.disabled = busy || state.phase !== "empty";
  recover.disabled = busy || state.phase !== "recover";
  pairedOpen.disabled = busy ||
    ["signed_out", "backup_required", "ready"].includes(state.phase);
  pairedCopySaved.hidden = state.phase !== "backup_required";
  pairedCopySaved.disabled = busy;
  pairedLogout.disabled = busy || state.phase === "signed_out";
  pairedRetention.disabled = busy || state.capture || state.phase !== "ready";
  pairedCapture.disabled = busy ||
    !(state.capture || state.phase === "ready");
  pairedCapture.textContent = state.capture ? "Приостановить сохранение" : "Включить сохранение";
}

function showRecoveryFile(recovery) {
  if (download) URL.revokeObjectURL(download);
  download = URL.createObjectURL(
    new Blob([recovery.backup], { type: "application/octet-stream" }),
  );
  save.href = download;
  save.hidden = false;
  shownCode.textContent = recovery.code;
  shownCode.hidden = hideCode.hidden = false;
}

async function pairedTimeline(session, current) {
  const viewer = await session.timeline();
  if (viewer && current()) timeline.show(viewer);
  else viewer?.lock();
}

async function openPaired(interactive) {
  await run(async (_account, current) => {
    const session = paired;
    const state = await session.open({ interactive });
    if (!current()) return;
    if (state.phase === "ready") {
      await pairedTimeline(session, current);
      if (current()) {
        report("device-ready", "Архив открыт на этом устройстве.");
      }
    } else if (state.phase === "empty") {
      report(
        "enrollment-ready",
        "Создайте ключи и сохраните зашифрованную копию.",
      );
    } else if (state.phase === "device_locked") {
      report(
        "device-locked",
        "Нажмите «Открыть архив на этом устройстве».",
      );
    } else {
      report(
        "recovery-needed",
        "Выберите зашифрованную копию и введите код.",
      );
    }
  }, "Не удалось открыть архив. Проверьте вход в Telegram.");
}

async function run(action, failure) {
  if (activeOperation) return;
  const operation = { account };
  activeOperation = operation;
  const current = () => activeOperation === operation;
  updateActions();
  report("working", "Проверяю ключи…");
  try {
    await action(operation.account ?? {}, current);
  } catch {
    if (current()) report("failed", failure);
  } finally {
    if (current()) activeOperation = undefined;
    updateActions();
  }
}

create.addEventListener("click", () =>
  run(async ({ context }, current) => {
    if (paired) {
      const session = paired;
      const result = await session.enroll();
      if (!current()) return;
      showRecoveryFile(result.recovery);
      if (result.phase === "ready") {
        await pairedTimeline(session, current);
      }
      if (!current()) return;
      if (result.phase === "backup_required") {
        report(
          "backup-required",
          "Устройство не сохраняет ключи. Сохраните файл и код, затем подтвердите копию.",
        );
      } else if (result.phase === "pending") {
        report(
          "enrollment-pending",
          "Проверьте вход. Не потеряйте копию и код.",
        );
      } else {
        report(
          "created",
          result.remembered
            ? "Сохраните код и скачайте зашифрованную копию."
            : "Ключи не сохранились на устройстве. После закрытия понадобятся копия и код.",
        );
      }
      return;
    }
    const [attachmentIdentity, recordKeyPair] = await Promise.all([
      generateIdentity(),
      generateRecordKey(),
    ]);
    const candidate = { attachmentIdentity, recordKeyPair };
    const recovery = await exportRecoveryBundle({
      keys: candidate,
      context,
    });
    if (!current()) return;
    keys = candidate;
    account = { context, recipients: recovery.recipients };
    showRecoveryFile(recovery);
    report("created", "Сохраните код и скачайте зашифрованную копию.");
  }, "Не удалось создать ключи."));

hideCode.addEventListener("click", hideRecoveryCode);

document.querySelector("#restore").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async ({ context, recipients }, current) => {
    const file = backup.files[0];
    const recoveryCode = code.value;
    code.value = "";
    if (!file || file.size > MAX_RECOVERY_FILE_BYTES) throw new Error();
    if (paired) {
      const session = paired;
      const result = await session.restore({
        backup: new Uint8Array(await file.arrayBuffer()),
        code: recoveryCode,
      });
      if (!current()) return;
      await pairedTimeline(session, current);
      if (current()) {
        report(
          "restored",
          result.remembered
            ? "Ключи восстановлены на этом устройстве."
            : "Архив открыт. После закрытия снова понадобятся копия и код.",
        );
      }
      return;
    }
    const candidate = await importRecoveryBundle({
      backup: new Uint8Array(await file.arrayBuffer()),
      code: recoveryCode,
      context,
      recipients,
    });
    if (!current()) return;
    keys = candidate;
    report("restored", "Ключи восстановлены на этом устройстве.");
  }, "Копия или код не подошли. Проверьте файл и код.");
});

pairedCopySaved.addEventListener(
  "click",
  () =>
    run(async (_account, current) => {
      const session = paired;
      const result = await session.confirmSavedCopy();
      if (!current()) return;
      if (result.expired) {
        hideRecoveryCode();
        save.hidden = true;
        save.removeAttribute("href");
        if (download) URL.revokeObjectURL(download);
        download = undefined;
        report(
          "enrollment-ready",
          "Время подтверждения вышло. Создайте ключи заново и сохраните новую копию.",
        );
      } else if (result.phase === "ready") {
        await pairedTimeline(session, current);
        if (current()) {
          report(
            "created",
            "Ключи готовы. После закрытия понадобятся копия и код.",
          );
        }
      } else {
        report(
          "enrollment-pending",
          "Проверьте вход. Не потеряйте копию и код.",
        );
      }
    }, "Не удалось подтвердить ключи."),
);
pairedOpen.addEventListener("click", () => openPaired(true));
pairedCapture.addEventListener("click", () =>
  run(async (_account, current) => {
    const session = paired;
    const result = await session.changeCapture(
      !session.status().capture,
      Number(pairedRetention.value),
    );
    if (current()) {
      report(
        result.capture ? "capture-on" : "capture-paused",
        result.capture ? "Сохранение включено." : "Новые записи не сохраняются. История доступна.",
      );
    }
  }, "Не удалось изменить сохранение архива."));
pairedLogout.addEventListener("click", async () => {
  const session = paired;
  if (!session) return;
  clearDevice();
  const pending = session.logout();
  updateActions();
  const result = await pending;
  if (paired !== session) return;
  updateActions();
  if (!result.device) {
    report(
      "device-forget-failed",
      "Не удалось удалить ключи с устройства.",
    );
  } else if (!result.server) {
    report(
      "logout-local",
      "Ключи удалены здесь. Сервер не подтвердил выход.",
    );
  } else report("signed-out", "Сеанс завершён. Ключи удалены с этого устройства.");
});

globalThis.addEventListener("pagehide", () => {
  paired?.closeView();
  clearDevice();
  account = undefined;
  updateActions();
});

async function onDevice(action) {
  const activeAccount = account;
  const activeKeys = keys;
  if (!activeKeys || !activeAccount) return null;
  const result = await action(activeKeys, activeAccount.context);
  return account === activeAccount && keys === activeKeys ? result : null;
}

function checkScope(expected, context) {
  if (
    expected.vault_id !== context.vault_id ||
    expected.key_epoch !== context.key_epoch
  ) {
    throw new Error("Cannot open private vault fixture");
  }
}

// Test input stands in for public metadata from a verified account. The
// private keys remain in the browser module.
globalThis.recoveryFixture = Object.freeze({
  setAccount(context, recipients) {
    paired?.closeView();
    paired = undefined;
    clearDevice();
    account = { context, recipients };
    report("ready", "");
    updateActions();
  },
  async connectPaired({ ownerId, session, storageUnavailable = false }) {
    paired?.closeView();
    clearDevice();
    account = undefined;
    paired = createPairedVaultSession({
      ownerId,
      session,
      device: createDeviceKeyStore(
        storageUnavailable
          ? {
            open() {
              throw new Error("Synthetic storage failure");
            },
          }
          : undefined,
      ),
    });
    updateActions();
    await openPaired(false);
  },
  pairedStatus() {
    return paired?.status() ?? null;
  },
  publicRecipients() {
    return onDevice(recoveryRecipients);
  },
  async showTimeline(readPage, now) {
    const activeAccount = account;
    const activeKeys = keys;
    if (!activeKeys || !activeAccount?.recipients) return false;
    const viewer = await openPrivateTimeline({
      context: activeAccount.context,
      recordRecipient: activeAccount.recipients.record,
      keyPair: activeKeys.recordKeyPair,
      readPage,
      now,
    });
    if (account !== activeAccount || keys !== activeKeys) {
      viewer.lock();
      return false;
    }
    timeline.show(viewer);
    return true;
  },
  readRecord(wire, expected) {
    return onDevice(({ recordKeyPair }, context) => {
      checkScope(expected, context);
      return readHpkeMessage({
        keyPair: recordKeyPair,
        ciphertext: ciphertextBytes(wire),
        expected,
        ownerId: context.owner_id,
      });
    });
  },
  readAttachment(wire, expected, parentId) {
    return onDevice(async ({ attachmentIdentity }, context) => {
      checkScope(expected, context);
      const bytes = ciphertextBytes(wire);
      const parts = [];
      const media = await readAttachment({
        identity: attachmentIdentity,
        ciphertext: new Blob([bytes]).stream(),
        ciphertextSize: bytes.length,
        expected,
        ownerId: context.owner_id,
        parentId,
        maxBytes: 16 * 1024,
        staging: new WritableStream({
          write(part) {
            parts.push(part);
          },
          abort() {
            parts.length = 0;
          },
        }),
      });
      return { media, text: await new Blob(parts).text() };
    });
  },
});
