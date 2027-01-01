"""yt-dlp adapter. Downloads through the guarded proxy; FFmpeg reads local files."""

import json
import re
import shutil
from pathlib import Path

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import CacheScope
from services.cookies import cookie_path
from services.links import VideoLink
from services.network import SafeProxy
from services.processes import run_process

SAFE_PROTOCOL = "[protocol~='^(https|m3u8_native|http_dash_segments)$']"
AVC = "[vcodec~='^(avc1|h264)']"
AAC = "[acodec~='^(mp4a|aac)']"
HD = "[width>=?720][height>=720][width<=?1920][height<=1920]"
LIVE_MARKER = "THREDDOCK_LIVE:"
TITLE_MARKER = "THREDDOCK_TITLE:"
IDENTITY_MARKER = "THREDDOCK_MEDIA_ID:"


def preferred_format(
    settings: Settings,
    link: VideoLink,
    *,
    public: bool = True,
    split_limit: int | None = None,
    require_audio: bool = False,
    minimum_dimensions: tuple[int, int] | None = None,
) -> str:
    raw = settings.max_download_bytes
    pair = min(raw, split_limit) if public and split_limit is not None else raw
    transport = min(raw, settings.max_upload_bytes)
    split_transport = min(transport, pair)
    # A verified embed rendition already exists. The optional lookup must
    # not spend a download on a lower resolution than that known fallback.
    floor = f"[width>={minimum_dimensions[0]}][height>={minimum_dimensions[1]}]" if minimum_dimensions else ""
    single = f"b{SAFE_PROTOCOL}{floor}"
    video_only = f"bv{SAFE_PROTOCOL}{floor}"

    def size_limit(maximum: int) -> str:
        return f"[filesize<=?{maximum}][filesize_approx<=?{maximum}]"

    fit = size_limit(transport)
    source = f"[filesize<=?{settings.max_download_bytes}]"
    ready_video, ready_audio = AVC, AAC
    if link.platform == "Instagram":
        # Instagram can omit codec labels on its ready MP4 renditions.
        ready_video, ready_audio = AVC.replace("~=", "~=?"), AAC.replace("~=", "~=?")
    direct = f"{single}{HD}[ext=mp4]{ready_video}{ready_audio}{fit}"
    avc_video = f"{video_only}{HD}{AVC}{size_limit(split_transport * 9 // 10)}"
    aac_audio = f"ba{SAFE_PROTOCOL}{AAC}{size_limit(split_transport // 10)}"
    split = f"{avc_video}+{aac_audio}"
    generic = f"{video_only}{source}+ba{SAFE_PROTOCOL}{source}/{single}{source}"
    if not require_audio:
        generic += f"/{video_only}{source}"
    if public:
        # yt-dlp filters tracks before merging. Share the source budget, allowing
        # more room for audio on long clips. When merge space is tight, never
        # fall back to an unrestricted pair or drop the audio to make it fit.
        if pair < raw:
            generic = f"{single}{source}"
        pairs = "/".join(
            f"{video_only}{size_limit(pair - audio)}+ba{SAFE_PROTOCOL}{size_limit(audio)}"
            for audio in (pair // 20, pair // 10, pair // 5)
        )
        generic = f"{pairs}/{single}{size_limit(raw)}/{generic}"
    # Prefer one compatible download for Reels, but keep YouTube's separate
    # HD video when its progressive rendition is of lower quality.
    preferred = f"{split}/{direct}" if link.platform == "YouTube" else f"{direct}/{split}"

    def fitting_generic(dimensions):
        direct_other = f"{single}{dimensions}{fit}"
        pair_other = (
            f"{video_only}{dimensions}{size_limit(split_transport * 9 // 10)}"
            f"+ba{SAFE_PROTOCOL}{size_limit(split_transport // 10)}"
        )
        return f"{pair_other}/{direct_other}" if link.platform == "YouTube" else f"{direct_other}/{pair_other}"

    def known_size_only(selector):
        # If both size and bitrate-derived estimate are absent, do not claim a
        # higher rendition fits a small hosted Bot API budget.
        return [selector.replace(f"[{field}<=?", f"[{field}<=") for field in ("filesize", "filesize_approx")]

    higher = []
    for resolution in (2160, 1440, 1080, 720):
        dimensions = (
            f"[width>=?{resolution}][height>={resolution}]" if resolution > 1080 else HD.replace("720", str(resolution))
        )
        compatible = preferred.replace(HD, dimensions)
        other = fitting_generic(dimensions)
        if transport > 49_000_000 or resolution <= 1080:
            higher.append(compatible)
        else:
            higher.extend(known_size_only(compatible))
        # At a given resolution use copy-compatible tracks first. A fitting
        # high-resolution HEVC/VP9 original must not lose to a lower 720p
        # H.264 rendition just because the latter can be copied.
        higher.extend([other] if transport > 49_000_000 else known_size_only(other))
    return "/".join((*higher, generic))


def build_command(
    settings: Settings,
    link: VideoLink,
    directory: Path,
    proxy: str,
    *,
    scope: CacheScope | None = None,
    split_limit: int | None = None,
    expected_id: str | None = None,
    require_audio: bool = False,
    minimum_dimensions: tuple[int, int] | None = None,
) -> list[str]:
    match_filter = "!is_live & !is_upcoming & live_status!=?post_live"
    if expected_id is not None:
        boundary = {"Instagram": r"[A-Za-z0-9_-]{1,64}", "TikTok": r"[0-9]{1,25}"}.get(link.platform)
        if boundary is None or not re.fullmatch(boundary, expected_id):
            raise ValueError("Invalid post identity")
        match_filter += f" & id = '{expected_id}'"
    if link.platform == "TikTok":
        match_filter += " & !playlist_id"
    command = [
        settings.ytdlp,
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-remote-components",
        "--no-cache-dir",
        "--no-playlist",
        "--playlist-items",
        f"1-{settings.max_photos + 1}",
        "--no-progress",
        "--no-warnings",
        "--quiet",
        "--no-geo-bypass",
        "--proxy",
        proxy,
        "--geo-verification-proxy",
        proxy,
        "--socket-timeout",
        "8",
        "--retries",
        "1",
        "--fragment-retries",
        "1",
        "--concurrent-fragments",
        "3",
        "--extractor-retries",
        "0",
        "--file-access-retries",
        "0",
        "--retry-sleep",
        "http:0.3",
        "--retry-sleep",
        "fragment:0.2",
        "--abort-on-unavailable-fragments",
        "--max-filesize",
        str(settings.max_download_bytes),
        "--match-filter",
        match_filter,
        "--print",
        f"pre_process:{LIVE_MARKER}%(is_live)j:%(is_upcoming)j:%(live_status)j",
        "--print",
        f"after_move:{TITLE_MARKER}%(title)j",
        "--print",
        f"after_move:{IDENTITY_MARKER}%(id)j",
        "--no-simulate",
        "--format",
        preferred_format(
            settings,
            link,
            public=not (scope and scope.cookie_profile),
            split_limit=split_limit,
            require_audio=require_audio,
            minimum_dimensions=minimum_dimensions,
        ),
        "--downloader",
        "native",
        "--merge-output-format",
        "mkv",
        "--fixup",
        "never",
        "--ffmpeg-location",
        shutil.which(settings.ffmpeg) or settings.ffmpeg,
        "--postprocessor-args",
        "ffmpeg_i:-protocol_whitelist file,pipe,crypto",
        # Native HLS can fall back to FFmpeg. That fallback must never open remote URLs.
        "--downloader-args",
        "ffmpeg_i:-protocol_whitelist file,pipe,crypto",
        "--no-js-runtimes",
        "--js-runtimes",
        f"deno:{shutil.which(settings.deno) or settings.deno}",
        "--output",
        str(directory / "source-%(autonumber)03d.%(ext)s"),
    ]
    if link.platform == "Instagram":
        # Prefer Full HD to avoid an expensive VP9 conversion; retain a fallback above it.
        command += [
            "--format-sort",
            "res" if min(settings.max_upload_bytes, settings.max_download_bytes) > 49_000_000 else "res:1080",
        ]
    if original := cookie_path(settings, scope):
        # yt-dlp writes back its cookie jar: never modify the operator's original.
        cookies = directory / "cookies.txt"
        shutil.copyfile(original, cookies)
        command += ["--cookies", str(cookies)]
    return [*command, "--", link.url]


def source_error(stderr: bytes) -> MediaError:
    text = stderr.decode("utf-8", errors="replace").lower()
    # Signed URL parameters may themselves contain words such as "private" or "404".
    text = re.sub(r"https?://\S+", "[url]", text)
    if any(
        phrase in text
        for phrase in (
            "is currently live",
            "not currently live",
            "livestream has ended",
            "live event will begin",
            "premiere will begin",
            "live event has ended",
            "live stream recording is not available",
        )
    ):
        return MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
    # Explicit access restrictions take precedence over a generic transport
    # status or a transient error in the same extractor diagnostic.
    if (
        any(
            phrase in text
            for phrase in (
                "private video",
                "video is private",
                "this video is private",
                "account is private",
                "age-restricted",
                "age restricted",
                "confirm your age",
                "login required",
                "requires login",
                "members-only",
                "members only",
                "only available to subscribers",
                "subscribers only",
                "subscription required",
                "paid content",
                "paywall",
                "drm protected",
                "drm-protected",
                "protected by drm",
            )
        )
        or re.search(r"\b401\b", text)
        or "unauthorized" in text
    ):
        return MediaError(T.SERVICES_YTDLP_RESTRICTED, code="authentication")
    if any(
        phrase in text for phrase in ("has been removed", "video was removed", "video was deleted", "does not exist")
    ) or re.search(r"\b404\b", text):
        return MediaError(T.SERVICES_YTDLP_UNAVAILABLE, code="source_not_found")
    if "too many requests" in text or re.search(r"\b429\b", text):
        return MediaError(T.SERVICES_YTDLP_SOURCE_UNAVAILABLE, code="source_rate_limited", retryable=True)
    # The exact anonymous YouTube bot check is not a private/age gate.
    if re.search(r"\bsign in to confirm (?:you['’]re|you are) not a bot\b", text):
        return MediaError(T.SERVICES_YTDLP_SOURCE_UNAVAILABLE, code="source_blocked", retryable=True)
    if any(word in text for word in ("private", "log in", "sign in", "cookies")):
        return MediaError(T.SERVICES_YTDLP_RESTRICTED, code="authentication")
    if any(word in text for word in ("timed out", "temporary", "resolve", "connection", "reset by peer")) or re.search(
        r"\b(?:500|502|503|504)\b", text
    ):
        return MediaError(T.SERVICES_YTDLP_SOURCE_UNAVAILABLE, code="source_temporary", retryable=True)
    if any(word in text for word in ("403", "captcha", "challenge", "status code 0", "impersonat", "cloudflare")):
        return MediaError(T.SERVICES_YTDLP_BLOCKED, code="source_blocked", retryable=True)
    if any(word in text for word in ("max-filesize", "larger than max", "file is larger")):
        return MediaError(T.SERVICES_YTDLP_DOWNLOAD_TOO_LARGE, code="file_too_large")
    if "requested format" in text or "no video formats" in text:
        return MediaError(T.SERVICES_YTDLP_FORMAT_UNAVAILABLE, code="format_unavailable")
    if any(word in text for word in ("not available", "unavailable")):
        return MediaError(T.SERVICES_YTDLP_UNAVAILABLE, code="unavailable")
    return MediaError(T.SERVICES_YTDLP_DOWNLOAD_FAILED, code="extractor_failed")


class YtDlpAdapter:
    def __init__(self, settings: Settings, *, scope: CacheScope | None = None):
        self.scope = scope
        self.settings = settings

    async def download(
        self,
        link: VideoLink,
        directory: Path,
        *,
        expected_id: str | None = None,
        require_audio: bool = False,
        minimum_dimensions: tuple[int, int] | None = None,
    ) -> tuple[Path | list[Path], str]:
        if link.platform == "TikTok":
            expected_id = link.publication_id or None
        disk_limit = self.settings.max_download_bytes * 3
        split_limit = None
        if self.settings.public_prepare_source_bytes and not (self.scope and self.scope.cookie_profile):
            usable = shutil.disk_usage(directory).free - 16 * 1024**2
            if usable <= 0:
                raise MediaError(T.SERVICES_PIPELINE_INSUFFICIENT_DISK, code="disk_full")
            # Both inputs coexist with the remux. Leave 5% for container overhead.
            # Missing or inaccurate metadata still goes through the live disk guard.
            split_limit = (usable * 95 // 100) // 2
            disk_limit = min(disk_limit, usable)
        async with SafeProxy() as proxy:
            result = await run_process(
                build_command(
                    self.settings,
                    link,
                    directory,
                    proxy.url,
                    scope=self.scope,
                    split_limit=split_limit,
                    expected_id=expected_id,
                    require_audio=require_audio,
                    minimum_dimensions=minimum_dimensions,
                ),
                timeout=self.settings.download_timeout,
                progress_timeout=min(12, self.settings.extractor_timeout)
                if link.platform == "TikTok"
                else self.settings.extractor_timeout,
                resource="network",
                watch_directory=directory,
                max_disk_bytes=disk_limit,
            )
        # Read only our structured status marker, never a title or an upstream
        # diagnostic that might happen to contain the word "live".
        title = link.platform
        identities = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            if line.startswith(TITLE_MARKER) and title == link.platform:
                try:
                    candidate = json.loads(line[len(TITLE_MARKER) :])
                    if isinstance(candidate, str) and candidate:
                        title = candidate[:500]
                except ValueError:
                    pass
            if expected_id is not None and line.startswith(IDENTITY_MARKER):
                try:
                    identities.append(json.loads(line[len(IDENTITY_MARKER) :]))
                except ValueError:
                    identities.append(None)
            if line.startswith(LIVE_MARKER):
                values = line[len(LIVE_MARKER) :].split(":")
                if len(values) == 3 and (
                    values[0] == "true"
                    or values[1] == "true"
                    or values[2] in {'"is_live"', '"is_upcoming"', '"post_live"'}
                ):
                    raise MediaError(T.DOWNLOAD_LIVE_UNSUPPORTED, code="live_unsupported")
        if result.returncode:
            raise source_error(result.stderr)
        files = [
            path
            for path in sorted(directory.glob("source-*"))
            if path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".flv", ".avi", ".ts"} and not path.is_symlink()
        ]
        if expected_id is not None and (identities != [expected_id] or len(files) != 1):
            raise MediaError(T.DOWNLOAD_UNAVAILABLE, code="incomplete_album")
        if not files or any(path.stat().st_size == 0 for path in files):
            raise MediaError(T.SERVICES_YTDLP_NO_VIDEO, code="no_video")
        if (
            len(files) > self.settings.max_photos
            or sum(path.stat().st_size for path in files) > self.settings.max_download_bytes
        ):
            raise MediaError(T.SERVICES_YTDLP_DOWNLOAD_TOO_LARGE, code="file_too_large")
        return files[0] if len(files) == 1 else files, title
