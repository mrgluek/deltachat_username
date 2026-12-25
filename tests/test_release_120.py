"""Tests for v1.20.0: held names, group invite withdrawal, admin names, limits and web settings."""
import itertools
import os
import re
import stat
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# sets up DB_PATH and INVITE_BASE_URL before the bot modules are imported
from test_audit_fixes import (
    ADMIN_ADDR, ADMIN_FP, ALICE_FP, EVE_FP, SELF_FP, SELF_INVITE, World, alice_link, reset_state,
)
from fastapi.testclient import TestClient

import commands
import database
import dc_helpers
import formatting
import identicon
import security
import set_admin
from web.routes import app

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BOB_FP = "BBBB037BAD768C41CA99B1F5F0B80E7D5DB1BBBB"
ALICE, EVE, BOB, ADMIN = 10, 11, 12, 7
ALICE_CHAT, EVE_CHAT, BOB_CHAT, ADMIN_CHAT = 110, 111, 112, 70
GROUP, OTHER_GROUP = 300, 301


def link_of(fp, name="N", addr="n@example.net"):
    return alice_link(name=name, addr=addr, fp=fp)


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


class Case(unittest.TestCase):
    def setUp(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        database.set_admin_fingerprint(ADMIN_FP)
        self.world = World(
            {
                ALICE: ("alice@example.net", ALICE_FP, "Alice"),
                EVE: ("eve@example.org", EVE_FP, "Eve"),
                BOB: ("bob@example.net", BOB_FP, "Bob"),
                ADMIN: (ADMIN_ADDR, ADMIN_FP, "Admin"),
            },
            group_chats={GROUP, OTHER_GROUP},
        )
        self.rpc = self.world.bot.rpc
        self.rpc.check_qr.return_value = {"kind": "withdrawVerifyGroup"}

    def run_command(self, command, chat, sender, payload=""):
        command(self.world.bot, 1, self.world.event(chat, sender, payload))
        return self.world.last()

    def link(self, chat, sender, payload):
        return self.run_command(commands.link_command, chat, sender, payload)

    def unlink(self, chat, sender, payload=""):
        return self.run_command(commands.unlink_command, chat, sender, payload)

    def alice(self, name):
        return self.link(ALICE_CHAT, ALICE, f"{name} {link_of(ALICE_FP)}")

    def eve(self, name):
        return self.link(EVE_CHAT, EVE, f"{name} {link_of(EVE_FP)}")

    def admin(self, name, fp=ADMIN_FP, extra=""):
        return self.link(ADMIN_CHAT, ADMIN, f"{name} {link_of(fp)}{extra}")

    def claim(self, name):
        return database.get_username_claim(name)


class TestHeldNames(Case):
    def test_defaults(self):
        self.assertEqual((database.NAME_HOLD_DAYS, database.NAME_HOLDS_PER_KEY), (30, 5))

    def test_an_unlinked_name_is_kept_for_its_owner(self):
        self.assertIn("Done", self.alice("myname"))
        self.assertIn("unlinked", self.unlink(ALICE_CHAT, ALICE))
        self.assertIn("kept for its previous owner", self.eve("myname"))
        self.assertIsNone(self.claim("myname"))
        self.assertIn("Done", self.alice("myname"))

    def test_a_renamed_name_is_kept_too(self):
        self.alice("firstname")
        self.assertIn("`firstname` was unlinked", self.alice("secondname"))
        self.assertIn("kept for its previous owner", self.eve("firstname"))

    def test_a_group_name_is_kept_for_its_registrant(self):
        self.link(GROUP, ALICE, "ourgroup")
        self.unlink(GROUP, ALICE)
        self.assertIn("kept for its previous owner", self.link(OTHER_GROUP, EVE, "ourgroup"))
        self.assertIn("Done", self.link(OTHER_GROUP, ALICE, "ourgroup"))

    def test_a_name_the_admin_takes_away_is_free_at_once(self):
        self.alice("myname")
        self.unlink(ADMIN_CHAT, ADMIN, "myname")
        self.assertIn("Done", self.eve("myname"))

    def test_the_admin_handing_over_a_group_name_does_not_hold_it(self):
        database.claim_username("oldgroup", link_of(SELF_FP), str(GROUP), owner_kind="group", owner_account_id=1)
        self.unlink(GROUP, ADMIN)
        self.assertIn("Done", self.link(GROUP, EVE, "oldgroup"))

    def test_the_admin_can_free_a_held_name(self):
        self.alice("myname")
        self.unlink(ALICE_CHAT, ALICE)
        self.assertIn("hold on `myname` has been removed", self.unlink(ADMIN_CHAT, ADMIN, "myname"))
        self.assertIn("Done", self.eve("myname"))

    def test_the_admin_can_link_a_held_name(self):
        self.alice("myname")
        self.unlink(ALICE_CHAT, ALICE)
        self.assertIn("Done", self.admin("myname", fp=EVE_FP))

    def test_a_hold_ends(self):
        self.alice("myname")
        self.unlink(ALICE_CHAT, ALICE)
        later = time.time() + database.NAME_HOLD_DAYS * 86400 + 1
        with patch.object(database.time, "time", return_value=later):
            self.assertIn("Done", self.eve("myname"))

    def test_one_key_holds_only_a_few_released_names(self):
        for i in range(database.NAME_HOLDS_PER_KEY + 2):
            self.assertIn("Done", self.alice(f"name{i}x"))
        self.unlink(ALICE_CHAT, ALICE)
        held = [i for i in range(database.NAME_HOLDS_PER_KEY + 2) if database.get_name_hold(f"name{i}x")]
        self.assertEqual(held, list(range(2, database.NAME_HOLDS_PER_KEY + 2)))

    def test_expired_holds_are_cleaned_up(self):
        self.alice("myname")
        self.unlink(ALICE_CHAT, ALICE)
        with patch.object(database.time, "time", return_value=time.time() + 31 * 86400):
            database.cleanup_old_records()
        conn = database.get_connection()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM released_names").fetchone()[0], 0)
        conn.close()


class TestGroupInviteWithdrawal(Case):
    def setUp(self):
        super().setUp()
        # like the core: one group id per group, and a new s= token in every link it makes
        self.tokens = itertools.count()
        self.rpc.get_chat_securejoin_qr_code.side_effect = lambda accid, chat: SELF_INVITE if chat is None else (
            f"https://i.delta.chat/#{SELF_FP}&v=3&x=grp{chat}&i=inv{chat}&s=tok{next(self.tokens)}"
            "&a=bot%40example.org&g=Group"
        )
        self.link(GROUP, ALICE, "ourgroup")

    def withdrawn(self):
        return [c.args for c in self.rpc.set_config_from_qr.call_args_list]

    def test_unlink_withdraws_the_invite(self):
        link = self.claim("ourgroup")["invite_link"]
        self.assertIn("no longer works", self.unlink(GROUP, ALICE))
        self.assertEqual(self.withdrawn(), [(1, formatting.to_official_invite_link(link))])

    def assert_unlinked_and_kept(self, reply, name="ourgroup"):
        self.assertIn("unlinked", reply)
        self.assertNotIn("no longer works", reply)
        self.assertIsNone(self.claim(name))
        self.assertEqual(self.withdrawn(), [])

    def test_the_admin_unlinking_somebody_elses_name_in_the_group_keeps_the_invite(self):
        self.assert_unlinked_and_kept(self.unlink(GROUP, ADMIN))

    def test_the_admin_unlinking_somebody_elses_name_by_name_keeps_the_invite(self):
        self.assert_unlinked_and_kept(self.unlink(ADMIN_CHAT, ADMIN, "ourgroup"))

    def test_handing_over_a_name_without_a_recorded_key_keeps_the_invite(self):
        for sender, chat, payload in ((ADMIN, GROUP, ""), (ADMIN, ADMIN_CHAT, "oldgroup")):
            with self.subTest(payload=payload):
                database.claim_username("oldgroup", self.claim_link(OTHER_GROUP), str(OTHER_GROUP),
                                        owner_kind="group", owner_account_id=1)
                where = OTHER_GROUP if chat == GROUP else chat
                self.assert_unlinked_and_kept(self.unlink(where, sender, payload), "oldgroup")
        self.assertIn("Done", self.link(OTHER_GROUP, EVE, "oldgroup"))

    def test_the_admins_own_group_name_is_withdrawn(self):
        for where, payload in ((OTHER_GROUP, ""), (ADMIN_CHAT, "adminsgroup")):
            with self.subTest(payload=payload):
                self.rpc.set_config_from_qr.reset_mock()
                database.claim_username("adminsgroup", self.claim_link(OTHER_GROUP), str(OTHER_GROUP),
                                        owner_kind="group", owner_fingerprint=ADMIN_FP, owner_account_id=1)
                self.assertIn("no longer works", self.unlink(where, ADMIN, payload))
                self.assertEqual(len(self.withdrawn()), 1)

    def claim_link(self, chat):
        return self.rpc.get_chat_securejoin_qr_code(1, chat)

    def test_a_mirror_domain_link_is_withdrawn_in_its_official_form(self):
        database.set_config("invite_base_url", "https://i.mirror.example/#")
        self.link(GROUP, ALICE, "ourgroup")
        link = self.claim("ourgroup")["invite_link"]
        self.assertIn("mirror.example", link)
        self.unlink(GROUP, ALICE)
        self.assertEqual(self.withdrawn(), [(1, link.replace("i.mirror.example", "i.delta.chat"))])

    def test_a_rename_keeps_the_invite(self):
        self.link(GROUP, ALICE, "newname")
        self.rpc.set_config_from_qr.assert_not_called()

    def test_a_link_the_bot_did_not_issue_is_left_alone(self):
        database.claim_username("custom", link_of(EVE_FP), str(OTHER_GROUP), owner_kind="group",
                                owner_fingerprint=ALICE_FP, owner_account_id=1)
        self.assertIn("unlinked", self.unlink(OTHER_GROUP, ALICE))
        self.rpc.check_qr.assert_not_called()

    def test_a_group_another_name_leads_to_keeps_its_invite(self):
        # the admin's extra name for the same group, then the member links the group again
        alias = self.rpc.get_chat_securejoin_qr_code(1, GROUP)
        self.assertIn("Done", self.link(ADMIN_CHAT, ADMIN, f"alias {alias}"))
        self.link(GROUP, ALICE, "ourgroup")
        self.assertNotEqual(self.claim("ourgroup")["invite_link"], self.claim("alias")["invite_link"])
        self.unlink(GROUP, ALICE)
        self.assertIsNone(self.claim("ourgroup"))
        self.rpc.set_config_from_qr.assert_not_called()

    def test_another_groups_name_does_not_keep_the_invite(self):
        # grp300 is a prefix of grp3001
        other = self.rpc.get_chat_securejoin_qr_code(1, 3001)
        database.claim_username("elsewhere", other, "admin_elsewhere", owner_kind="admin")
        self.unlink(GROUP, ALICE)
        self.assertEqual(len(self.withdrawn()), 1)

    def test_a_link_the_core_would_not_withdraw_is_not_applied(self):
        self.rpc.check_qr.return_value = {"kind": "askVerifyGroup"}
        self.unlink(GROUP, ALICE)
        self.rpc.set_config_from_qr.assert_not_called()

    def test_a_core_error_still_unlinks(self):
        self.rpc.set_config_from_qr.side_effect = RuntimeError("core down")
        self.assertIn("may still work", self.unlink(GROUP, ALICE))
        self.assertIsNone(self.claim("ourgroup"))


class TestAdminNames(Case):
    def test_two_names_for_other_people_both_stay(self):
        self.admin("friendone", fp=ALICE_FP)
        self.admin("friendtwo", fp=EVE_FP)
        self.assertIsNotNone(self.claim("friendone"))
        self.assertIsNotNone(self.claim("friendtwo"))

    def test_updating_the_admins_own_name_keeps_the_other_names(self):
        self.admin("adminme")
        self.admin("friendone", fp=ALICE_FP)
        self.admin("adminme")
        self.assertIsNotNone(self.claim("friendone"))
        self.assertEqual(self.claim("adminme")["claimed_by_chat_id"], str(ADMIN_CHAT))

    def test_a_name_an_older_version_stored_on_the_admin_chat_is_kept(self):
        database.claim_username("oldalias", link_of(ALICE_FP), str(ADMIN_CHAT), verified=True, owner_kind="admin",
                                owner_fingerprint=ADMIN_FP, owner_account_id=1)
        linked_at = self.claim("oldalias")["linked_at"]
        self.admin("adminme")
        kept = self.claim("oldalias")
        self.assertEqual((kept["claimed_by_chat_id"], kept["linked_at"]), ("admin_oldalias", linked_at))

    def test_a_replaced_personal_name_is_reported_and_held(self):
        self.admin("adminme")
        self.assertIn("`adminme` was unlinked", self.admin("adminnew"))
        self.assertEqual(database.get_name_hold("adminme"), ADMIN_FP)

    def test_taking_over_a_name_is_reported(self):
        self.alice("myname")
        self.assertIn("registered to another user", self.admin("myname", fp=EVE_FP))


class TestLimits(Case):
    def test_defaults(self):
        self.assertEqual(dc_helpers.COMMAND_GLOBAL_RATE_LIMIT, 40)
        self.assertEqual(commands.NEW_NAMES_PER_HOUR, 30)

    def test_all_senders_together_have_a_command_budget(self):
        allowed = [dc_helpers.command_allowed(1, 1000 + i, 1000 + i, "/username") for i in range(45)]
        self.assertEqual(allowed.count(True), 40)
        # the admin is still answered, and other bots' commands in a shared group don't count
        self.assertTrue(dc_helpers.command_allowed(1, 1, 1, "/username", is_admin=lambda: True))
        self.assertTrue(dc_helpers.command_allowed(1, 2, 2, "/ban"))

    def test_the_budget_list_has_every_command_of_the_bot(self):
        registered = set(re.findall(r'events\.NewMessage\(command="(/\w+)"\)', read("commands.py")))
        self.assertEqual(registered, set(dc_helpers.BOT_COMMANDS))

    def test_newly_taken_names_have_a_common_budget(self):
        for _ in range(30):
            self.assertTrue(commands._new_name_limiter.hit("new"))
        self.assertIn("Too many new usernames", self.alice("myname"))
        self.assertIsNone(self.claim("myname"))
        self.assertIn("Done", self.admin("adminme"))

    def test_updating_an_own_name_does_not_use_the_common_budget(self):
        self.alice("myname")
        for _ in range(29):
            commands._new_name_limiter.hit("new")
        self.assertIn("Done", self.alice("myname"))

    def use_up_new_names(self):
        while commands._new_name_limiter.hit("new"):
            pass

    def test_taking_back_an_own_released_name_does_not_use_the_common_budget(self):
        self.alice("myname")
        self.unlink(ALICE_CHAT, ALICE)
        self.use_up_new_names()
        self.assertIn("Done", self.alice("myname"))
        self.assertIn("Too many new usernames", self.alice("othername"))

    def test_the_new_name_limit_is_logged_once(self):
        self.use_up_new_names()
        self.alice("oneone")
        self.alice("twotwo")
        warnings = [c.args[0] for c in self.world.bot.logger.warning.call_args_list]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("new usernames", warnings[0])

    def test_the_command_limit_is_logged_once(self):
        logger = MagicMock()
        for i in range(45):
            dc_helpers.command_allowed(1, 1000 + i, 1000 + i, "/username", logger=logger)
        logger.warning.assert_called_once()
        self.assertIn("commands", logger.warning.call_args.args[0])

    def test_the_unknown_name_limit_is_logged_once(self):
        with self.assertLogs("security", "WARNING") as logged:
            for _ in range(security.NOT_FOUND_GLOBAL_LIMIT + 5):
                security.not_found_budget_used()
        self.assertEqual(len(logged.output), 1)

    def test_at_most_fifty_names_are_unlinked_at_once(self):
        self.assertEqual(commands.BULK_UNLINK_LIMIT, 50)
        for i in range(51):
            database.claim_username(f"user{i:02d}", link_of(ALICE_FP), str(2000 + i))
        names = " ".join(f"user{i:02d}" for i in range(51))
        self.assertIn("At most 50", self.unlink(ADMIN_CHAT, ADMIN, names))
        self.assertEqual(database.get_username_count(), 51)
        self.unlink(ADMIN_CHAT, ADMIN, names.rsplit(" ", 1)[0])
        self.assertEqual(database.get_username_count(), 1)

    def test_names_lists_pages_for_the_admin_in_private(self):
        for i in range(120):
            database.claim_username(f"user{i:03d}", link_of(ALICE_FP), str(2000 + i))
        first = self.run_command(commands.names_command, ADMIN_CHAT, ADMIN)
        self.assertIn("120 usernames, page 1 of 2", first)
        self.assertEqual(first.count("\n"), 100)
        self.assertEqual(self.run_command(commands.names_command, ADMIN_CHAT, ADMIN, "2").count("\n"), 20)
        self.assertIn("only for the administrator", self.run_command(commands.names_command, ALICE_CHAT, ALICE))
        self.assertIn("private", self.run_command(commands.names_command, GROUP, ADMIN))

    def test_several_names_are_unlinked_at_once(self):
        self.alice("oneone")
        self.eve("twotwo")
        reply = self.unlink(ADMIN_CHAT, ADMIN, "oneone twotwo nothing")
        self.assertIn("`oneone` has been unlinked", reply)
        self.assertIn("`twotwo` has been unlinked", reply)
        self.assertIn("`nothing` not found", reply)
        self.assertIsNone(self.claim("twotwo"))


class TestCostAtScale(Case):
    """2,000 claims and 1,000 held names: the number of database connections per command stays fixed."""

    def setUp(self):
        super().setUp()
        conn = database.get_connection()
        try:
            conn.executemany(
                "INSERT INTO usernames (username, invite_link, claimed_by_chat_id, updated_at, linked_at,"
                " owner_kind, owner_fingerprint, owner_account_id) VALUES (?, ?, ?, ?, ?, 'contact', ?, 1)",
                [(f"seeded{i}", link_of(f"{i:040X}"), str(10000 + i), "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
                  f"{i:040X}") for i in range(2000)],
            )
            conn.executemany(
                "INSERT INTO released_names VALUES (?, ?, 0, 4000000000)",
                [(f"gone{i}", f"{i:040X}") for i in range(1000)],
            )
            conn.commit()
        finally:
            conn.close()

    def connections(self, action):
        real = database.get_connection
        with patch.object(database, "get_connection", side_effect=real) as counted:
            action()
        return counted.call_count

    def test_commands(self):
        self.assertLessEqual(self.connections(lambda: self.alice("fresh-name")), 20)
        self.assertLessEqual(self.connections(lambda: self.unlink(ALICE_CHAT, ALICE)), 12)
        self.assertLessEqual(self.connections(lambda: self.run_command(commands.names_command, ADMIN_CHAT, ADMIN)), 10)
        names = " ".join(f"seeded{i}" for i in range(commands.BULK_UNLINK_LIMIT))
        self.assertLessEqual(self.connections(lambda: self.unlink(ADMIN_CHAT, ADMIN, names)), 10)
        self.assertIsNone(self.claim("seeded0"))
        self.rpc.check_qr.assert_not_called()

    def test_web_lookups(self):
        database.set_config("base_url", "https://deltachat.id")
        client = TestClient(app)
        paths = (
            "/seeded1", "/seeded1/card", "/seeded1/og.svg", "/seeded1/og.png", "/api/username/seeded1",
            "/nobody", "/nobody/card", "/nobody/og.svg", "/api/username/nobody",
        )
        for path in paths:
            with self.subTest(path=path):
                security.clear_rate_limits()
                self.assertLessEqual(self.connections(lambda: client.get(path)), 4)

    def test_the_minute_cleanup(self):
        def cleanup():  # what bot.py's background worker does every 60 s
            database.flush_transport_stats()
            database.cleanup_old_records()
            security.prune_rate_limits()
            dc_helpers.prune_command_limits()

        for i in range(200):
            database.increment_transport_sent(f"relay{i}@example.net")
        self.assertLessEqual(self.connections(cleanup), 3)


class TestSimilarNames(Case):
    def test_names_that_read_like_a_reserved_one(self):
        for name in ("delta_chat", "deltachat_", "support-team", "admin1", "adm1n", "r00t"):
            with self.subTest(name=name):
                commands._link_limiter.clear()
                self.assertIn("too similar", self.alice(name))
                self.assertIsNone(self.claim(name))

    def test_ordinary_names_are_not_reserved(self):
        for name in ("my_team", "botanist", "alice-42", "helpful", "___"):
            with self.subTest(name=name):
                self.assertFalse(formatting.is_like_reserved_username(name))

    def test_names_that_read_like_somebody_elses(self):
        self.alice("alice")
        for name in ("alice_", "a-lice", "al1ce", "aiice"):
            with self.subTest(name=name):
                self.assertIn("too similar", self.eve(name))
                self.assertIsNone(self.claim(name))

    def test_names_that_read_like_a_held_one(self):
        self.alice("alice")
        self.unlink(ALICE_CHAT, ALICE)
        self.assertIn("too similar", self.eve("alice_"))

    def test_the_owner_may_change_between_their_own_spellings(self):
        self.alice("al_ice")
        self.assertIn("Done", self.alice("alice"))

    def test_existing_similar_names_keep_working(self):
        database.claim_username("bob", link_of(BOB_FP), str(BOB_CHAT), owner_fingerprint=BOB_FP, owner_kind="contact")
        database.claim_username("b0b", link_of(EVE_FP), str(EVE_CHAT), owner_fingerprint=EVE_FP, owner_kind="contact")
        self.assertIn("Done", self.eve("b0b"))
        self.assertEqual(TestClient(app).get("/b0b").status_code, 200)


class TestSubmittedLinks(Case):
    def test_each_parameter_once_and_only_known_ones(self):
        extra = "&a=other%40example.com&n=Other&%72=third%40example.com&utm=x&i=second"
        self.assertIn("Done", self.alice_with(extra))
        stored = self.claim("myname")["invite_link"]
        for absent in ("other", "Other", "third", "%72", "utm", "second"):
            self.assertNotIn(absent, stored)
        keys = [p.split("=")[0] for p in stored.split("&")[1:]]
        self.assertEqual(len(keys), len(set(keys)))

    def alice_with(self, extra):
        return self.link(ALICE_CHAT, ALICE, f"myname {link_of(ALICE_FP)}{extra}")

    def test_an_empty_first_value_does_not_hide_the_real_one(self):
        out = formatting.normalize_invite_link(f"https://i.delta.chat/#{ALICE_FP}&a=&i=1&a=x%40example.net")
        self.assertEqual(out, f"https://i.delta.chat/#{ALICE_FP}&a=x%40example.net&i=1")

    def test_group_parameters_stay(self):
        link = f"https://i.delta.chat/#{ALICE_FP}&v=3&x=grp&j=j&s=s&a=a%40b.example&r=c%40d.example&n=N&g=G&b=B&z=Z"
        self.assertEqual(formatting.normalize_invite_link(link), link)

    def test_long_links_are_refused(self):
        self.assertEqual(formatting.MAX_INVITE_LINK_LENGTH, 1500)
        self.assertIn("too long", self.alice_with("&n=" + "x" * 1500))
        self.assertIsNone(self.claim("myname"))

    def test_a_qr_code_is_built_once_per_link(self):
        database.claim_username("alice", link_of(ALICE_FP, name="QR once"), "55", verified=True)
        formatting.generate_qr_data_uri.cache_clear()
        real = formatting.qrcode.QRCode
        client = TestClient(app)
        with patch.object(formatting.qrcode, "QRCode", side_effect=real) as built:
            for _ in range(3):
                self.assertEqual(client.get("/alice/card").status_code, 200)
        self.assertEqual(built.call_count, 1)


class TestUnknownNameBudget(Case):
    def setUp(self):
        super().setUp()
        database.claim_username("alice", link_of(ALICE_FP), "55", verified=True)
        self.client = TestClient(app, client=("127.0.0.1", 5000))

    def get(self, path, ip):
        security._ip_limiter.clear()  # the per-address page limit is tested elsewhere
        security._image_limiter.clear()
        return self.client.get(path, headers={"X-Forwarded-For": ip}).status_code

    def test_defaults(self):
        self.assertEqual((security.NOT_FOUND_CLIENT_LIMIT, security.NOT_FOUND_CLIENT_WINDOW), (100, 600))

    def test_one_network_past_its_budget_gets_429_for_every_name(self):
        for i in range(100):
            self.assertEqual(self.get(f"/guess{i}", f"198.51.100.{i % 250}"), 404)
        for path in ("/alice", "/alice/card", "/alice/og.svg", "/alice/og.png", "/api/username/alice", "/guess"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, "198.51.100.200"), 429)
        # other networks are not affected
        self.assertEqual(self.get("/alice", "203.0.113.9"), 200)

    def test_the_budget_comes_back(self):
        for i in range(100):
            self.get(f"/guess{i}", "198.51.100.1")
        with patch.object(security._miss_limiter, "window", 0):
            self.assertEqual(self.get("/alice", "198.51.100.1"), 200)

    def test_paths_that_are_no_usernames_do_not_count(self):
        for i in range(120):
            self.get(f"/apple-touch-icon-{i}.png", "198.51.100.1")
        self.assertEqual(self.get("/alice", "198.51.100.1"), 200)

    def test_ipv6_network_is_a_48(self):
        self.assertEqual(security.network_key("2001:db8:1:2::1"), security.network_key("2001:db8:1:ffff::9"))
        self.assertEqual(security.network_key("::ffff:198.51.100.7"), "198.51.100.0/24")


class TestProxySecret(unittest.TestCase):
    def request(self, headers):
        return SimpleNamespace(client=SimpleNamespace(host="172.18.0.1"), headers=headers)

    def test_forwarded_address_needs_the_secret_when_one_is_set(self):
        forged = {"X-Forwarded-For": "203.0.113.5"}
        with patch.object(security, "PROXY_SECRET", "s3", create=True):
            self.assertEqual(security.get_client_ip(self.request(forged)), "172.18.0.1")
            self.assertEqual(security.get_client_ip(self.request({**forged, "X-Proxy-Secret": "no"})), "172.18.0.1")
            self.assertEqual(security.get_client_ip(self.request({**forged, "X-Proxy-Secret": "s3"})), "203.0.113.5")

    def test_without_a_secret_nothing_changes(self):
        self.assertEqual(security.get_client_ip(self.request({"X-Forwarded-For": "203.0.113.5"})), "203.0.113.5")


class TestWebAndFiles(unittest.TestCase):
    def setUp(self):
        reset_state()

    def test_no_api_schema_pages(self):
        client = TestClient(app)
        for path in ("/docs", "/redoc"):
            security.clear_rate_limits()
            self.assertIn("is not registered", client.get(path).text)
        self.assertEqual(client.get("/openapi.json").status_code, 404)
        database.claim_username("docs", link_of(ALICE_FP), "55", verified=True)
        self.assertEqual(client.get("/docs").status_code, 200)

    def test_card_files_are_in_a_private_directory(self):
        meta = identicon.parse_invite_metadata(link_of(ALICE_FP), "2026-01-01T00:00:00Z", verified=True)
        path = identicon.get_or_create_card_webp_path("alice", meta)
        directory = os.path.dirname(path)
        self.assertNotEqual(directory, os.path.join(tempfile.gettempdir(), "deltachat_cards"))
        self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)

    def test_docker_context_leaves_out_server_files(self):
        ignored = read(".dockerignore").split()
        for name in (".env", ".env.local", "data", "*.log", ".update.lock", "*.bak-*"):
            self.assertIn(name, ignored)

    def test_release_workflow(self):
        workflow = read(".github/workflows/release.yml")
        self.assertNotIn("container:", workflow)
        self.assertIn("permissions: {}", workflow)
        self.assertEqual(workflow.count("contents: write"), 1)
        for line in workflow.splitlines():
            # expressions only as values of env: entries, never inside a script
            if "${{" in line:
                self.assertRegex(line.strip(), r"^[A-Z_]+: ")


class TestAdminSetup(unittest.TestCase):
    def setUp(self):
        reset_state()
        self.world = World({ADMIN: (ADMIN_ADDR, ADMIN_FP, "Admin"), EVE: ("eve@example.org", EVE_FP, "Eve")})

    def set_admin(self, *args):
        with patch("sys.argv", ["set_admin.py", *args]), patch("builtins.print"):
            set_admin.main()

    def initadmin(self, sender):
        commands.initadmin_command(self.world.bot, 1, self.world.event(70, sender))
        return self.world.last()

    def test_reset_turns_initadmin_off(self):
        database.set_admin_fingerprint(ADMIN_FP)
        self.set_admin("--reset")
        self.assertIn("is off", self.initadmin(EVE))
        self.assertIsNone(database.get_admin_fingerprint())
        self.assertNotIn("/initadmin", commands.get_help_text(self.world.bot, 1, EVE))

    def test_reset_with_a_new_admin_in_one_call(self):
        self.set_admin("--reset", "--fingerprint", ADMIN_FP)
        self.assertEqual(database.get_admin_fingerprint(), ADMIN_FP)

    def test_a_new_address_turns_initadmin_on_again(self):
        self.set_admin("--reset")
        self.set_admin("--email", ADMIN_ADDR)
        self.assertIn("confirmed as admin", self.initadmin(ADMIN))

    def test_a_fresh_install_still_works(self):
        self.assertIn("confirmed as admin", self.initadmin(ADMIN))

    def test_the_fingerprint_setting_reaches_the_container_and_decides(self):
        self.assertIn("- ADMIN_DC_FINGERPRINT\n", read("docker-compose.yml"))
        with patch.dict(os.environ, {"ADMIN_DC_FINGERPRINT": ADMIN_FP}):
            self.assertIn("already set", self.initadmin(EVE))


if __name__ == "__main__":
    unittest.main()
