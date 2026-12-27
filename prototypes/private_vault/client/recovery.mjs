import { ciphertextBytes, decodeEnvelope } from "./envelope.mjs";
import {
  ageRecoveryRecipient,
  matchesRecoveryContext,
  openRecoveryFile,
  recoveryContext,
  sealRecoveryFile,
} from "./recovery_file.mjs";
import { challengeAnswer, challengeRef } from "./vault_format.mjs";
import { hasFields } from "./vault_wire.mjs";

const ageOnlyFormat = "threaddock.private-vault.recovery.v2";
const maxChallengeBytes = 8192;

export async function openKeyChallenge({ identity, wire, expected, now }) {
  try {
    const ref = challengeRef(wire, expected, now);
    const value = await decodeEnvelope(
      identity,
      ciphertextBytes(wire, maxChallengeBytes),
      maxChallengeBytes,
    );
    return challengeAnswer(value, ref);
  } catch {
    throw new Error("Cannot confirm private vault key");
  }
}

// Age-only helpers remain for the original Node rehearsal. The bundle never
// calls these functions or imports an age-only file.
export async function exportRecovery(identity, context) {
  const scope = recoveryContext(context);
  const recipient = await ageRecoveryRecipient(identity);
  const sealed = await sealRecoveryFile({
    format: ageOnlyFormat,
    context: scope,
    identity,
    recipient,
  });
  return { ...sealed, recipient };
}

export async function importRecovery({ backup, code, context, recipient }) {
  try {
    const scope = recoveryContext(context);
    const value = await openRecoveryFile(backup, code);
    if (
      !hasFields(value, ["format", "context", "identity", "recipient"]) ||
      value.format !== ageOnlyFormat ||
      !matchesRecoveryContext(value.context, scope) ||
      value.recipient !== recipient ||
      await ageRecoveryRecipient(value.identity) !== recipient
    ) {
      throw new Error();
    }
    return value.identity;
  } catch {
    throw new Error("Cannot import private vault recovery file");
  }
}
