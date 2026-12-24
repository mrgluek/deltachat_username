"""Who may rename or unlink the username of a group (v1.19.4): the member who registered it and the
bot administrator. A group name with no recorded key is managed by the administrator only."""
import unittest

# sets up DB_PATH and INVITE_BASE_URL before the bot modules are imported
from test_audit_fixes import ADMIN_ADDR, ADMIN_FP, ALICE_FP, EVE_FP, World, alice_link, reset_state

import commands
import database

GROUP = 300
OWNER, MEMBER, ADMIN, KEYLESS_MEMBER = 10, 11, 7, 12

REFUSED = "can rename or unlink"


class GroupCase(unittest.TestCase):
    def setUp(self):
        reset_state()
        database.set_admin_email(ADMIN_ADDR)
        database.set_admin_fingerprint(ADMIN_FP)
        self.world = World(
            {
                OWNER: ("alice@example.net", ALICE_FP, "Alice"),
                MEMBER: ("eve@evil.example", EVE_FP, "Eve"),
                ADMIN: (ADMIN_ADDR, ADMIN_FP, "Admin"),
                KEYLESS_MEMBER: ("nokey@example.net", None, "No Key"),
            },
            group_chats={GROUP},
        )

    def link(self, sender, payload, chat=GROUP):
        commands.link_command(self.world.bot, 1, self.world.event(chat, sender, payload))
        return self.world.last()

    def unlink(self, sender, payload="", chat=GROUP):
        commands.unlink_command(self.world.bot, 1, self.world.event(chat, sender, payload))
        return self.world.last()

    def claim(self, name):
        return database.get_username_claim(name)


class TestRegisteredGroupName(GroupCase):
    def setUp(self):
        super().setUp()
        self.assertIn("Done", self.link(OWNER, "ourgroup"))
        self.before = self.claim("ourgroup")
        self.assertEqual(self.before["owner_fingerprint"], ALICE_FP)

    def test_unlink_permission_other_member(self):
        self.assertIn(REFUSED, self.unlink(MEMBER))
        self.assertEqual(self.claim("ourgroup"), self.before)

    def test_unlink_permission_member_without_visible_key(self):
        self.assertIn(REFUSED, self.unlink(KEYLESS_MEMBER))
        self.assertEqual(self.claim("ourgroup"), self.before)

    def test_rename_permission_other_member(self):
        self.assertIn(REFUSED, self.link(MEMBER, "othername"))
        self.assertEqual(self.claim("ourgroup"), self.before)
        self.assertIsNone(self.claim("othername"))

    def test_relink_permission_other_member(self):
        self.assertIn(REFUSED, self.link(MEMBER, "ourgroup"))
        self.assertEqual(self.claim("ourgroup"), self.before)

    def test_permission_reply_and_link_budget(self):
        for _ in range(commands.LINK_CHANGES_PER_HOUR + 1):
            self.assertIn(REFUSED, self.link(MEMBER, "othername"))

    def test_name_shown_to_every_member(self):
        chat_claim = commands._chat_claim(
            self.world.bot, 1, self.world.event(GROUP, MEMBER).msg, is_group=True
        )
        self.assertEqual(chat_claim["username"], "ourgroup")

    def test_the_registrant_can_relink_rename_and_unlink(self):
        self.assertIn("Done", self.link(OWNER, "ourgroup"))
        self.assertIn("Previous username `ourgroup` was unlinked", self.link(OWNER, "newname"))
        self.assertIsNone(self.claim("ourgroup"))
        self.assertEqual(self.claim("newname")["owner_fingerprint"], ALICE_FP)
        self.assertIn("has been unlinked", self.unlink(OWNER))
        self.assertIsNone(self.claim("newname"))

    def test_the_admin_can_unlink(self):
        self.assertIn("has been unlinked", self.unlink(ADMIN))
        self.assertIsNone(self.claim("ourgroup"))

    def test_the_admin_can_unlink_by_name(self):
        self.assertIn("has been unlinked", self.unlink(ADMIN, "ourgroup"))
        self.assertIsNone(self.claim("ourgroup"))

    def test_an_admin_rename_leaves_the_registrant_in_charge(self):
        self.assertIn("Done", self.link(ADMIN, "newname"))
        self.assertIsNone(self.claim("ourgroup"))
        self.assertEqual(self.claim("newname")["owner_fingerprint"], ALICE_FP)
        self.assertIn(REFUSED, self.unlink(MEMBER))
        self.assertIn("has been unlinked", self.unlink(OWNER))

    def test_after_an_unlink_the_group_can_be_named_again(self):
        self.unlink(OWNER)
        self.assertIn("Done", self.link(MEMBER, "freshname"))
        self.assertEqual(self.claim("freshname")["owner_fingerprint"], EVE_FP)

    def test_private_chat_permissions(self):
        # the core database was recreated: the number of the group is now a 1:1 chat
        self.world.group_chats.clear()
        self.assertIn("already taken", self.link(MEMBER, f"ourgroup {alice_link(fp=EVE_FP)}"))
        self.assertIn("don't have", self.unlink(MEMBER))
        self.assertEqual(self.claim("ourgroup"), self.before)


class TestGroupNameWithoutAKey(GroupCase):
    """Rows from before v1.19.0 (not yet or already resolved by the sync) and admin-made ones."""

    KINDS = (None, "group")

    def seed(self, kind):
        conn = database.get_connection()
        conn.execute("DELETE FROM usernames")
        conn.commit()
        conn.close()
        commands._link_limiter.clear()
        database.claim_username("oldgroup", alice_link(), str(GROUP), owner_kind=kind)
        return self.claim("oldgroup")

    def test_member_permissions(self):
        for kind in self.KINDS:
            for payload in (None, "othername", "oldgroup"):
                with self.subTest(kind=kind, payload=payload):
                    before = self.seed(kind)
                    reply = self.unlink(MEMBER) if payload is None else self.link(MEMBER, payload)
                    self.assertIn(REFUSED, reply)
                    self.assertEqual(self.claim("oldgroup"), before)
                    self.assertIsNone(self.claim("othername"))

    def test_the_admin_can_unlink(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                self.seed(kind)
                self.assertIn("has been unlinked", self.unlink(ADMIN))
                self.assertIsNone(self.claim("oldgroup"))

    def test_the_admin_can_rename(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                self.seed(kind)
                self.assertIn("Done", self.link(ADMIN, "newname"))
                self.assertIsNone(self.claim("oldgroup"))
                self.assertIsNone(self.claim("newname")["owner_fingerprint"])

    def test_private_chat_permissions(self):
        self.world.group_chats.clear()
        before = self.seed("group")
        self.assertIn("don't have", self.unlink(MEMBER))
        self.assertEqual(self.claim("oldgroup"), before)
        self.assertIn("already taken", self.link(MEMBER, f"oldgroup {alice_link(fp=EVE_FP)}"))
        self.assertEqual(self.claim("oldgroup"), before)
        reply = self.link(MEMBER, f"evename {alice_link(fp=EVE_FP)}")
        self.assertIn("Done", reply)
        self.assertNotIn("Previous username", reply)
        self.assertEqual(self.claim("oldgroup"), before)


class TestOtherClaimsOnAGroupChatId(GroupCase):
    def test_group_link_permission_with_another_claim_on_the_chat(self):
        # the core database was recreated: the number of somebody's 1:1 chat is now a group
        database.claim_username("alicename", alice_link(), str(GROUP), verified=True, owner_kind="contact",
                                owner_fingerprint=ALICE_FP, owner_account_id=1, owner_contact_id=OWNER)
        before = self.claim("alicename")
        self.assertIn(REFUSED, self.link(MEMBER, "evegroup"))
        self.assertEqual(self.claim("alicename"), before)
        self.assertIsNone(self.claim("evegroup"))


if __name__ == "__main__":
    unittest.main()
