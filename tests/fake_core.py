"""A fake Delta Chat core that counts RPC calls, for the load tests and tests/../scripts/measure_sync_load.py.

It answers the calls the bot makes about contacts and chats, for N contacts that each have a 1:1 chat,
and works with the old (v1.18.3) and the new code alike, so the same test can run against both."""
import logging
from collections import Counter
from types import SimpleNamespace

SELF_FP = "D58B5E6C55482F94F9F5B84B6FB9FE3AD2658082"
SELF_INVITE = f"https://i.delta.chat/#{SELF_FP}&v=3&i=selftoken&s=selfauth&a=bot%40example.org"


def fp_of(i: int) -> str:
    return format(i + 1, "040X")


def contact_id(i: int) -> int:
    return 100 + i


def chat_id(i: int) -> int:
    return 5000 + i


def stale_link(i: int) -> str:
    """The link as claimed some time ago: right key, old name and address."""
    return f"https://i.delta.chat/#{fp_of(i)}&v=3&i=tok{i}&s=auth{i}&a=old{i}%40old.example&n=Old+{i}"


class FakeRpc:
    def __init__(self, n: int):
        self.n = n
        self.calls = Counter()

    def _count(self, name):
        self.calls[name] += 1

    @property
    def total(self) -> int:
        return sum(self.calls.values())

    def _index(self, cid):
        return cid - 100

    def _contact(self, cid):
        i = self._index(cid)
        return SimpleNamespace(
            id=cid, address=f"user{i}@example.net", auth_name=f"User {i}", name="", display_name=f"User {i}",
            is_key_contact=True, is_bot=False,
        )

    def get_contact(self, accid, cid):
        self._count("get_contact")
        return self._contact(cid)

    def get_contacts_by_ids(self, accid, ids):
        self._count("get_contacts_by_ids")
        return {str(c): self._contact(c) for c in ids}

    def get_contact_encryption_info(self, accid, cid):
        self._count("get_contact_encryption_info")
        i = self._index(cid)
        return (
            f"Messages are end-to-end encrypted.\nFingerprints:\n\nMe:\n{SELF_FP}\n\nUser {i}:\n{fp_of(i)}\n\n"
            f"Relays:\nuser{i}@example.net"
        )

    def get_basic_chat_info(self, accid, cid):
        self._count("get_basic_chat_info")
        return SimpleNamespace(chat_type="Single", id=cid)

    def get_full_chat_by_id(self, accid, cid):
        self._count("get_full_chat_by_id")
        return SimpleNamespace(chat_type="Single", id=cid, contact_ids=[1, cid - 5000 + 100])

    def get_chat_contacts(self, accid, cid):
        self._count("get_chat_contacts")
        return [1, cid - 5000 + 100]

    def get_chat_securejoin_qr_code(self, accid, cid):
        self._count("get_chat_securejoin_qr_code")
        return SELF_INVITE

    def send_msg(self, accid, cid, data):
        self._count("send_msg")


def fake_bot(n: int):
    bot = SimpleNamespace(rpc=FakeRpc(n), logger=logging.getLogger("fake_core"))
    return bot
