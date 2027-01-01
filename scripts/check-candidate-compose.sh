#!/usr/bin/env bash
# CI only. Local built images and disposable data; no real bot token or API calls.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ ]]
attempt=${GITHUB_RUN_ATTEMPT:-1}
[[ "$attempt" =~ ^[0-9]+$ ]]
project="isolated-stand-${GITHUB_RUN_ID}-$attempt"
volume="$project-data"
if docker volume inspect "$volume" >/dev/null 2>&1; then
  echo "Disposable candidate data volume already exists" >&2
  exit 1
fi
work=$(mktemp -d)
compose=(docker compose --project-directory "$PWD" --env-file "$work/pins.env" -p "$project"
         -f ops/compose/release/compose.isolated-candidate.yaml -f "$work/ci.yaml" --profile isolated)
with_tools=("${compose[@]}" -f ops/compose/release/compose.isolated-chat-tools.yaml -f "$work/chat-tools-ci.yaml")
cleanup() {
  "${with_tools[@]}" down -v || true
  docker volume rm "$volume" >/dev/null || true
  rm -rf -- "$work"
}
trap cleanup EXIT

# These are interpolation placeholders, not approved digests. The override below
# deliberately reuses the already built CI tags. Pins cannot be used to deploy.
{
  printf '%s=%064d\n' CORE_SHA256 1 MEDIA_SHA256 2 EGRESS_SHA256 3 BACKUP_SHA256 4 CHAT_TOOLS_SHA256 5
  printf 'ISOLATED_CORE_ENV_FILE=%s\nBACKUP_RECIPIENTS_PATH=%s\nMEDIA_SHARED_SLOTS=2\n' \
    "$work/core.env" "$work/no-recipient"
} > "$work/pins.env"
chmod 0755 "$work"
sudo install -o 10001 -g 10001 -m 0400 /dev/null "$work/core.env"
cat > "$work/ci.yaml" <<YAML
services:
  bot:
    image: threaddock:core-isolated
  media:
    image: threaddock:media-worker-minimal
  preview:
    image: threaddock:media-worker-minimal
  egress:
    image: threaddock:egress
  backup:
    image: threaddock:backup
volumes:
  candidate-data:
    name: $volume
YAML

cat > "$work/chat-tools-ci.yaml" <<'YAML'
services:
  chat-tools-worker:
    image: threaddock:chat-tools-worker
YAML

"${compose[@]}" --profile backup config --format json >"$work/base.json"
"${with_tools[@]}" --profile backup config --format json >"$work/chat-tools.json"
python -B - "$work/base.json" "$work/chat-tools.json" <<'PYTHON'
import json
import sys
from pathlib import Path

from scripts.chat_tools_release_profile import check_memory, check_overlay

base, tools = (json.loads(Path(path).read_bytes()) for path in sys.argv[1:])
check_overlay(base, tools, "5" * 64, ci=True)
assert check_memory(tools, 4096, 256) == 2240
try:
    check_memory(tools, 2048, 256)
except ValueError:
    pass
else:
    raise SystemExit("Overcommitted host accepted")
PYTHON

python -c '
import json, sys
model = json.load(sys.stdin)
services = model["services"]
expected = {"bot": "core-isolated", "media": "media-worker-minimal",
            "preview": "media-worker-minimal", "egress": "egress", "backup": "backup"}
assert services.keys() == expected.keys()
for role, target in expected.items():
    service = services[role]
    assert service["image"] == "threaddock:" + target and service["pull_policy"] == "never"
    assert service["read_only"] and "build" not in service
    assert (service.get("network_mode") == "none") == (role in {"media", "preview", "backup"})
assert model["volumes"]["candidate-data"]["name"] == sys.argv[1]
assert model["volumes"]["candidate-data"]["external"]
assert all(m.get("target") != "/app/.env"
           for role, service in services.items() if role != "bot" for m in service.get("volumes", []))
' "$volume" <"$work/base.json"

docker volume create --label "threaddock.ci.project=$project" "$volume" >/dev/null
docker run --rm --pull never --user 0:0 --network none --read-only --cap-drop ALL --cap-add CHOWN \
  --security-opt no-new-privileges:true --mount "type=volume,source=$volume,target=/fixture,volume-nocopy" \
  --entrypoint python threaddock:core-isolated -B -c \
  'import os; os.chmod("/fixture", 0o700); os.chown("/fixture", 10001, 10001)'

"${with_tools[@]}" up --no-build --pull never --wait --wait-timeout 150 media preview chat-tools-worker
"${with_tools[@]}" run --rm --no-deps --pull never --entrypoint python bot main.py --check --no-token
"${with_tools[@]}" run --rm --no-deps --pull never -T --entrypoint python bot -B - <<'PY'
import asyncio
import os
import tempfile
import uuid
import wave
from pathlib import Path

from config import load_settings
from services import media_wire
from services.chat_tools.conversion import ConversionRequest, Output
from services.media_ipc import RemoteMedia, connect
from storage.database import Database

async def check():
    settings = load_settings(require_token=False)
    assert not settings.token and settings.media_mode == "isolated"
    assert settings.media_shared_slots == 2 and not settings.media_auth_socket
    assert os.getuid() == 10001 and os.getgid() == 10001
    for path, profile in (
        (settings.media_socket, ""),
        (settings.preview_socket, media_wire.OFFLINE),
        (settings.chat_tools_socket, media_wire.OFFLINE_CHAT),
    ):
        async with asyncio.timeout(5):
            _, writer = await connect(path, uuid.uuid4().hex, profile)
            writer.close()
            await writer.wait_closed()
    # Synthetic local input only. This exercises the two exact worker images
    # and shared IPC admission, not a 2 GiB aggregate acceptance test.
    # Match the sqlite candidate's actual media work volume. Its free-space
    # floor applies to the data volume, not the small offline /tmp mount.
    with (
        tempfile.TemporaryDirectory(prefix="mixed-public-", dir=settings.data_dir) as work,
        tempfile.TemporaryDirectory(prefix="mixed-offline-") as private_work,
    ):
        normal, chat = Path(work), Path(private_work)
        source = chat / "silent.wav"
        with wave.open(str(source), "wb") as stream:
            stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(32000))
        admission = asyncio.BoundedSemaphore(settings.media_shared_slots)
        public = RemoteMedia(settings, admission=admission)
        offline = RemoteMedia.offline_chat_tools(settings, admission=admission)
        async with asyncio.timeout(30):
            audio, voice = await asyncio.gather(
                public.extract_audio(source, normal),
                offline.chat_transform(ConversionRequest.parse("voice", ""), source, chat),
            )
        assert audio.kind == "audio" and audio.path(normal).stat().st_size > 0
        assert voice.output == Output.VOICE and voice.path.read_bytes().startswith(b"OggS")
    database = Database(settings.data_dir / "candidate-smoke.sqlite3", settings.data_dir)
    database.close()

asyncio.run(check())
PY
