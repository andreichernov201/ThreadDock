#!/usr/bin/env bash
# Refresh the local HTML-only Video.js bundle. No Node tooling is needed at runtime.
set -euo pipefail
version=10.9.0
checksum=bb46e36a5b2d767a9f70ed1003e8a14474db4f2fa069aa7167474f05259dbe6e
root=$(cd -- "$(dirname -- "$0")/.." && pwd)
[[ "$(esbuild --version)" == 0.28.1 ]]
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
archive="videojs-cdn-$version"
curl -fLSs --max-time 60 "https://github.com/videojs/video.js/releases/download/@videojs/cdn@$version/$archive.zip" -o "$archive.zip"
printf '%s  %s\n' "$checksum" "$archive.zip" | sha256sum -c
unzip -q "$archive.zip"

# Keep the application's existing CSP and remove the About link's analytics query.
python3 - "$archive" <<'PYCODE'
from pathlib import Path
import re
import sys

def update(path, old, new):
    source = path.read_text()
    assert source.count(old) == 1, f"Unexpected upstream markup in {path.name}"
    path.write_text(source.replace(old, new))

root = Path(sys.argv[1])
source = root / "video.js"
data, count = re.subn(r'<a href="https://videojs\.org/\?utm_source=player[^"]+"[^>]*>[\s\S]*?</a>\n', '', source.read_text())
assert count == 1, "The video skin's about link changed"
source.write_text(data)

# CSS from the pinned release can be adopted without permitting inline style elements.
update(
    root / "shadow-styles-Dz1ECvSd.js",
    'function t(e,t){let n=globalThis.document;if(!n||n.getElementById(e))return;let r=n.createElement(`style`);r.id=e,r.textContent=t,n.head.appendChild(r)}',
    'const sheets=new WeakMap();function t(e,t){let n=globalThis.document;if(!n)return;let r=sheets.get(n);if(!r)sheets.set(n,r=new Set);if(r.has(e))return;let s=new CSSStyleSheet;s.replaceSync(t),n.adoptedStyleSheets=[...n.adoptedStyleSheets,s],r.add(e)}',
)
for path in ("ui/poster.js", "element-CIcqfaWw.js"):
    component = root / path
    old = component.read_text()
    data, count = re.subn(
        r'let e=document\.createElement\(`style`\);e\.textContent=(`[^`]*`),this\.#t\.append\(e,',
        r'let e=new CSSStyleSheet;e.replaceSync(\1),this.#t.adoptedStyleSheets=[...this.#t.adoptedStyleSheets,e],this.#t.append(',
        old,
    )
    assert count == 1, f"Unexpected inline style in {path}"
    component.write_text(data)
# The remaining inline CSS only animates decorative glyphs; the controls still work.
for path in ("switches-DzK2FaoQ.js", "switches-CSof8g2i.js",
             "volume-off-CKsC9Abr.js", "volume-low-Drjk4B17.js", "volume-off-qYa3p0c5.js"):
    icons = root / path
    data, count = re.subn(r'(<svg[^>]*>)<style>[^<]*</style>', r'\1', icons.read_text())
    assert count == 1, f"Unexpected icon markup in {path}"
    icons.write_text(data)
PYCODE

printf 'import "./%s/%s";\n' \
  "$archive" locales/ru.js "$archive" video.js "$archive" audio.js > player-entry.js
esbuild player-entry.js --bundle --platform=browser --target=es2022 --format=esm \
  --minify --legal-comments=inline --outfile=player-generated.js
{
  printf '// deno-fmt-ignore-file\n/*! Video.js %s, Apache-2.0. Bundled by ThreadDock; adapted to existing CSP; external About link removed. */\n' "$version"
  cat player-generated.js
} > "$root/archive/web/videojs-$version.js"
cp "$archive/LICENSE" "$root/archive/web/Video.js-NOTICE.txt"
