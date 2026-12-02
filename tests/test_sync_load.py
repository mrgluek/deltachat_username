"""Load gate for the hourly contact sync (audit finding M4): the number of RPC calls and database
connections of one pass must not grow with five calls per claim.

Written to run against v1.18.3 too (only claim_username and sync_all_claims are used), where the
bounds below are broken: 5 RPC calls per claim and one connection per changed claim."""
import math
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["DB_PATH"] = tmp_db.name

import contact_sync
import database
import dc_fingerprint

from tests import fake_core

N = 1200


def seed(n):
    database.init_db()
    conn = database.get_connection()
    conn.execute("DELETE FROM usernames")
    conn.commit()
    conn.close()
    for i in range(n):
        database.claim_username(f"user{i}", fake_core.stale_link(i), str(fake_core.chat_id(i)))


class CountingConnections:
    def __init__(self):
        self.opened = 0
        self._real = database.get_connection

    def __call__(self):
        self.opened += 1
        return self._real()


class TestSyncScale(unittest.TestCase):
    def setUp(self):
        dc_fingerprint.forget_self_fingerprint()
        seed(N)
        self.bot = fake_core.fake_bot(N)

    def run_pass(self):
        counter = CountingConnections()
        with patch.object(database, "get_connection", counter):
            changed = contact_sync.sync_all_claims(self.bot, 1)
        return changed, counter.opened

    def test_first_pass_updates_every_claim_within_the_bounds(self):
        changed, connections = self.run_pass()
        self.assertEqual(changed, N)
        # old claims have to be resolved to their chat's contact once (2 calls), then key+relays (1) and the
        # contact batch; v1.18.3 needs 5 per claim
        self.assertLessEqual(self.bot.rpc.total, 3 * N + 50, dict(self.bot.rpc.calls))
        self.assertLessEqual(connections, 6)
        link = database.get_username_claim("user7")["invite_link"]
        self.assertIn("a=user7%40example.net", link)

    def test_steady_state_pass_costs_one_key_check_per_claim(self):
        self.run_pass()
        self.bot.rpc.calls.clear()
        changed, connections = self.run_pass()
        self.assertEqual(changed, 0)
        batches = math.ceil(N / contact_sync.CONTACT_BATCH) if hasattr(contact_sync, "CONTACT_BATCH") else 0
        self.assertLessEqual(self.bot.rpc.total, N + batches + 5, dict(self.bot.rpc.calls))
        self.assertEqual(self.bot.rpc.calls["get_contact"], 0)
        self.assertEqual(self.bot.rpc.calls["get_basic_chat_info"], 0)
        self.assertEqual(self.bot.rpc.calls["get_full_chat_by_id"], 0)
        self.assertLessEqual(connections, 3)


if __name__ == "__main__":
    unittest.main()
