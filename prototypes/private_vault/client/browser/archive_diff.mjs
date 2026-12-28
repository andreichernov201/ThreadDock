// The old archive compared words and whitespace with SequenceMatcher.
// Match the longest common runs locally. Bound work for repetitive text.
export function wordDiff(before, after) {
  const tokens = s => s.match(/\s+|\S+/gu) ?? [];
  const a = tokens(before), b = tokens(after);
  const positions = new Map(), runs = [], stack = [[0, a.length, 0, b.length]];
  b.forEach((word, i) => {
    if (!positions.has(word)) positions.set(word, []);
    positions.get(word).push(i);
  });
  let budget = 250000;
  while (stack.length && budget > 0) {
    const [lo, hi, start, end] = stack.pop();
    let x = lo, y = start, length = 0, last = new Map();
    for (let i = lo; i < hi && --budget > 0; i++) {
      const row = new Map();
      for (const j of positions.get(a[i]) ?? []) {
        if (--budget <= 0 || j >= end) break;
        if (j < start) continue;
        const size = (last.get(j - 1) ?? 0) + 1;
        row.set(j, size);
        if (size > length) {
          length = size;
          x = i + 1 - size;
          y = j + 1 - size;
        }
      }
      last = row;
    }
    if (!length) continue;
    runs.push([x, y, length]);
    if (lo < x && start < y) stack.push([lo, x, start, y]);
    if (x + length < hi && y + length < end) stack.push([x + length, hi, y + length, end]);
  }
  let i = 0, j = 0;
  const parts = [];
  runs.sort((u, v) => u[0] - v[0]).push([a.length, b.length, 0]);
  for (const [x, y, size] of runs) {
    if (x > i) parts.push(["removed", a.slice(i, x).join("")]);
    if (y > j) parts.push(["added", b.slice(j, y).join("")]);
    if (size) parts.push(["same", a.slice(x, x + size).join("")]);
    i = x + size;
    j = y + size;
  }
  return parts;
}

export function versionText(before, after, c, element) {
  if (before == null || before === after) return element("pre", "version-text", after);
  const diff = element("div", "version-diff");
  const lines = { removed: [element("code")], added: [element("code")] };
  function row(code, kind, sign, label) {
    const line = element("div", "diff-row " + kind);
    const marker = element("span", "diff-sign", sign);
    marker.setAttribute("aria-hidden", "true");
    line.append(marker);
    if (label) line.append(element("span", "sr-only", label + " "));
    line.append(code);
    diff.append(line);
  }
  function flush() {
    const shared = lines.removed.at(-1).isEqualNode(lines.added.at(-1));
    const context = shared && lines.removed.pop();
    if (shared) lines.added.pop();
    if (before) for (const code of lines.removed) row(code, "removed", "−", c.DIFF_REMOVED);
    if (after) for (const code of lines.added) row(code, "added", "+", c.DIFF_ADDED);
    if (context) row(context, "context", "");
    lines.removed = [element("code")];
    lines.added = [element("code")];
  }
  for (const [kind, text] of wordDiff(before, after)) {
    for (const [index, part] of text.split("\n").entries()) {
      if (kind === "same") {
        if (index) flush();
        lines.removed.at(-1).append(part);
        lines.added.at(-1).append(part);
      } else {
        if (index) lines[kind].push(element("code"));
        if (part) lines[kind].at(-1).append(element(kind === "removed" ? "del" : "ins", "", part));
      }
    }
  }
  flush();
  return diff;
}
