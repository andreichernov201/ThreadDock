from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Literal

from core.instagram_apify import APIFY_PREFIX
from core.paths import local_path

DeliveryMode = Literal["video", "album", "photos", "audio"]
CHAT_TOOL_DOWNLOAD_PREFIX = "chat-tool:download:"


@dataclass(frozen=True)
class RenderOptions:
    photo_seconds: int = 3
    live_limit: int = 0
    slideshow: bool = True

    def __post_init__(self):
        if (
            self.photo_seconds not in {2, 3, 5, 10}
            or self.live_limit not in {0, 5, 10}
            or type(self.slideshow) is not bool
        ):
            raise ValueError("Invalid slideshow options")

    def cache_key(self, base: str, *, platform: str = "") -> str:
        if platform and platform != "TikTok" and not self.slideshow:
            # External album delivery does not change the prepared bytes on
            # other platforms. Reuse the existing media/Telegram generation.
            return replace(self, slideshow=True).cache_key(base)
        if not self.slideshow:
            # Original albums do not depend on slideshow timing preferences.
            return hashlib.sha256(f"{base}:originals".encode()).hexdigest()
        if self == RenderOptions():
            return base
        return hashlib.sha256(f"{base}:slides:{self.photo_seconds}:live:{self.live_limit}".encode()).hexdigest()


@dataclass(frozen=True)
class CacheScope:
    """A media audience, independent of the owner of the render preferences."""

    kind: Literal["user", "group", "business", "local"]
    subject: int = 0
    business_id: str = ""
    cookie_profile: str = ""
    apify: bool = False

    @classmethod
    def user(cls, user_id: int) -> CacheScope:
        return cls("user", user_id)

    @classmethod
    def route(cls, chat_id: int, requester_id: int, business_id: str) -> CacheScope:
        if business_id:
            return cls("business", chat_id, business_id)
        if chat_id < 0:
            return cls("group", chat_id)
        return cls.user(requester_id)

    def media_key(self, base: str) -> str:
        # Only explicitly authenticated jobs carry a profile. Existing jobs and
        # callbacks never gain privileges when an operator expands the allowlist.
        if self.apify:
            return f"{APIFY_PREFIX}{base}"
        return f"cookies-v1:{self.cookie_profile}:{base}" if self.cookie_profile else base

    def for_job(self, media_key: str) -> CacheScope:
        if media_key.startswith(APIFY_PREFIX):
            return replace(self, apify=True)
        if media_key.startswith("cookies-v1:"):
            return replace(self, cookie_profile=media_key.split(":", 2)[1])
        return self

    def key(self, base: str) -> str:
        return self.stored_key(self.media_key(base))

    def stored_key(self, media_key: str, *, legacy: bool = False) -> str:
        # v1 could mix public and authenticated responses. Use only for dedup.
        identity = ["cache-v1" if legacy else "cache-v2", self.kind, self.subject, self.business_id, media_key]
        return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Destination:
    chat_id: int
    message_id: int
    requester_id: int
    thread_id: int | None = None
    business_id: str = ""
    sent_at: int = 0
    language: str = "ru"


@dataclass(frozen=True)
class Job:
    id: int
    url: str = field(repr=False)
    media_key: str
    destination: Destination
    mode: DeliveryMode
    attempts: int
    progress: int = 0
    render: RenderOptions = RenderOptions()
    from_chat_tool: bool = False
    publication_digest: str = ""

    @property
    def cache_scope(self) -> CacheScope:
        d = self.destination
        return CacheScope.route(d.chat_id, d.requester_id, d.business_id).for_job(self.media_key)

    @property
    def cache_key(self) -> str:
        # The persisted media identity predates audience isolation. Also scope
        # jobs restored from old databases, including retries and callbacks.
        return self.cache_scope.stored_key(self.media_key)


@dataclass(frozen=True)
class Asset:
    filename: str
    kind: Literal["video", "photo", "live_photo", "document", "audio"]
    duration: float = 0
    width: int = 0
    height: int = 0
    photo_filename: str = ""
    audio_title: str = ""
    audio_performer: str = ""

    @property
    def parts(self) -> tuple[Asset, ...]:
        return (self, Asset(self.photo_filename, "photo")) if self.photo_filename else (self,)

    def path(self, directory: Path) -> Path:
        if Path(self.filename).name != self.filename or self.filename in {"", ".", ".."}:
            raise ValueError("Invalid asset filename")
        local_path(directory.parent, directory.name)
        # Before publication FFmpeg may keep a source and output linked.
        cached = directory.parent.name == "cache"
        if cached:
            local_path(directory.parent.parent, directory.parent.name)
        result = local_path(directory, self.filename, allow_hardlink=not cached)
        if result.is_symlink() or result.resolve().parent != directory.resolve():
            raise ValueError("Asset escapes its directory")
        return result


@dataclass(frozen=True)
class MediaBundle:
    directory: Path
    # Ephemeral provenance, never needed to serve a cached generation.
    source_url: str = field(repr=False, compare=False)
    platform: str
    title: str
    video: Asset | None
    originals: tuple[Asset, ...] = ()
    audio: Asset | None = None
    has_audio: bool = True
    media: tuple[Asset, ...] = ()
    motion_pending: bool = False
    comment: str = ""
    story: bool = False
    slideshow_pending: bool = False
    publication_kinds: tuple[str, ...] = ()
    publication_ids: tuple[str, ...] = ()
    motion_unverified: bool = False
    motion_retry_at: int = 0  # assigned by Core when publishing an unresolved generation

    def __post_init__(self):
        # The slideshow fallback caption depends on the route even after a
        # restart. Keep just this distinction when dropping the source URL.
        if self.platform == "TikTok" and self.source_url:
            parts = self.source_url.partition("?")[0].split("/")
            if "story" in parts or "stories" in parts:
                object.__setattr__(self, "story", True)

    @property
    def audio_source(self) -> Asset | None:
        if not self.has_audio:
            return None
        if self.video:
            return self.video
        items = self.media or self.originals
        if len(items) == 1 and items[0].kind in {"video", "live_photo"}:
            return items[0]
        return None

    @property
    def assets(self) -> tuple[Asset, ...]:
        items = (
            ((self.video,) if self.video else ()) + self.originals + self.media + ((self.audio,) if self.audio else ())
        )
        return tuple(dict.fromkeys(part for asset in items for part in asset.parts))

    def items(self, mode: DeliveryMode) -> tuple[Asset, ...]:
        if mode == "photos":
            items = self.originals
        elif mode == "audio":
            items = (self.audio,) if self.audio else ()
        elif mode == "album" and self.originals and not self.media:
            items = self.originals
        else:
            items = self.media or ((self.video,) if self.video else self.originals)
            if not items and self.audio:
                items = (self.audio,)
        # Some clients show native Live Photo messages as stills despite Telegram
        # storing their moving track. Deliver that full track as a regular video;
        # keep the original pair in the bundle for retention and serialization.
        return tuple(
            replace(asset, kind="video", photo_filename="") if asset.kind in {"live_photo", "video"} else asset
            for asset in items
        )

    def serialize(self, data_root: Path) -> str:
        data = asdict(self)
        if self.directory.parent.parent.resolve() != data_root.resolve():
            raise ValueError("Invalid data root")
        relative = (Path(self.directory.parent.name) / self.directory.name).as_posix()
        self._cache_directory(data_root, relative)
        for asset in self.assets:
            asset.path(self.directory)
        data["directory"] = relative
        data["source_url"] = ""
        if self.platform in {"TikTok", "Instagram"} and (self.originals or len(self.media) > 1):
            data["album_recipe"] = 2 if self.platform == "TikTok" and self.originals else 1
        return json.dumps(data, ensure_ascii=False)

    @staticmethod
    def _cache_directory(data_root: Path, relative: str) -> Path:
        directory = local_path(data_root, relative)
        if directory.parent != data_root / "cache":
            raise ValueError("Invalid cache directory")
        return directory

    @classmethod
    def deserialize(cls, payload: str, data_root: Path, *, cache_key: str | None = None) -> MediaBundle:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("Invalid cache manifest")
        if data.get("platform") in {"TikTok", "Instagram"} and (
            data.get("originals") or len(data.get("media", ())) > 1
        ):
            recipe = data.get("album_recipe")
            still_tiktok = (
                data.get("platform") == "TikTok"
                and data.get("originals")
                and not any(
                    isinstance(item, dict) and item.get("kind") in {"video", "live_photo"} for item in data["originals"]
                )
            )
            # Only invalidate the former still TikTok results: their metadata
            # could have been unresolved, yet no uncertainty was recorded.
            if recipe not in {1, 2} or (still_tiktok and recipe != 2):
                raise ValueError("Obsolete album preparation")
        data.pop("album_recipe", None)
        directory = cls._cache_directory(data_root, data.pop("directory"))
        # Production generations are <sha256> or <sha256>-<nonce>.
        # Aliases must pass the canonical key from the row, never the request key.
        prefix = directory.name.partition("-")[0]
        if cache_key is not None and len(prefix) == 64 and prefix != cache_key:
            raise ValueError("Mismatched cache generation")
        data["video"] = Asset(**data["video"]) if data["video"] else None
        data["originals"] = tuple(Asset(**item) for item in data["originals"])
        data["audio"] = Asset(**data["audio"]) if data["audio"] else None
        data["media"] = tuple(Asset(**item) for item in data.get("media", ()))
        data["publication_kinds"] = tuple(data.get("publication_kinds", ()))
        data["publication_ids"] = tuple(data.get("publication_ids", ()))
        if (
            type(data.get("motion_unverified", False)) is not bool
            or type(data.get("motion_retry_at", 0)) is not int
            or data.get("motion_retry_at", 0) < 0
        ):
            raise ValueError("Invalid motion verification state")
        bundle = cls(directory=directory, **data)
        for asset in bundle.assets:
            asset.path(directory)
        return bundle
