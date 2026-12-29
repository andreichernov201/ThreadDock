"""Owner, retention and erasure boundaries of the optional in-memory cache."""

import base64
import json
import sqlite3
import unittest
from collections import namedtuple
from types import SimpleNamespace

from aiohttp import web

from archive.account_actions import SETTINGS
from archive.ordinary_history import OrdinaryHistory
from archive.private_vault_enrollment import VaultAccessDenied

Scope = namedtuple("Scope", "owner_id epoch erasure")


class HistoryCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")
        self.cache = OrdinaryHistory(SimpleNamespace(db=db))
        self.addCleanup(self.cache.clear_all)
        self.actor = SimpleNamespace(owner_id=1, session_hash="first")
        self.scope = Scope(1, 1, 1)
        self.rows = [{"ref": {"record_id": "row", "expires_at": 200}, "ciphertext": "first"}]
        self.data = base64.b64encode(bytes(110)).decode()

    def enable(self):
        db = self.cache.repository.db
        db.execute("INSERT INTO state VALUES (?,?)", (SETTINGS + "1", json.dumps({"ordinary": "confirmed"})))
        return self.cache.page(self.actor, self.scope, self.rows, 100)["ordinary"]["ticket"]

    async def test_bound_to_authorized_page_session_and_erasure_scope(self):
        self.assertEqual(self.cache.page(self.actor, self.scope, self.rows, 100), {})
        body = {"ticket": self.enable(), "rows": {"row": self.data}}
        for scope in (Scope(2, 1, 1), Scope(1, 2, 1), Scope(1, 1, 2)):
            with self.assertRaises(VaultAccessDenied):
                self.cache.accept(self.actor, scope, body, 101)
        with self.assertRaises(VaultAccessDenied):
            self.cache.accept(SimpleNamespace(owner_id=1, session_hash="other"), self.scope, body, 101)
        self.cache.accept(self.actor, self.scope, body, 101)
        with self.assertRaises(VaultAccessDenied):
            self.cache.accept(self.actor, self.scope, body, 102)
        self.assertEqual(self.cache.page(self.actor, self.scope, self.rows, 102)["ordinary"]["hits"], body["rows"])
        self.assertFalse(self.cache.page(self.actor, Scope(1, 1, 2), self.rows, 102)["ordinary"]["hits"])
        self.rows[0]["ciphertext"] = "changed"
        self.assertFalse(self.cache.page(self.actor, self.scope, self.rows, 102)["ordinary"]["hits"])
        self.cache.clear(1)
        self.assertFalse(self.cache.entries or self.cache.secrets or self.cache.pending or self.cache.size)

    async def test_expiry_unknown_rows_and_invalidation(self):
        self.rows[0]["ref"]["expires_at"] = 101
        self.cache.accept(self.actor, self.scope, {"ticket": self.enable(), "rows": {"row": self.data}}, 101)
        self.assertFalse(self.cache.entries)
        ticket = self.cache.page(self.actor, self.scope, self.rows, 100)["ordinary"]["ticket"]
        with self.assertRaises(web.HTTPBadRequest):
            self.cache.accept(self.actor, self.scope, {"ticket": ticket, "rows": {"other": self.data}}, 100)
        ticket = self.cache.page(self.actor, self.scope, self.rows, 100)["ordinary"]["ticket"]
        self.cache.clear_all()
        with self.assertRaises(VaultAccessDenied):
            self.cache.accept(self.actor, self.scope, {"ticket": ticket, "rows": {"row": self.data}}, 100)
