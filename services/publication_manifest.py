"""Ordered source kinds observed in Instagram's first-party metadata."""

from core import texts as T
from core.errors import MediaError
from core.instagram_apify import child_fingerprint
from core.models import MediaBundle


def incomplete_album() -> MediaError:
    return MediaError(T.DOWNLOAD_UNAVAILABLE, code="incomplete_album", retryable=True)


class PublicationManifest:
    def __init__(self, kinds: tuple[str, ...] = (), persist=None, *, identity: str = ""):
        self.kinds, self.identity = kinds, identity
        self._observers = [persist] if persist else []

    def observe(self, kinds: tuple[str, ...], identity: str = "") -> None:
        if self.kinds and (self.kinds != kinds or self.identity and identity and self.identity != identity):
            raise incomplete_album()
        if self.kinds and (self.identity == identity or not identity):
            return
        for observer in self._observers:
            observer(kinds, identity)
        self.kinds = kinds
        self.identity = identity or self.identity

    def share_with(self, other: "PublicationManifest") -> None:
        if self.kinds:
            other.observe(self.kinds, self.identity)
        self._observers.append(other.observe)

    def matches(self, bundle: MediaBundle) -> bool:
        if not self.kinds:
            return True
        source_kinds = getattr(bundle, "publication_kinds", ()) or tuple(asset.kind for asset in bundle.items("album"))
        if source_kinds != self.kinds:
            return False
        ids = getattr(bundle, "publication_ids", ())
        if self.identity and ids:
            return child_fingerprint(ids) == self.identity
        return True

    def check(self, bundle: MediaBundle) -> None:
        if not self.matches(bundle):
            raise incomplete_album()
