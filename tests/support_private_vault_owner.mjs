import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));

export async function startAcceptedApp(setup) {
  const child = spawn(
    process.env.VAULT_PYTHON || "python3",
    ["-B", "-m", "tests.private_vault_owner_acceptance_fixture"],
    { cwd: root, timeout: 120_000, stdio: ["pipe", "pipe", "pipe"] },
  );
  const exit = once(child, "close");
  let diagnostics = "";
  child.stderr.setEncoding("utf8").on("data", (chunk) => { diagnostics = (diagnostics + chunk).slice(-4096); });
  child.stdin.on("error", () => {});
  const reader = createInterface({ input: child.stdout });
  const lines = reader[Symbol.asyncIterator]();
  async function send(input) {
    child.stdin.write(JSON.stringify(input) + "\n");
    const result = await lines.next();
    assert.equal(result.done, false, diagnostics || "The closed acceptance fixture stopped early");
    return JSON.parse(result.value);
  }
  try {
    return {
      ...await send(setup),
      send,
      async close() {
        child.stdin.end();
        const [code] = await exit;
        reader.close();
        assert.equal(code, 0, diagnostics);
      },
    };
  } catch (error) {
    child.kill();
    await exit;
    reader.close();
    throw error;
  }
}
