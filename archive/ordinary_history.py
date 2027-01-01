"""Optional short-lived read cache. Vault remains the only source of truth."""

import asyncio
import base64
import hashlib
import secrets
from collections import OrderedDict

from aiohttp import web

from archive.account_actions import SETTINGS, _get
from archive.private_vault_enrollment import VaultAccessDenied

PATH = "/api/private-vault/v2/timeline/cache"
PROTOCOL = "threaddock.account.history-cache.v1"
MAX_BYTES = 512 * 1024
MAX_RESIDENT = 16 * 1024 * 1024
LIFETIME = 900


class OrdinaryHistory:
    """No separate listing or lookup API. Only authorized page rows can hit."""

    def __init__(self, repository):
        self.repository = repository
        self.secrets = OrderedDict()
        self.entries = OrderedDict()
        self.pending = OrderedDict()
        self.previews = OrderedDict()
        self.size = 0

    def _mode(self, owner):
        return (_get(self.repository.db, SETTINGS + str(owner)) or {}).get("ordinary")

    def _discard(self, key):
        data, timer = self.entries.pop(key)
        timer.cancel()
        self.size -= len(data)

    def _drop_preview(self, key):
        previous = self.previews.pop(key, None)
        if previous:
            previous[1].cancel()

    def clear_previews(self, owner):
        for key in list(self.previews):
            if key[0] == owner:
                self._drop_preview(key)

    def observe_edit(self, owner, ref, previous, text, now):
        """Disposable excerpts only while this owner allows visible ordinary-mode notices."""
        if not (mode := self._mode(owner)):
            return None
        before = self.previews.get((owner, mode, previous))
        key = (owner, mode, ref)
        ttl = LIFETIME if ref.expires_at is None else min(LIFETIME, ref.expires_at - now)
        if ttl > 0:
            while len(self.previews) >= 1024:
                self._drop_preview(next(iter(self.previews)))
            self._drop_preview(key)
            timer = asyncio.get_running_loop().call_later(ttl, self._drop_preview, key)
            self.previews[key] = (text[:500], timer)
        return before[0] if before else None

    def clear_all(self):
        for key in list(self.previews):
            self._drop_preview(key)
        for key in list(self.entries):
            self._discard(key)
        self.secrets.clear()
        self.pending.clear()

    def clear(self, owner):
        self.clear_previews(owner)
        self.secrets.pop(owner, None)
        for key in list(self.entries):
            if key[0] == owner:
                self._discard(key)
        for ticket, (scope, *_) in list(self.pending.items()):
            if scope.owner_id == owner:
                del self.pending[ticket]

    def page(self, actor, scope, rows, now):
        mode = self._mode(actor.owner_id)
        if not mode:
            return {}
        if scope.owner_id not in self.secrets:
            if len(self.secrets) >= 128:
                self.clear(next(iter(self.secrets)))
            self.secrets[scope.owner_id] = secrets.token_hex(32)
        secret = self.secrets[scope.owner_id]
        hits, missing = {}, {}
        budget = MAX_BYTES
        for row in rows:
            ref = row["ref"]
            name = ref["record_id"]
            digest = hashlib.sha256(row["ciphertext"].encode("ascii")).digest()
            key = (scope.owner_id, mode, scope, name, digest)
            if key in self.entries:
                data, _ = self.entries[key]
                if len(data) <= budget:
                    # The client signs this binding when opening the original.
                    # Retain the original byte charge for the window budget.
                    hits[name] = base64.b64encode(data).decode("ascii")
                    row["ciphertext"] = f"cached:{len(row['ciphertext'])}:{digest.hex()}"
                    self.entries.move_to_end(key)
                    budget -= len(data)
            else:
                missing[name] = (key, ref["expires_at"])
        ticket = None
        if missing:
            while len(self.pending) >= 64:
                self.pending.popitem(last=False)
            ticket = secrets.token_hex(24)
            self.pending[ticket] = (scope, actor.session_hash, mode, now + 60, missing)
        return {"ordinary": {"consent": mode, "ticket": ticket, "hits": hits, "key": secret}}

    def accept(self, actor, scope, body, now):
        token, rows = body["ticket"], body["rows"]
        if not isinstance(token, str) or not isinstance(rows, dict):
            raise web.HTTPBadRequest()
        pending = self.pending.get(token)
        if not pending or pending[:3] != (scope, actor.session_hash, self._mode(actor.owner_id)) or pending[3] <= now:
            raise VaultAccessDenied("Stale history cache request")
        del self.pending[token]
        missing = pending[4]
        if not rows.keys() <= missing.keys() or not all(isinstance(v, str) and len(v) <= 65536 for v in rows.values()):
            raise web.HTTPBadRequest()
        for name, value in rows.items():
            key, expiry = missing[name]
            ttl = min(LIFETIME, expiry - now) if expiry is not None else LIFETIME
            if ttl <= 0 or key in self.entries:
                continue
            try:
                data = base64.b64decode(value, validate=True)
            except ValueError:
                continue
            if len(data) < 12 + 16 + 64:
                continue
            while self.size + len(data) > MAX_RESIDENT or len(self.entries) >= 8192:
                self._discard(next(iter(self.entries)))
            timer = asyncio.get_running_loop().call_later(ttl, self._discard, key)
            self.entries[key] = (data, timer)
            self.size += len(data)
