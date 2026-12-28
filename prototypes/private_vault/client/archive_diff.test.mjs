import assert from "node:assert/strict";
import test from "node:test";
import { wordDiff } from "./browser/archive_diff.mjs";

test("word edits preserve all text including repeated whitespace and markup", () => {
  for (const [a, b] of [
    ["", "новое"], ["текст", ""], ["one\n\ntwo", "one\nline\ntwo"],
    ["<script> & 👋", "<b> & 👋"], [" x ".repeat(1200), " x ".repeat(1201)],
  ]) {
    const parts = wordDiff(a, b);
    const without = kind => parts.filter(([key]) => key !== kind).map(([, text]) => text).join("");
    assert.equal(without("added"), a);
    assert.equal(without("removed"), b);
  }
  assert.deepEqual(wordDiff("в пятницу", "в субботу"), [
    ["same", "в "], ["removed", "пятницу"], ["added", "субботу"],
  ]);
});
