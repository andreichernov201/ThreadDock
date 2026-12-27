import { accountRecipients, decodePrivateKeyset, encodePrivateKeyset } from "./private_keyset.mjs";
import { matchesRecoveryContext, openRecoveryFile, recoveryContext, sealRecoveryFile } from "./recovery_file.mjs";
import { hasFields } from "./vault_wire.mjs";

export { recoveryRecipients } from "./private_keyset.mjs";

const format = "threaddock.private-vault.recovery.v3";

export async function exportRecoveryBundle({ keys, context }) {
  const scope = recoveryContext(context);
  const { slots, recipients } = await encodePrivateKeyset(keys);
  const sealed = await sealRecoveryFile({ format, context: scope, keys: slots });
  return { ...sealed, recipients };
}

// Both recipients come from the verified account, never the imported file.
export async function importRecoveryBundle({ backup, code, context, recipients }) {
  try {
    const scope = recoveryContext(context);
    const expected = accountRecipients(recipients);
    const value = await openRecoveryFile(backup, code);
    if (
      !hasFields(value, ["format", "context", "keys"]) || value.format !== format ||
      !matchesRecoveryContext(value.context, scope)
    ) throw new Error();
    return await decodePrivateKeyset(value.keys, expected);
  } catch {
    throw new Error("Cannot import private vault recovery file");
  }
}
