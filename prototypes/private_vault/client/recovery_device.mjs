import { parentPort, workerData } from "node:worker_threads";
import { ciphertextBytes } from "./envelope.mjs";
import { importRecovery, openKeyChallenge } from "./recovery.mjs";
import { readMessage } from "./read_record.mjs";

const { backup, code, recipient, vault, challenge, now } = workerData;
const identity = await importRecovery({ backup, code, recipient, context: vault });
const answer = await openKeyChallenge({
  identity,
  wire: challenge,
  expected: { ...vault, purpose: "recover" },
  now,
});
parentPort.postMessage({ answer });
parentPort.once("message", async ({ record }) => {
  const capture = await readMessage({
    identity,
    ciphertext: ciphertextBytes(record),
    expected: record.ref,
    ownerId: vault.owner_id,
  });
  parentPort.postMessage({ capture });
});
