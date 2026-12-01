#!/usr/bin/env python3
"""Load numbers for the hourly contact sync and for messages in claimed chats, on generated data.

    python scripts/measure_sync_load.py [--claims 1200] [--root PATH]

Runs against the code in --root (default: this repository), so the same script measures an older
version when --root points at a checkout of it. A fake core (tests/fake_core.py) answers and counts
the RPC calls; database connections are counted at database.get_connection(); CPU time is
time.process_time() of the pass."""
import argparse
import importlib.util
import os
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

here = os.path.dirname(os.path.abspath(__file__))
parser = argparse.ArgumentParser()
parser.add_argument("--claims", type=int, default=1200)
parser.add_argument("--messages", type=int, default=1000)
parser.add_argument("--root", default=os.path.dirname(here))
args = parser.parse_args()

root = os.path.abspath(args.root)
sys.path.insert(0, root)
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "measure.db")

spec = importlib.util.spec_from_file_location("fake_core", os.path.join(os.path.dirname(here), "tests", "fake_core.py"))
fake_core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fake_core)

import commands  # noqa: E402
import contact_sync  # noqa: E402
import database  # noqa: E402
import dc_fingerprint  # noqa: E402

VERSION = commands.VERSION


class Counter:
    def __init__(self):
        self.opened = 0
        self._real = database.get_connection

    def __call__(self):
        self.opened += 1
        return self._real()


def measure(label, fn, bot):
    bot.rpc.calls.clear()
    counter = Counter()
    with patch.object(database, "get_connection", counter):
        start = time.process_time()
        result = fn()
        cpu = time.process_time() - start
    print(
        f"{label:<46} rpc={bot.rpc.total:>6}  db_connections={counter.opened:>5}  cpu={cpu * 1000:>8.1f} ms  "
        f"result={result}  {dict(bot.rpc.calls)}"
    )


n = args.claims
database.init_db()
for i in range(n):
    database.claim_username(f"user{i}", fake_core.stale_link(i), str(fake_core.chat_id(i)))
bot = fake_core.fake_bot(n)
dc_fingerprint.forget_self_fingerprint()

print(f"deltachat_username {VERSION}, {n} personal claims, root={root}")
measure("hourly sync, first pass (every link stale)", lambda: contact_sync.sync_all_claims(bot, 1), bot)
measure("hourly sync, next pass (nothing changed)", lambda: contact_sync.sync_all_claims(bot, 1), bot)
measure("hourly sync, next pass (nothing changed)", lambda: contact_sync.sync_all_claims(bot, 1), bot)

# Messages: the sender is the claim's owner, as on the event thread. The running bot has the admin
# cache on; the old code has no such switch.
if hasattr(database, "enable_config_cache"):
    database.enable_config_cache()
database.set_admin_email("admin@example.net")
database.set_admin_fingerprint("DEC0E8D11FC4686F2C715C56F8C9AD699BC19AD8")


def messages(chats: int):
    def run():
        for k in range(args.messages):
            i = k % chats
            event = SimpleNamespace(
                msg=SimpleNamespace(is_info=False, chat_id=fake_core.chat_id(i), from_id=fake_core.contact_id(i))
            )
            commands.on_new_message(msg_bot, 1, event)
        return f"{args.messages} messages"
    return run


msg_bot = fake_core.fake_bot(n)
measure(f"{args.messages} messages in 1 claimed chat", messages(1), msg_bot)
msg_bot = fake_core.fake_bot(n)
if hasattr(contact_sync, "_last_message_sync"):
    contact_sync._last_message_sync.clear()
measure(f"{args.messages} messages, 1 each in {min(n, args.messages)} claimed chats", messages(min(n, args.messages)), msg_bot)
