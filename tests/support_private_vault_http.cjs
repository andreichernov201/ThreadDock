const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const path = require("node:path");
const { createInterface } = require("node:readline");

async function startHttpFixture(
  setup,
  { module = "tests.private_vault_read_fixture", python = process.env.VAULT_PYTHON || "python3" } = {},
) {
  const child = spawn(python, ["-B", "-m", module], {
    cwd: path.resolve(__dirname, ".."),
    stdio: ["pipe", "pipe", "pipe"],
  });
  const reader = createInterface({ input: child.stdout });
  const replies = reader[Symbol.asyncIterator]();
  const exit = once(child, "close");
  let stderr = "";
  child.stderr.setEncoding("utf8").on("data", (chunk) => {
    stderr = (stderr + chunk).slice(-4096);
  });
  child.stdin.on("error", () => {});

  async function send(input) {
    child.stdin.write(JSON.stringify(input) + "\n");
    let deadline;
    try {
      const line = await Promise.race([
        replies.next(),
        exit.then(() => {
          throw new Error(stderr || "Local aiohttp fixture stopped");
        }),
        new Promise((_, reject) => {
          deadline = setTimeout(() => reject(new Error("Local aiohttp fixture did not answer")), 35000);
        }),
      ]);
      if (line.done) throw new Error(stderr || "Local aiohttp fixture stopped");
      return JSON.parse(line.value);
    } finally {
      clearTimeout(deadline);
    }
  }

  try {
    const ready = await send(setup);
    return {
      ...ready,
      send,
      async close() {
        child.stdin.end();
        const [status] = await exit;
        reader.close();
        assert.equal(status, 0, stderr);
      },
    };
  } catch (error) {
    child.kill();
    await exit;
    reader.close();
    throw error;
  }
}

module.exports = { startHttpFixture, startVaultHttpFixture: startHttpFixture };
