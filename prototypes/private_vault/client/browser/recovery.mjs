import { generateIdentity } from "age-encryption";
import { generateRecordKey, readHpkeMessage } from "../hpke_vault.mjs";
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
let account, keys, download, activeOperation;
const timeline = timelinePanel(document.querySelector("#timeline"), () => {
  clearDevice();
  updateActions();
});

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
  create.disabled = !account ||
    Boolean(account.recipients || activeOperation);
  recover.disabled = !account?.recipients || Boolean(activeOperation);
}

async function run(action, failure) {
  if (activeOperation) return;
  const operation = { account };
  activeOperation = operation;
  const current = () => activeOperation === operation;
  updateActions();
  report("working", "Проверяю ключи…");
  try {
    await action(operation.account, current);
  } catch {
    if (current()) report("failed", failure);
  } finally {
    if (current()) activeOperation = undefined;
    updateActions();
  }
}

create.addEventListener("click", () =>
  run(async ({ context }, current) => {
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
    download = URL.createObjectURL(
      new Blob([recovery.backup], { type: "application/octet-stream" }),
    );
    save.href = download;
    save.hidden = false;
    shownCode.textContent = recovery.code;
    shownCode.hidden = hideCode.hidden = false;
    report("created", "Сохрани код и скачай зашифрованную копию.");
  }, "Не удалось создать ключи."));

hideCode.addEventListener("click", hideRecoveryCode);

document.querySelector("#restore").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async ({ context, recipients }, current) => {
    const file = backup.files[0];
    const recoveryCode = code.value;
    code.value = "";
    if (!file || file.size > MAX_RECOVERY_FILE_BYTES) throw new Error();
    const candidate = await importRecoveryBundle({
      backup: new Uint8Array(await file.arrayBuffer()),
      code: recoveryCode,
      context,
      recipients,
    });
    if (!current()) return;
    keys = candidate;
    report("restored", "Ключи восстановлены на этом устройстве.");
  }, "Копия или код не подошли. Проверь файл и код.");
});

globalThis.addEventListener("pagehide", () => {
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
    clearDevice();
    account = { context, recipients };
    report("ready", "");
    updateActions();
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
