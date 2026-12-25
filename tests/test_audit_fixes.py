"""Tests for the fixes of the v1.18.3 audit (v1.19.0). Each security test is written so that it fails
on v1.18.3: see the finding named in its docstring."""
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ.setdefault("DB_PATH", tmp_db.name)
os.environ["INVITE_BASE_URL"] = "https://i.delta.chat/#"

import commands
import contact_sync
import database
import dc_fingerprint
import dc_helpers
import identicon
import security
from fastapi.testclient import TestClient
from web.routes import app

SELF_FP = "D58B5E6C55482F94F9F5B84B6FB9FE3AD2658082"
SELF_INVITE = f"https://i.delta.chat/#{SELF_FP}&v=3&i=selftoken&s=selfauth&a=bot%40example.org"
ADMIN_FP = "DEC0E8D11FC4686F2C715C56F8C9AD699BC19AD8"
ADMIN_ADDR = "admin@example.net"
ALICE_FP = "0ECC037BAD768C41CA99B1F5F0B80E7D5DB13122"
EVE_FP = "AAAA037BAD768C41CA99B1F5F0B80E7D5DB1AAAA"


def enc_info(fp):
    return (f"Messages are end-to-end encrypted.\nFingerprints:\n\nMe:\n{SELF_FP}\n\nThem:\n{fp}\n\n"
            "Relays:\nrelay@example.net")


class World:
    """contacts: id -> (address, fingerprint or None, name). group_chats: ids of group chats."""

    def __init__(self, contacts, group_chats=()):
        self.contacts = contacts
        self.group_chats = set(group_chats)
        self.bot = MagicMock()
        rpc = self.bot.rpc
        rpc.get_contact.side_effect = self._contact
        rpc.get_contact_encryption_info.side_effect = self._info
        rpc.get_chat_securejoin_qr_code.return_value = SELF_INVITE
        rpc.get_basic_chat_info.side_effect = lambda acc, chat: SimpleNamespace(
            chat_type="Group" if chat in self.group_chats else "Single")

    def _contact(self, accid, cid):
        addr, fp, name = self.contacts[cid]
        return SimpleNamespace(address=addr, auth_name=name, name="", display_name=name or addr,
                               is_key_contact=fp is not None, is_bot=False)

    def _info(self, accid, cid):
        fp = self.contacts[cid][1]
        return enc_info(fp) if fp else "No encryption."

    def event(self, chat_id, from_id, payload="", text=""):
        return SimpleNamespace(msg=SimpleNamespace(chat_id=chat_id, from_id=from_id, is_info=False, text=text),
                               payload=payload, command="")

    def sent(self):
        return [c.args[2].text for c in self.bot.rpc.send_msg.call_args_list]

    def last(self):
        return self.sent()[-1]


def reset_state():
    database.init_db()
    conn = database.get_connection()
    for table in ("usernames", "config", "pending_usernames", "released_names"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    conn.close()
    database.invalidate_config_cache()
    dc_fingerprint.forget_self_fingerprint()
    dc_helpers.clear_command_limits()
    commands._link_limiter.clear()
    commands._new_name_limiter.clear()
    commands._new_name_log.clear()
    security.clear_rate_limits()
    identicon.clear_png_cache()


def alice_link(name="Alice", addr="alice@example.net", fp=ALICE_FP):
    from urllib.parse import quote_plus
    return f"https://i.delta.chat/#{fp}&v=3&i=inv&s=auth&a={quote_plus(addr)}&n={quote_plus(name)}"


class TestAdminCheck(unittest.TestCase):
    """H1"""

    def setUp(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        database.set_admin_fingerprint(ADMIN_FP)

    def test_address_match_with_another_key_is_not_admin(self):
        # someone registered the admin's old address and has their own key
        w = World({7: (ADMIN_ADDR, EVE_FP, "Eve")})
        self.assertFalse(dc_helpers._is_dc_admin(w.bot, 1, 7))

    def test_address_match_without_any_key_is_not_admin(self):
        w = World({7: (ADMIN_ADDR, None, "Eve")})
        self.assertFalse(dc_helpers._is_dc_admin(w.bot, 1, 7))

    def test_pinned_key_is_admin_whatever_the_address(self):
        w = World({7: ("new-address@example.org", ADMIN_FP, "Admin")})
        self.assertTrue(dc_helpers._is_dc_admin(w.bot, 1, 7))

    def test_inviteurl_and_other_admin_commands_refuse_the_address_squatter(self):
        w = World({7: (ADMIN_ADDR, EVE_FP, "Eve")})
        commands.inviteurl_command(w.bot, 1, w.event(70, 7, "https://evil.example/#"))
        self.assertIn("only for the administrator", w.last())
        self.assertNotEqual(database.get_config("invite_base_url"), "https://evil.example/#")
        commands.addtransport_command(w.bot, 1, w.event(70, 7, "DCACCOUNT:evil.example"))
        w.bot.rpc.add_transport_from_qr.assert_not_called()

    def test_email_only_setup_pins_the_key_of_the_first_encrypted_message(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        w = World({7: (ADMIN_ADDR, ADMIN_FP, "Admin"), 8: ("other@example.net", EVE_FP, "Eve")})
        self.assertFalse(dc_helpers._is_dc_admin(w.bot, 1, 8))  # other address: nothing
        self.assertIsNone(database.get_admin_fingerprint())
        self.assertTrue(dc_helpers._is_dc_admin(w.bot, 1, 7))
        self.assertEqual(database.get_admin_fingerprint(), ADMIN_FP)
        # from now on the address is worthless
        w2 = World({9: (ADMIN_ADDR, EVE_FP, "Eve")})
        self.assertFalse(dc_helpers._is_dc_admin(w2.bot, 1, 9))

    def test_email_only_setup_without_a_key_is_not_admin_yet(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        w = World({7: (ADMIN_ADDR, None, "Admin")})
        self.assertFalse(dc_helpers._is_dc_admin(w.bot, 1, 7))

    def test_initadmin_cannot_replace_a_pinned_key_when_no_address_is_stored(self):
        reset_state()
        database.set_admin_fingerprint(ADMIN_FP)  # set_admin.py --fingerprint
        w = World({7: ("eve@example.net", EVE_FP, "Eve")})
        commands.initadmin_command(w.bot, 1, w.event(70, 7))
        self.assertEqual(database.get_admin_fingerprint(), ADMIN_FP)
        self.assertIsNone(database.get_admin_email())
        # the real admin can add the address
        w2 = World({8: ("admin@new.example", ADMIN_FP, "Admin")})
        commands.initadmin_command(w2.bot, 1, w2.event(80, 8))
        self.assertEqual(database.get_admin_email(), "admin@new.example")

    def test_initadmin_does_not_tell_a_stranger_the_admin_address(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        w = World({7: ("eve@example.net", EVE_FP, "Eve")})
        commands.initadmin_command(w.bot, 1, w.event(70, 7))
        self.assertNotIn(ADMIN_ADDR, w.last())
        self.assertIsNone(database.get_admin_fingerprint())

    def test_initadmin_with_the_address_pins_the_key_only_when_there_is_one(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        w = World({7: (ADMIN_ADDR, None, "Admin")})
        commands.initadmin_command(w.bot, 1, w.event(70, 7))
        self.assertIsNone(database.get_admin_fingerprint())
        self.assertFalse(dc_helpers._is_dc_admin(w.bot, 1, 7))
        w = World({7: (ADMIN_ADDR, ADMIN_FP, "Admin")})
        commands.initadmin_command(w.bot, 1, w.event(70, 7))
        self.assertEqual(database.get_admin_fingerprint(), ADMIN_FP)

    def test_production_state_keeps_working(self):
        # email + fingerprint already stored, the admin writes from the stored address with the stored key
        w = World({7: (ADMIN_ADDR, ADMIN_FP, "Admin")})
        self.assertTrue(dc_helpers._is_dc_admin(w.bot, 1, 7))
        commands.inviteurl_command(w.bot, 1, w.event(70, 7, "https://i.example.org/#"))
        self.assertEqual(database.get_config("invite_base_url"), "https://i.example.org/#")


class TestLinkOwnership(unittest.TestCase):
    """M1, M5"""

    def setUp(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        database.set_admin_fingerprint(ADMIN_FP)
        self.world = World({
            10: ("alice@example.net", ALICE_FP, "Alice"),
            11: ("eve@evil.example", EVE_FP, "Eve"),
            7: (ADMIN_ADDR, ADMIN_FP, "Admin"),
        })

    def link(self, chat, sender, payload, w=None):
        w = w or self.world
        commands.link_command(w.bot, 1, w.event(chat, sender, payload))
        return w.last()

    def test_a_link_with_somebody_elses_key_is_refused(self):
        # M1: Eve types her own key but Alice's... or the reverse: a link that is not the sender's
        reply = self.link(110, 11, f"mychoice {alice_link()}")
        self.assertIn("not yours", reply)
        self.assertIsNone(database.get_username_claim("mychoice"))

    def test_name_and_address_come_from_the_contact_not_from_the_text(self):
        spoof = ("https://i.delta.chat/#" + EVE_FP + "&v=3&i=inv&s=auth&a=support%40delta.chat&n=Delta+Chat+Support")
        reply = self.link(110, 11, f"helpdesk {spoof}")
        self.assertIn("Done", reply)
        claim = database.get_username_claim("helpdesk")
        meta = identicon.parse_invite_metadata(claim["invite_link"])
        self.assertEqual(meta["fingerprint"], EVE_FP)
        self.assertNotIn("support@delta.chat", claim["invite_link"].replace("%40", "@"))
        self.assertEqual(meta["email"], "relay@example.net")  # from the key's relay list
        self.assertEqual(meta["display_name"], "Eve")
        self.assertEqual(claim["verified"], 1)
        self.assertEqual(claim["owner_fingerprint"], EVE_FP)

    def test_a_group_link_in_a_private_chat_has_its_inviter_data_replaced_too(self):
        link = alice_link(fp=EVE_FP, name="Delta Chat Support", addr="support@delta.chat") + "&g=Official+Group&x=abc"
        self.link(110, 11, f"officialgrp {link}")
        claim = database.get_username_claim("officialgrp")
        self.assertNotIn("support%40delta.chat", claim["invite_link"])
        self.assertIn("n=Eve", claim["invite_link"])

    def test_reserved_names_are_for_the_admin(self):
        self.assertIn("reserved", self.link(110, 11, f"support {alice_link(fp=EVE_FP)}"))
        self.assertIsNone(database.get_username_claim("support"))
        self.assertIn("Done", self.link(70, 7, f"support {alice_link(fp=ADMIN_FP)}"))
        self.assertEqual(database.get_username_claim("support")["verified"], 1)

    def test_a_member_cannot_put_a_text_link_on_a_group(self):
        w = World({11: ("eve@evil.example", EVE_FP, "Eve")}, group_chats={300})
        commands.link_command(w.bot, 1, w.event(300, 11, f"grp {alice_link(fp=EVE_FP)}"))
        self.assertIn("without a link", w.last())
        self.assertIsNone(database.get_username_claim("grp"))
        commands.link_command(w.bot, 1, w.event(300, 11, "grp"))
        claim = database.get_username_claim("grp")
        self.assertEqual((claim["verified"], claim["owner_kind"], claim["owner_fingerprint"]), (1, "group", EVE_FP))

    def test_unverified_claims_are_not_given_to_other_bots(self):
        database.claim_username("legacy", alice_link(), "55")  # verified defaults to 0, like an old row
        client = TestClient(app)
        self.assertEqual(client.get("/api/username/legacy").status_code, 404)
        database.claim_username("good", alice_link(), "56", verified=True)
        data = client.get("/api/username/good").json()
        # the fields Bouncer reads
        self.assertEqual(set(data), {"username", "type", "arcanechat_only", "display_name", "url", "invite_link"})
        self.assertTrue(data["invite_link"].startswith("https://i.delta.chat/#"))

    def test_the_card_says_verified_only_for_verified_claims(self):
        meta = identicon.parse_invite_metadata(alice_link(), verified=False)
        self.assertNotIn("Verified", identicon.generate_svg_card("alice", meta))
        meta = identicon.parse_invite_metadata(alice_link(), verified=True)
        self.assertIn("Verified invite short link", identicon.generate_svg_card("alice", meta))

    def test_same_chat_id_with_another_key_cannot_take_over_or_unlink(self):
        # M5: the core database was recreated; chat 110 now belongs to somebody else
        self.link(110, 10, f"alicename {alice_link()}")
        self.assertEqual(database.get_username_claim("alicename")["owner_fingerprint"], ALICE_FP)
        reply = self.link(110, 11, f"alicename {alice_link(fp=EVE_FP)}")
        self.assertIn("already taken", reply)
        self.assertEqual(identicon.parse_invite_metadata(database.get_username_claim("alicename")["invite_link"])["fingerprint"], ALICE_FP)
        commands.unlink_command(self.world.bot, 1, self.world.event(110, 11))
        self.assertIsNotNone(database.get_username_claim("alicename"))
        self.assertIn("don't have", self.world.last())
        # the stranger does not see it as theirs either
        commands.username_command(self.world.bot, 1, self.world.event(110, 11))
        self.assertIn("don't have a registered username", self.world.last())
        # the owner can
        commands.unlink_command(self.world.bot, 1, self.world.event(110, 10))
        self.assertIsNone(database.get_username_claim("alicename"))

    def test_claims_of_another_account_with_the_same_chat_id_are_not_seen(self):
        database.claim_username("acc2name", alice_link(), "12", verified=True, owner_kind="contact",
                                owner_fingerprint=ALICE_FP, owner_account_id=2)
        self.assertIsNone(database.get_username_by_chat("12", account_id=1))
        self.assertIsNotNone(database.get_username_by_chat("12", account_id=2))
        self.assertIsNone(database.unlink_chat_username("12", account_id=1))
        self.assertIsNotNone(database.get_username_claim("acc2name"))

    def test_claim_of_the_same_chat_in_another_account_survives_a_new_claim(self):
        database.claim_username("one", alice_link(), "12", verified=True, owner_account_id=2)
        database.claim_username("two", alice_link(), "12", verified=True, owner_account_id=1)
        self.assertIsNotNone(database.get_username_claim("one"))

    def test_old_rows_without_owner_data_keep_working_on_the_chat_id(self):
        database.claim_username("old", alice_link(), "110")
        commands.unlink_command(self.world.bot, 1, self.world.event(110, 10))
        self.assertIsNone(database.get_username_claim("old"))


class TestSquatting(unittest.TestCase):
    """M2"""

    def setUp(self):
        reset_state()
        self.world = World({11: ("eve@evil.example", EVE_FP, "Eve")}, group_chats={300, 301, 302, 303, 304})

    def test_one_key_holds_a_few_group_names_only(self):
        for i, chat in enumerate((300, 301, 302)):
            commands.link_command(self.world.bot, 1, self.world.event(chat, 11, f"squat{i}"))
            self.assertIn("Done", self.world.last())
        commands.link_command(self.world.bot, 1, self.world.event(303, 11, "squat3"))
        self.assertIn("limit", self.world.last())
        self.assertIsNone(database.get_username_claim("squat3"))
        # renaming an existing group claim is not a new one
        commands.link_command(self.world.bot, 1, self.world.event(300, 11, "squatnew"))
        self.assertIn("Done", self.world.last())

    def test_link_changes_per_hour_are_limited(self):
        for i in range(commands.LINK_CHANGES_PER_HOUR):
            commands.link_command(self.world.bot, 1, self.world.event(300, 11, f"name{i}"))
            self.assertIn("Done", self.world.last())
        commands.link_command(self.world.bot, 1, self.world.event(300, 11, "onemore"))
        self.assertIn("Too many", self.world.last())

    def test_username_payload_is_not_echoed(self):
        commands.username_command(self.world.bot, 1, self.world.event(300, 11, "<b>buy my coin</b> http://x.example"))
        self.assertNotIn("coin", self.world.last())
        commands.username_command(self.world.bot, 1, self.world.event(300, 11, "nobody extra words"))
        self.assertEqual(self.world.last(), "Username `nobody` is not registered.")

    def test_commands_over_the_budget_are_dropped_in_the_parser(self):
        events = []
        bot = SimpleNamespace(logger=MagicMock(), rpc=MagicMock())

        def parse(accid, event):
            event.command = event.msg.text.split()[0]
            event.payload = ""

        bot._parse_command = parse
        dc_helpers.setup_custom_command_parser(bot, ["user"])
        results = []
        for _ in range(dc_helpers.COMMAND_RATE_LIMIT + 4):
            ev = SimpleNamespace(msg=SimpleNamespace(text="/username", chat_id=5, from_id=11), command="", payload="")
            bot._parse_command(1, ev)
            results.append(ev.command)
        self.assertEqual(results.count("/username"), dc_helpers.COMMAND_RATE_LIMIT)
        # another sender in another chat is not affected
        ev = SimpleNamespace(msg=SimpleNamespace(text="/username", chat_id=6, from_id=12), command="", payload="")
        bot._parse_command(1, ev)
        self.assertEqual(ev.command, "/username")

    def test_the_card_is_rendered_off_the_event_thread(self):
        seen = []
        claim = {"username": "alice", "invite_link": alice_link(), "linked_at": "", "updated_at": "", "verified": 1}
        done = threading.Event()

        def fake_now(*args):
            seen.append(threading.current_thread().name)
            done.set()

        with patch.object(commands, "_send_card_now", fake_now):
            commands._send_username_card_reply(self.world.bot, 1, 300, "alice", claim, "https://deltachat.id")
            self.assertTrue(done.wait(10))
        self.assertTrue(seen[0].startswith("card"), seen)
        self.assertNotEqual(seen[0], threading.current_thread().name)

    def test_a_full_card_queue_answers_with_text(self):
        claim = {"username": "alice", "invite_link": alice_link(), "linked_at": "", "updated_at": "", "verified": 1}
        slots = [commands._card_slots.acquire(blocking=False) for _ in range(commands.CARD_QUEUE_LIMIT + 2)]
        try:
            commands._send_username_card_reply(self.world.bot, 1, 300, "alice", claim, "https://deltachat.id")
            self.assertIn("Username @alice", self.world.last())
        finally:
            for ok in slots:
                if ok:
                    commands._card_slots.release()

    def test_webp_is_cached_and_not_encoded_again(self):
        meta = identicon.parse_invite_metadata(alice_link(), "2026-11-01T00:00:00Z", verified=True)
        first = identicon.get_or_create_card_webp_path("alice", meta, base_url="https://deltachat.id")
        with patch.object(identicon, "generate_og_png_bytes", side_effect=AssertionError("re-rendered")):
            second = identicon.get_or_create_card_webp_path("alice", meta, base_url="https://deltachat.id")
        self.assertEqual(first, second)
        self.assertTrue(os.path.exists(first))


class TestImageEndpoints(unittest.TestCase):
    """M3"""

    def setUp(self):
        reset_state()
        database.claim_username("alice", alice_link(), "55", verified=True)
        self.client = TestClient(app)

    def test_og_png_is_rate_limited_per_client(self):
        codes = [self.client.get("/alice/og.svg").status_code for _ in range(security.IMAGE_RATE_LIMIT_REQUESTS + 5)]
        self.assertEqual(codes.count(200), security.IMAGE_RATE_LIMIT_REQUESTS)
        self.assertEqual(self.client.get("/alice/og.png").status_code, 429)

    def test_etag_gives_304(self):
        first = self.client.get("/alice/og.png")
        self.assertEqual(first.status_code, 200)
        again = self.client.get("/alice/og.png", headers={"If-None-Match": first.headers["etag"]})
        self.assertEqual(again.status_code, 304)

    def test_cache_key_has_the_base_url_and_the_verified_flag(self):
        meta = identicon.parse_invite_metadata(alice_link(), "2026-11-01T00:00:00Z", verified=True)
        a = identicon.card_cache_key("alice", meta, "https://deltachat.id")
        b = identicon.card_cache_key("alice", meta, "https://d.gluek.info")
        meta2 = identicon.parse_invite_metadata(alice_link(), "2026-11-01T00:00:00Z", verified=False)
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, identicon.card_cache_key("alice", meta2, "https://deltachat.id"))
        self.assertNotEqual(
            identicon.generate_og_png_bytes("alice", meta, base_url="https://deltachat.id"),
            identicon.generate_og_png_bytes("alice", meta, base_url="https://d.gluek.info"),
        )

    def test_clearing_one_name_keeps_the_others(self):
        meta = identicon.parse_invite_metadata(alice_link(), "2026-11-01T00:00:00Z", verified=True)
        identicon.generate_og_png_bytes("alice", meta)
        identicon.generate_og_png_bytes("bobby", meta)
        identicon.clear_png_cache("alice")
        self.assertIsNone(identicon._PNG_CACHE.get(identicon.card_cache_key("alice", meta, "https://deltachat.id")))
        self.assertIsNotNone(identicon._PNG_CACHE.get(identicon.card_cache_key("bobby", meta, "https://deltachat.id")))

    def test_cache_holds_more_than_500_names_by_lru_not_flush(self):
        cache = identicon._CardCache(3)
        for n in "abcd":
            cache.put(n, n, b"x")
        self.assertIsNone(cache.get("a"))
        self.assertIsNotNone(cache.get("d"))

    def test_renders_run_at_most_two_at_a_time(self):
        active = [0]
        peak = [0]
        lock = threading.Lock()

        def slow_render(svg, **kwargs):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return b"png"

        meta = identicon.parse_invite_metadata(alice_link(), "2026-11-01T00:00:00Z", verified=True)
        threads = []
        with patch.object(identicon.resvg_py, "svg_to_bytes", slow_render):
            for i in range(10):
                t = threading.Thread(target=identicon.generate_og_png_bytes, args=(f"name{i}", meta))
                threads.append(t)
                t.start()
            for t in threads:
                t.join()
        self.assertLessEqual(peak[0], 2)
        self.assertGreaterEqual(peak[0], 1)


class TestWebLimits(unittest.TestCase):
    """L1, L6"""

    def setUp(self):
        reset_state()

    def request(self, peer, headers=None):
        return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers or {})

    def test_ipv6_clients_share_a_bucket_per_64(self):
        self.assertEqual(security.rate_limit_key("2001:db8:1:2:aaaa::1"), security.rate_limit_key("2001:db8:1:2:bbbb::9"))
        self.assertNotEqual(security.rate_limit_key("2001:db8:1:2::1"), security.rate_limit_key("2001:db8:1:3::1"))
        for i in range(security.RATE_LIMIT_REQUESTS):
            self.assertFalse(security.is_rate_limited(f"2001:db8:1:2::{i + 1}"))
        self.assertTrue(security.is_rate_limited("2001:db8:1:2:ffff::1"))

    def test_forwarding_headers_from_a_public_peer_are_ignored(self):
        req = self.request("203.0.113.9", {"X-Forwarded-For": "198.51.100.1", "X-Real-IP": "198.51.100.2"})
        self.assertEqual(security.get_client_ip(req), "203.0.113.9")

    def test_forwarding_headers_from_the_proxy_are_used(self):
        req = self.request("172.18.0.1", {"X-Forwarded-For": "1.1.1.1, 198.51.100.1"})
        self.assertEqual(security.get_client_ip(req), "198.51.100.1")
        req = self.request("127.0.0.1", {"X-Real-IP": "198.51.100.7"})
        self.assertEqual(security.get_client_ip(req), "198.51.100.7")

    def test_a_dictionary_run_of_names_hits_the_global_404_budget(self):
        client = TestClient(app)
        codes = []
        for i in range(security.NOT_FOUND_GLOBAL_LIMIT + 20):
            security._ip_limiter.clear()  # every request comes from a fresh address
            security._miss_limiter.clear()
            codes.append(client.get(f"/api/username/name{i}").status_code)
        self.assertEqual(codes.count(404), security.NOT_FOUND_GLOBAL_LIMIT)
        self.assertEqual(codes[-1], 429)

    def test_host_header_cannot_set_the_base_url(self):
        database.claim_username("alice", alice_link(), "55", verified=True)
        client = TestClient(app)
        page = client.get("/alice", headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"})
        self.assertNotIn("evil.example", page.text)
        security.clear_rate_limits()
        with patch.dict(os.environ, {"ALLOWED_HOSTS": "second.example"}):
            page = client.get("/alice", headers={"X-Forwarded-Host": "second.example"})
        self.assertIn("://second.example/alice", page.text)


class TestPerMessageCosts(unittest.TestCase):
    """L2, L3"""

    def setUp(self):
        reset_state()

    def test_stats_member_scan_runs_once_an_hour_per_chat(self):
        members = list(range(1, 501))
        bot = SimpleNamespace(logger=MagicMock(), rpc=MagicMock())
        bot.rpc.get_chat_contacts.return_value = members
        bot.rpc.get_contact.return_value = SimpleNamespace(is_bot=False)
        bot.rpc.get_chat.return_value = SimpleNamespace(chat_type="Group")

        def parse(accid, event):
            event.command, event.payload = "/stats", ""

        bot._parse_command = parse
        dc_helpers.setup_custom_command_parser(bot, ["user"])
        for sender in range(50):
            ev = SimpleNamespace(msg=SimpleNamespace(text="/stats", chat_id=9, from_id=100 + sender), command="", payload="")
            bot._parse_command(1, ev)
        # one scan of at most 499 members, not 50
        self.assertLessEqual(bot.rpc.get_contact.call_count, 499)

    def test_admin_config_is_read_from_the_database_once_per_ttl(self):
        database.set_admin_email(ADMIN_ADDR)
        database.set_admin_fingerprint(ADMIN_FP)
        database.enable_config_cache(30)
        try:
            real = database.get_connection
            opened = []
            with patch.object(database, "get_connection", lambda: (opened.append(1), real())[1]):
                for _ in range(100):
                    database.get_admin_email()
                    database.get_admin_fingerprint()
            self.assertLessEqual(len(opened), 2)
            database.set_admin_email("new@example.net")  # a local change is seen at once
            self.assertEqual(database.get_admin_email(), "new@example.net")
        finally:
            database.enable_config_cache(0)

    def test_messages_in_a_claimed_chat_sync_at_most_every_few_minutes(self):
        database.claim_username("alice", alice_link(), "42")
        w = World({10: ("alice@example.net", ALICE_FP, "Alice")})
        contact_sync._last_message_sync.clear()
        for _ in range(200):
            commands.on_new_message(w.bot, 1, SimpleNamespace(msg=SimpleNamespace(is_info=False, chat_id=42, from_id=10)))
        self.assertLessEqual(w.bot.rpc.get_contact.call_count, 1)
        self.assertLessEqual(w.bot.rpc.get_contact_encryption_info.call_count, 1)


class TestDeployFiles(unittest.TestCase):
    """L4, L5"""

    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    def read(self, name):
        with open(os.path.join(self.root, name), encoding="utf-8") as f:
            return f.read()

    def test_container_is_hardened(self):
        compose = self.read("docker-compose.yml")
        for needle in ("read_only: true", "cap_drop", "no-new-privileges:true", "pids: 512", "tmpfs"):
            self.assertIn(needle, compose)
        # Compose v5.7 rejects pids_limit next to deploy.resources.limits.pids
        self.assertNotIn("pids_limit", compose)
        self.assertIn("ALLOWED_HOSTS", compose)
        self.assertIn("TRUSTED_PROXIES", compose)
        dockerfile = self.read("Dockerfile")
        self.assertIn("useradd", dockerfile)
        self.assertIn("setpriv --reuid", self.read("docker-entrypoint.sh"))
        # the entrypoint runs as root without DAC_OVERRIDE: it must be able to reach the mounted account directory
        self.assertIn("chmod 755 /home/app", dockerfile)
        self.assertNotRegex(dockerfile, r"apt-get install[^\n]*\bgit\b")

    def test_requirements_are_pinned_exactly(self):
        for line in self.read("requirements.txt").splitlines():
            line = line.strip()
            if line and not line.startswith(("#", "--")) and not line.startswith(" "):
                self.assertIn("==", line, line)
        self.assertRegex(self.read("Dockerfile"), r"FROM python:3\.11-slim@sha256:[0-9a-f]{64}")

    def test_update_script_can_verify_tags(self):
        self.assertIn("verify-tag", self.read("update.sh"))


if __name__ == "__main__":
    unittest.main()


class TestReviewFindings(unittest.TestCase):
    """Findings of the independent review of the first version of this change."""

    def setUp(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        database.set_admin_fingerprint(ADMIN_FP)
        self.world = World({
            10: ("alice@example.net", ALICE_FP, "Alice"),
            11: ("eve@evil.example", EVE_FP, "Eve"),
            7: (ADMIN_ADDR, ADMIN_FP, "Admin"),
        })

    def test_a_new_claim_in_a_recycled_chat_id_keeps_the_previous_owners_claim(self):
        w = self.world
        commands.link_command(w.bot, 1, w.event(110, 10, f"alicename {alice_link()}"))
        # the core database was recreated: chat 110 now belongs to Eve
        commands.link_command(w.bot, 1, w.event(110, 11, f"evename {alice_link(fp=EVE_FP)}"))
        self.assertIn("Done", w.last())
        self.assertNotIn("Previous username", w.last())
        self.assertIsNotNone(database.get_username_claim("alicename"))
        self.assertIsNotNone(database.get_username_claim("evename"))
        # each sees and manages only their own
        commands.unlink_command(w.bot, 1, w.event(110, 11))
        self.assertIsNone(database.get_username_claim("evename"))
        self.assertIsNotNone(database.get_username_claim("alicename"))
        commands.username_command(w.bot, 1, w.event(110, 10))
        commands._card_executor.submit(lambda: None).result(timeout=30)

    def test_a_strangers_message_does_not_unverify_the_owners_claim(self):
        database.claim_username("alicename", alice_link(), "110", verified=True, owner_kind="contact",
                                owner_fingerprint=ALICE_FP, owner_account_id=1, owner_contact_id=10)
        contact_sync._last_message_sync.clear()
        commands.on_new_message(self.world.bot, 1, SimpleNamespace(msg=SimpleNamespace(is_info=False, chat_id=110, from_id=11)))
        self.assertEqual(database.get_username_claim("alicename")["verified"], 1)

    def test_a_sync_pass_does_not_overwrite_a_claim_that_changed_meanwhile(self):
        # the pass read the row, then the owner re-linked before the write
        row = database.claim_username("alicename", alice_link(name="Old"), "110")
        stale = dict(row)
        database.claim_username("alicename", alice_link(name="Newer"), "110", verified=True)
        changed = database.apply_sync_updates([{
            "username": "alicename", "invite_link": alice_link(name="FromPass"),
            "expect_chat": stale["claimed_by_chat_id"], "expect_link": stale["invite_link"],
        }])
        self.assertEqual(changed, 0)
        self.assertIn("Newer", database.get_username_claim("alicename")["invite_link"])

    def test_one_spammer_does_not_use_up_the_chats_budget(self):
        dc_helpers.clear_command_limits()
        for _ in range(dc_helpers.COMMAND_RATE_LIMIT + 30):
            dc_helpers.command_allowed(1, 5, 11)
        self.assertTrue(dc_helpers.command_allowed(1, 5, 12))

    def test_typed_address_and_relays_do_not_survive_a_link(self):
        typed = alice_link(fp=EVE_FP, addr="support@delta.chat", name="Delta Chat Support") + "&r=ceo%40delta.chat"
        w = World({11: ("eve@evil.example", EVE_FP, "Eve")})
        # the key publishes no relay list: nothing from the text may stay
        w.contacts[11] = ("eve@evil.example", EVE_FP, "Eve")
        w._info = lambda accid, cid: f"Messages are end-to-end encrypted.\nFingerprints:\n\nMe:\n{SELF_FP}\n\nThem:\n{EVE_FP}"
        w.bot.rpc.get_contact_encryption_info.side_effect = w._info
        commands.link_command(w.bot, 1, w.event(110, 11, f"helpdesk {typed}"))
        link = database.get_username_claim("helpdesk")["invite_link"]
        self.assertNotIn("delta.chat%40", link)
        self.assertNotIn("support%40", link)
        self.assertNotIn("ceo", link)
        self.assertIn("a=eve%40evil.example", link)

    def test_sync_resolves_old_rows_to_their_account_and_checks_before_writing(self):
        database.claim_username("alicename", alice_link(), "110")
        w = self.world
        w.bot.rpc.get_full_chat_by_id.return_value = SimpleNamespace(contact_ids=[1, 10])
        w.bot.rpc.get_contacts_by_ids.side_effect = lambda acc, ids: {str(i): w._contact(acc, i) for i in ids}
        with patch("contact_sync._is_private_chat", return_value=True):
            contact_sync.sync_all_claims(w.bot, 3)
        claim = database.get_username_claim("alicename")
        self.assertEqual((claim["owner_account_id"], claim["owner_kind"], claim["verified"]), (3, "contact", 1))

    def test_a_deleted_chat_is_not_looked_up_every_pass(self):
        database.claim_username("gone", alice_link(), "999")
        contact_sync._unresolved_until.clear()
        bot = self.world.bot
        bot.rpc.get_basic_chat_info.side_effect = Exception("no such chat")
        bot.rpc.get_full_chat_by_id.side_effect = Exception("no such chat")
        bot.rpc.get_chat_contacts.side_effect = Exception("no such chat")
        with patch("contact_sync._is_private_chat", side_effect=Exception("no such chat")) as lookup:
            contact_sync.sync_all_claims(bot, 1)
            contact_sync.sync_all_claims(bot, 1)
            contact_sync.sync_all_claims(bot, 1)
        self.assertEqual(lookup.call_count, 1)

    def test_admin_can_verify_an_old_claim_by_hand(self):
        database.claim_username("oldgroup", alice_link(), "55")
        client = TestClient(app)
        self.assertEqual(client.get("/api/username/oldgroup").status_code, 404)
        w = World({11: ("eve@evil.example", EVE_FP, "Eve"), 7: (ADMIN_ADDR, ADMIN_FP, "Admin")})
        commands.verify_command(w.bot, 1, w.event(70, 11, "oldgroup"))
        self.assertIn("only for the administrator", w.last())
        commands.verify_command(w.bot, 1, w.event(70, 7, "oldgroup"))
        self.assertEqual(client.get("/api/username/oldgroup").status_code, 200)

    def test_an_image_request_reads_the_config_at_most_once(self):
        database.claim_username("alice", alice_link(), "55", verified=True)
        database.enable_config_cache(30)
        try:
            client = TestClient(app)
            client.get("/alice/og.svg")  # fills the cache
            real = database.get_connection
            opened = []
            with patch.object(database, "get_connection", lambda: (opened.append(1), real())[1]):
                client.get("/alice/og.svg", headers={"Host": "evil.example"})
            self.assertLessEqual(len(opened), 1)  # the claim lookup; base_url comes from the cache
        finally:
            database.enable_config_cache(0)

    def test_card_cache_eviction_forgets_names(self):
        cache = identicon._CardCache(2)
        for n in "abcde":
            cache.put(n, n, b"x")
        self.assertLessEqual(len(cache._by_name), 2)
        self.assertLessEqual(len(cache._name_of), 2)
