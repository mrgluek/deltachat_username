import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from deltachat2 import events, MsgData
from deltabot_cli import BotCli

import contact_sync
import database
import dc_fingerprint
import transports_view
import identicon
from dc_helpers import (
    is_group_chat,
    _is_private_chat,
    _is_dc_admin,
    _get_contact_fingerprint,
    _dc_send_msg_with_stats,
)
from formatting import (
    BASE_URL,
    format_username_card_text,
    get_invite_base_url,
    is_reserved_username,
    rewrite_invite_link,
    to_official_invite_link,
    validate_username_format,
    validate_invite_link,
)
from ratelimit import SlidingWindowLimiter

VERSION = "1.19.4"

dc_cli = BotCli("usernamebot")

# One key may hold this many group claims at a time: a group costs nothing to create, so without a
# limit one account could take any number of names by making a group for each
GROUP_CLAIMS_PER_KEY = int(os.getenv("GROUP_CLAIMS_PER_KEY", "3"))
# Claim changes (/link) of one sender per hour, on top of the per-minute command limit
LINK_CHANGES_PER_HOUR = int(os.getenv("LINK_CHANGES_PER_HOUR", "10"))
_link_limiter = SlidingWindowLimiter(LINK_CHANGES_PER_HOUR, 3600)

# Card images are rendered and encoded off the event thread, one at a time; a /username that finds
# the queue full is answered with the text card instead
CARD_QUEUE_LIMIT = int(os.getenv("CARD_QUEUE_LIMIT", "20"))
_card_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="card")
_card_slots = threading.BoundedSemaphore(CARD_QUEUE_LIMIT)

GROUP_PERMISSION_REPLY = (
    "❌ Only the member who registered this group's username, or the bot administrator, can rename or unlink it."
)

# --- DELTA CHAT BOT EVENT HANDLERS ---


def get_help_text(bot, accid: int, from_id: int) -> str:
    admin_email = database.get_config("admin_dc_email")
    base_url = database.get_config("base_url") or BASE_URL

    help_text = (
        f"🤖 **Delta Chat Username Bot v{VERSION}**\n\n"
        f"Claim short invite links for your profile or group chat! (`{base_url}/<username>`)\n\n"
        f"**Commands:**\n"
        f"/username — Check your current registered username\n"
        f"/username <name> — Look up direct Delta Chat invite link for any registered username\n"
        f"/link <name> <link> — Bind username to invite link (Group: `/link <name>`)\n"
        f"/unlink — Unlink registered username from this chat\n"
        f"In a group, only the member who registered its username (or the bot admin) can rename or unlink it.\n"
        f"/donate — Support bot development ❤️\n"
        f"/help — Show this help message\n\n"
    )

    is_actually_admin = _is_dc_admin(bot, accid, from_id)
    if not admin_email or not database.get_admin_fingerprint():
        help_text += f"**Initialisation Command:**\n" f"/initadmin — Claim bot ownership or link admin fingerprint\n\n"

    if is_actually_admin:
        admin_fp = database.get_admin_fingerprint()
        fp_suffix = f" ({admin_fp[-8:].upper()})" if admin_fp else ""
        help_text += f"👑 **Admin:** `{admin_email}`{fp_suffix}\n\n"
        help_text += (
            f"**Admin Commands:**\n"
            f"/unlink <name> — Force unlink a registered username\n"
            f"/verify <name> — Mark an old claim as verified (shown in the lookup API)\n"
            f"/link <name> <url> — Admin custom link binding\n"
            f"/inviteurl <url> — Set invite base domain (e.g. https://i.gluek.info/#)\n"
            f"/url <url> — Set bot public short domain URL\n"
            f"/stats — Show usage statistics\n"
            f"/transports — Show configured mail relays & stats\n"
            f"/addtransport — Add backup mail relay\n"
            f"/rmtransport <addr> — Remove mail relay\n\n"
        )

    help_text += f"Run your own bot: https://github.com/mrgluek/deltachat_username"
    return help_text


HELP_PRIVATE_NOTE = "\n\n💬 Sent privately because you asked in a group. Use /help@username there to show it to everyone."


def _get_help_chat_id(bot, accid, msg):
    """Plain /help in a group is answered privately to the sender so several bots
    don't flood the group; /help@<bot> is still answered in the group itself."""
    cmd = msg.text.split(maxsplit=1)[0] if msg.text else ""
    if "@" in cmd or _is_private_chat(bot, accid, msg.chat_id):
        return msg.chat_id
    return bot.rpc.create_chat_by_contact_id(accid, msg.from_id)


@dc_cli.on(events.NewMessage(command="/help"))
def help_command(bot, accid, event):
    msg = event.msg
    help_text = get_help_text(bot, accid, msg.from_id)
    chat_id = _get_help_chat_id(bot, accid, msg)
    if chat_id != msg.chat_id:
        help_text += HELP_PRIVATE_NOTE
    _dc_send_msg_with_stats(bot, accid, chat_id, MsgData(text=help_text))


@dc_cli.on(events.NewMessage(command="/donate"))
def donate_command(bot, accid, event):
    msg = event.msg
    _dc_send_msg_with_stats(
        bot,
        accid,
        msg.chat_id,
        MsgData(
            text="❤️ Support Bot Development\n\n"
            "If you find this bot useful, you can support its development:\n\n"
            "☕️ Ko-fi: https://ko-fi.com/gluek (🌍 world cards, paypal)\n"
            "🚀 Tribute: https://web.tribute.tg/d/IWb (🇷🇺 russian cards, SBP)\n\n"
            "Thank you! 🙏"
        ),
    )


def _key_of_contact(bot, accid: int, contact_id: int):
    """(fingerprint, encryption info) of a contact: one RPC call. (None, "") when there is no key."""
    try:
        info = bot.rpc.get_contact_encryption_info(accid, contact_id)
    except Exception as e:
        bot.logger.debug(f"get_contact_encryption_info({contact_id}) failed: {e}")
        return None, ""
    self_fp = dc_fingerprint.get_self_fingerprint(bot.rpc, accid)
    return dc_fingerprint.fingerprint_from_info(info, self_fp, contact_id), info


def _claim_is_owned(claim: dict, accid: int, chat_id: int, sender_fp, group: bool) -> bool:
    """Whether this chat owns the claim. The local chat id is only a number of the core's own
    database, so the account must match, and in a 1:1 chat so must the owner's key (rows without a
    stored key or account, from before v1.19.0, are matched on what they have; a group claim without
    a key is never a 1:1 chat's). In a group this says that the name is the group's, not that the
    sender may change it: see _is_registrant."""
    if str(claim.get("claimed_by_chat_id")) != str(chat_id):
        return False
    owner_account = claim.get("owner_account_id")
    if owner_account is not None and owner_account != accid:
        return False
    stored_fp = claim.get("owner_fingerprint")
    if not group:
        if not stored_fp:
            return claim.get("owner_kind") != "group"
        if not sender_fp or stored_fp.upper() != sender_fp.upper():
            return False
    return True


def _is_registrant(claims: list, sender_fp) -> bool:
    """Whether every one of these claims records the sender's key. A claim without a recorded key
    has no registrant."""
    return bool(sender_fp) and all((c.get("owner_fingerprint") or "").upper() == sender_fp.upper() for c in claims)


def _chat_claim(bot, accid: int, msg, is_group: bool):
    """The claim this chat owns, or None."""
    sender_fp = None
    if not is_group:
        sender_fp, _info = _key_of_contact(bot, accid, msg.from_id)
    claim = database.get_username_by_chat(msg.chat_id, account_id=accid, key_fingerprint=sender_fp)
    if not claim:
        return None
    return claim if _claim_is_owned(claim, accid, msg.chat_id, sender_fp, is_group) else None


@dc_cli.on(events.NewMessage(command="/initadmin"))
def initadmin_command(bot, accid, event):
    msg = event.msg

    def reply(text: str):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=text))

    if not _is_private_chat(bot, accid, msg.chat_id):
        reply("❌ For security reasons, /initadmin can only be used in a private 1:1 chat with the bot.")
        return

    admin_email = database.get_admin_email()
    admin_fp = database.get_admin_fingerprint()

    if admin_email and admin_fp:
        reply("❌ Admin is already set. Use `set_admin.py` on the server to change.")
        return

    contact = bot.rpc.get_contact(accid, msg.from_id)
    sender_email = (contact.address or "").strip()
    fp = _get_contact_fingerprint(bot, accid, msg.from_id, contact=contact)
    first_fp = fp.split(",")[0].strip().upper() if fp else None

    if admin_fp:
        # Only the fingerprint was set (set_admin.py --fingerprint): it is the proof of identity and
        # is never replaced from here; this only adds the missing address
        if not first_fp or first_fp != admin_fp.upper():
            reply("❌ Admin is already set. Use `set_admin.py` on the server to change.")
            return
        database.set_admin_email(sender_email)
        reply(f"✅ You are confirmed as admin!\n\nEmail: `{sender_email}`\nFingerprint: `{first_fp[-8:]}`")
        return

    if admin_email:
        # The configured address alone is not enough to become admin (it may belong to someone else by
        # now); it only allows pinning the key, which then is the identity
        if sender_email.lower() != admin_email.lower():
            reply("❌ Only messages sent from the configured admin address can link the admin identity.")
            return
    else:
        database.set_admin_email(sender_email)
        admin_email = sender_email

    if first_fp:
        database.set_admin_fingerprint(first_fp)
        reply(f"✅ You are now confirmed as admin!\n\nEmail: `{admin_email}`\nFingerprint: `{first_fp[-8:]}`")
    else:
        reply(
            f"⚠️ Admin address set to `{admin_email}`, but your key is not available yet. "
            "Send /initadmin again after you have exchanged an encrypted message with the bot; "
            "admin rights are given once the key is pinned."
        )


def _send_card_now(bot, accid: int, chat_id: int, username: str, claim: dict, base_url: str):
    invite_link = claim["invite_link"]
    linked_at = claim.get("linked_at") or ""
    updated_at = claim.get("updated_at") or ""
    metadata = identicon.parse_invite_metadata(invite_link, linked_at, updated_at, verified=bool(claim.get("verified")))
    canonical_link = to_official_invite_link(metadata.get("canonical_link") or invite_link)

    caption = canonical_link
    card_file = identicon.get_or_create_card_webp_path(username, metadata, base_url=base_url)

    if card_file and os.path.exists(card_file):
        _dc_send_msg_with_stats(
            bot,
            accid,
            chat_id,
            MsgData(text=caption, file=card_file),
        )
    else:
        card_text = format_username_card_text(
            username, invite_link, linked_at, base_url, updated_at, verified=bool(claim.get("verified"))
        )
        _dc_send_msg_with_stats(bot, accid, chat_id, MsgData(text=card_text))


def _send_username_card_reply(
    bot, accid: int, chat_id: int, username: str, claim: dict, base_url: str
):
    """Send visual WebP card image attachment accompanied by direct i.delta.chat invite link.

    Rendering and encoding the image happens on a worker thread, not on the event thread that
    every chat waits for. Replies are queued (CARD_QUEUE_LIMIT); a full queue gets the text card."""
    if not _card_slots.acquire(blocking=False):
        card_text = format_username_card_text(
            username, claim["invite_link"], claim.get("linked_at") or "", base_url, claim.get("updated_at") or "",
            verified=bool(claim.get("verified")),
        )
        _dc_send_msg_with_stats(bot, accid, chat_id, MsgData(text=card_text))
        return

    def job():
        try:
            _send_card_now(bot, accid, chat_id, username, claim, base_url)
        except Exception as e:
            bot.logger.error(f"Could not send the card of @{username}: {e}")
        finally:
            _card_slots.release()

    _card_executor.submit(job)


@dc_cli.on(events.NewMessage(command="/username"))
def username_command(bot, accid, event):
    msg = event.msg
    base_url = database.get_config("base_url") or BASE_URL
    raw_payload = event.payload.strip()

    is_group = is_group_chat(bot, accid, msg.chat_id)

    # --- SCENARIO A: CHECK CURRENT CHAT'S USERNAME ---
    if not raw_payload:
        current_claim = _chat_claim(bot, accid, msg, is_group)
        if current_claim:
            uname = current_claim["username"]
            _send_username_card_reply(
                bot,
                accid,
                msg.chat_id,
                uname,
                current_claim,
                base_url,
            )
        else:
            if is_group:
                _dc_send_msg_with_stats(
                    bot,
                    accid,
                    msg.chat_id,
                    MsgData(
                        text="This group chat doesn't have a registered username yet. Send `/link <username>` to claim one."
                    ),
                )
            else:
                _dc_send_msg_with_stats(
                    bot,
                    accid,
                    msg.chat_id,
                    MsgData(
                        text="You don't have a registered username yet. Send `/link <username> <invite_link>` to claim one."
                    ),
                )
        return

    # --- SCENARIO B: LOOKUP ANY USERNAME DIRECT INVITE LINK ---
    target_username = raw_payload.split()[0].lower()
    # Nothing the sender typed is echoed back unless it is a well-formed name
    valid, _err = validate_username_format(target_username)
    if not valid:
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="Usage: /username <name>"))
        return
    claim = database.get_username_claim(target_username)
    if claim:
        _send_username_card_reply(
            bot,
            accid,
            msg.chat_id,
            target_username,
            claim,
            base_url,
        )
    else:
        _dc_send_msg_with_stats(
            bot,
            accid,
            msg.chat_id,
            MsgData(text=f"Username `{target_username}` is not registered."),
        )


@dc_cli.on(events.NewMessage(command="/link"))
def link_command(bot, accid, event):
    msg = event.msg
    base_url = database.get_config("base_url") or BASE_URL
    raw_payload = event.payload.strip()
    is_group = is_group_chat(bot, accid, msg.chat_id)
    is_admin = _is_dc_admin(bot, accid, msg.from_id)

    def reply(text: str):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=text))

    parts = raw_payload.split(None, 1) if raw_payload else []

    # --- SCENARIO A: GROUP CHAT LINKING ---
    if is_group:
        if not parts:
            reply("Usage in group chat:\n/link <username>")
            return

        target_username = parts[0].lower()
        provided_link = parts[1].strip() if len(parts) > 1 else None

        valid, err_msg = validate_username_format(target_username)
        if not valid:
            reply(f"❌ {err_msg}")
            return
        if not is_admin and is_reserved_username(target_username):
            reply(f"❌ The username `{target_username}` is reserved.")
            return
        if provided_link and not is_admin:
            # The group's link is made by the bot; a member's own text would be shown as the group's
            reply("❌ In a group, use `/link <username>` without a link: the bot uses the group's own invite link.")
            return

        existing_claim = database.get_username_claim(target_username)
        if existing_claim and not is_admin and not _claim_is_owned(existing_claim, accid, msg.chat_id, None, True):
            reply(f"Username `{target_username}` is already taken by another user/chat. Please choose another.")
            return

        chat_claims = database.get_chat_claims(msg.chat_id, account_id=accid)
        sender_fp = None
        if not is_admin:
            sender_fp, _info = _key_of_contact(bot, accid, msg.from_id)
            if not sender_fp:
                reply("❌ I can't see your key yet, so I can't tell who is claiming. Write to me in an encrypted chat first.")
                return
            if chat_claims and not _is_registrant(chat_claims, sender_fp):
                reply(GROUP_PERMISSION_REPLY)
                return
            held = database.count_group_claims_by_owner(sender_fp, exclude_chat_id=str(msg.chat_id))
            if held >= GROUP_CLAIMS_PER_KEY:
                reply(f"❌ You already hold {held} group usernames, which is the limit. Unlink one first.")
                return
            if not _link_limiter.hit((accid, msg.from_id)):
                reply("⏳ Too many username changes. Please try again later.")
                return

        if provided_link:
            if not validate_invite_link(provided_link):
                reply("❌ Invalid invite link format. Must contain `/#` and required query parameters.")
                return
            invite_url = rewrite_invite_link(provided_link)
        else:
            try:
                invite_url = bot.rpc.get_chat_securejoin_qr_code(accid, msg.chat_id)
                invite_url = rewrite_invite_link(invite_url)
            except Exception as e:
                reply(f"❌ Could not generate group invite link: {e}")
                return

        old_username = next((c["username"] for c in chat_claims if c["username"] != target_username), None)
        owner_fp = sender_fp
        if is_admin:
            # A change made by the admin leaves the member who registered the group's name in charge of it
            owner_fp = next(
                (c["owner_fingerprint"] for c in chat_claims if c.get("owner_kind") in (None, "group")), None
            )

        database.claim_username(
            target_username,
            invite_url,
            msg.chat_id,
            verified=True,  # made by the bot for this group, or set by the admin
            owner_kind="group",
            owner_fingerprint=owner_fp,
            owner_account_id=accid,
        )
        identicon.clear_png_cache(target_username)
        if old_username:
            identicon.clear_png_cache(old_username)

        reply_text = f"Done! This group chat's invite link is now:\n{base_url}/{target_username}"
        if old_username:
            reply_text += f"\n\n(Previous username `{old_username}` was unlinked)"

        reply(reply_text)
        return

    # --- SCENARIO B: PRIVATE CHAT (USER OR ADMIN LINKING) ---
    if len(parts) < 2:
        reply(
            "Usage:\n"
            "/link <username> <invite_link>\n"
            "Example: /link myname https://i.delta.chat/#..."
        )
        return

    target_username, invite_url = parts[0].lower(), parts[1].strip()

    valid, err_msg = validate_username_format(target_username)
    if not valid:
        reply(f"❌ {err_msg}")
        return
    if not is_admin and is_reserved_username(target_username):
        reply(f"❌ The username `{target_username}` is reserved.")
        return

    if not validate_invite_link(invite_url):
        reply("❌ Invalid invite link format. Must contain `/#` and required query parameters.")
        return

    invite_url = rewrite_invite_link(invite_url)

    sender_fp, key_info = _key_of_contact(bot, accid, msg.from_id)

    existing_claim = database.get_username_claim(target_username)
    if existing_claim and not is_admin and not _claim_is_owned(existing_claim, accid, msg.chat_id, sender_fp, False):
        reply(f"Username `{target_username}` is already taken by another user. Please choose another.")
        return

    if not is_admin:
        # A link has to carry the sender's own key. Name, address and relays in it are then replaced
        # with what the core knows about the sender, so a name can't be made to look like someone else's
        if not sender_fp:
            reply("❌ I can't see your key yet. Write to me in an encrypted chat first, then send /link again.")
            return
        link_fp = identicon.parse_invite_metadata(invite_url, light=True).get("fingerprint", "")
        if link_fp.upper() != sender_fp.upper():
            reply(
                "❌ This link is not yours: it has to carry your own key, so that the name can be tied to you. "
                "Copy your own invite link from your Delta Chat profile (QR code → Copy link)."
            )
            return
        if not _link_limiter.hit((accid, msg.from_id)):
            reply("⏳ Too many username changes. Please try again later.")
            return
        contact = bot.rpc.get_contact(accid, msg.from_id)
        # Nothing the sender typed survives in the address and relay fields: start from the contact's address
        invite_url, _changed = identicon.update_invite_link_contact_info(
            re.sub(r"&r=[^&]*", "", invite_url),
            new_email=getattr(contact, "address", ""),
            allow_chat_links=True,
        )
        invite_url, _changed = identicon.update_invite_link_contact_info(
            invite_url,
            new_email=getattr(contact, "address", ""),
            new_display_name=(
                getattr(contact, "auth_name", "") or getattr(contact, "name", "") or getattr(contact, "display_name", "")
            ),
            new_relays=contact_sync.parse_relays(key_info),
            allow_chat_links=True,
        )

    meta = identicon.parse_invite_metadata(invite_url, light=True)
    is_channel_or_group = meta.get("target_type") in ("channel", "group")
    # the chat's claim of this sender's key; a claim of another key in the same chat id is left alone
    prev_claim = database.get_username_by_chat(msg.chat_id, account_id=accid, key_fingerprint=sender_fp)

    owner = {
        "verified": True,
        "owner_kind": "contact",
        "owner_fingerprint": sender_fp,
        "owner_account_id": accid,
        "owner_contact_id": msg.from_id,
    }

    # For Admin: allow registering multiple custom usernames (channels, groups, aliases)
    # without destroying personal profile claims or channel claims
    if is_admin:
        old_username = None
        if is_channel_or_group:
            claim_owner = f"admin_{target_username}"
            owner = {"verified": True, "owner_kind": "admin", "owner_account_id": accid}
        else:
            claim_owner = msg.chat_id
            if sender_fp is None or meta.get("fingerprint", "").upper() != sender_fp.upper():
                # not the admin's own key: set by the admin, so the sync must not judge it
                owner["owner_kind"] = "admin"
            if prev_claim and prev_claim["username"] != target_username:
                # If the current chat's claim was a channel/group, preserve it under admin_ namespace
                prev_meta = identicon.parse_invite_metadata(prev_claim["invite_link"], light=True)
                if prev_meta.get("target_type") in ("channel", "group"):
                    database.claim_username(
                        prev_claim["username"],
                        prev_claim["invite_link"],
                        f"admin_{prev_claim['username']}",
                        verified=True,
                        owner_kind="admin",
                        owner_account_id=accid,
                    )
    else:
        claim_owner = msg.chat_id
        old_username = prev_claim["username"] if (prev_claim and prev_claim["username"] != target_username) else None

    database.claim_username(target_username, invite_url, claim_owner, **owner)
    identicon.clear_png_cache(target_username)
    if old_username:
        identicon.clear_png_cache(old_username)

    reply_text = f"Done! The invite link for **{target_username}** is now:\n{base_url}/{target_username}"
    if meta.get("arcanechat_only"):
        reply_text += (
            "\n\n⚠️ **ArcaneChat only:** this is an ArcaneChat admin group. It opens only in "
            "ArcaneChat (https://arcanechat.me); Delta Chat would open a 1:1 chat with the inviter instead."
        )
    if old_username:
        reply_text += f"\n\n(Previous username `{old_username}` was unlinked)"

    reply(reply_text)


@dc_cli.on(events.NewMessage(command="/unlink"))
def unlink_command(bot, accid, event):
    msg = event.msg
    payload = event.payload.strip()

    # Case 1: /unlink <username> (Admin forced unlinking)
    if payload:
        if not _is_dc_admin(bot, accid, msg.from_id):
            _dc_send_msg_with_stats(
                bot,
                accid,
                msg.chat_id,
                MsgData(text="❌ Admin privileges required to unlink other users' usernames."),
            )
            return

        target_username = payload.split()[0].lower()
        unlinked = database.unlink_username(target_username)
        if unlinked:
            identicon.clear_png_cache(target_username)
            _dc_send_msg_with_stats(
                bot,
                accid,
                msg.chat_id,
                MsgData(text=f"✅ Username `{target_username}` has been unlinked."),
            )
        else:
            _dc_send_msg_with_stats(
                bot,
                accid,
                msg.chat_id,
                MsgData(text=f"❌ Username `{target_username}` not found."),
            )
        return

    # Case 2: /unlink without parameters (Unlink current chat's username): only the chat's own
    # claim, of this account, and only for the key that made it (in a group also for the admin)
    if is_group_chat(bot, accid, msg.chat_id):
        claims = database.get_chat_claims(msg.chat_id, account_id=accid)
        unbound = None
        if claims:
            sender_fp, _info = _key_of_contact(bot, accid, msg.from_id)
            if not _is_registrant(claims, sender_fp) and not _is_dc_admin(bot, accid, msg.from_id):
                _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=GROUP_PERMISSION_REPLY))
                return
            unbound = claims[0]["username"]
            database.unlink_username(unbound)
    else:
        sender_fp, _info = _key_of_contact(bot, accid, msg.from_id)
        unbound = database.unlink_chat_username(
            msg.chat_id, account_id=accid, sender_fingerprint=sender_fp, require_key=True
        )
    if unbound:
        identicon.clear_png_cache(unbound)
        _dc_send_msg_with_stats(
            bot,
            accid,
            msg.chat_id,
            MsgData(text=f"✅ Username `{unbound}` has been unlinked from this chat."),
        )
    else:
        _dc_send_msg_with_stats(
            bot,
            accid,
            msg.chat_id,
            MsgData(text="You don't have a registered username linked to this chat."),
        )


@dc_cli.on(events.NewMessage(command="/verify"))
def verify_command(bot, accid, event):
    """Admin: mark a claim as verified by hand. Claims made before 1.19.0 whose link carries neither the
    claimant's key nor the bot's own (so the sync cannot verify them) are hidden from the lookup API until
    the admin vouches for them here."""
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ This command is only for the administrator."))
        return
    parts = event.payload.split()
    if not parts:
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="Usage: /verify <username>"))
        return
    name = parts[0].lower()
    claim = database.get_username_claim(name)
    if not claim:
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"❌ Username `{name}` not found."))
        return
    update = {"username": name, "verified": True}
    if claim.get("owner_kind") != "group":
        update["owner_kind"] = "admin"  # set by the admin: the sync must not judge it again
    database.apply_sync_updates([update])
    identicon.clear_png_cache(name)
    _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"✅ `{name}` is now marked as verified."))


@dc_cli.on(events.NewMessage)
def on_new_message(bot, accid, event):
    msg = event.msg
    if msg.is_info:
        return

    # Sync the sender's address, relays and name into their link (only if it's their key); at most
    # every few minutes per chat, since it costs RPC calls
    try:
        contact_sync.sync_message(bot, accid, msg.chat_id, msg.from_id)
    except Exception as e:
        bot.logger.debug(f"Contact sync on message failed: {e}")

    # The only effect of the admin check here is pinning the admin key once the admin writes from the
    # configured address; skip it when there is nothing to pin
    if database.get_admin_email() and not database.get_admin_fingerprint():
        _is_dc_admin(bot, accid, msg.from_id)


@dc_cli.on(events.NewMessage(command="/url"))
def url_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ This command is only for the administrator."))
        return

    payload = event.payload.strip()
    if not payload:
        current_url = database.get_config("base_url") or BASE_URL
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"🔗 Base domain URL: `{current_url}`"))
        return

    url = payload.rstrip("/")
    if not url.startswith("http://") and not url.startswith("https://"):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ URL must start with http:// or https://"))
        return

    database.set_config("base_url", url)
    _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"✅ Base domain URL set to: `{url}`"))


@dc_cli.on(events.NewMessage(command="/inviteurl"))
def inviteurl_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ This command is only for the administrator."))
        return

    payload = event.payload.strip()
    if not payload:
        current_url = get_invite_base_url()
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"🔗 Invite base URL: `{current_url}`"))
        return

    url = payload.strip()
    if not url.startswith("http://") and not url.startswith("https://"):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ URL must start with http:// or https://"))
        return

    if not url.endswith("#"):
        url = url.rstrip("/") + "/#"

    database.set_config("invite_base_url", url)
    _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"✅ Invite base URL set to: `{url}`"))


@dc_cli.on(events.NewMessage(command="/stats"))
def stats_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ This command is only for the administrator."))
        return

    database.flush_transport_stats()
    count = database.get_username_count()
    stats = (
        f"📊 **Bot Statistics**\n\n"
        f"• Total Registered Usernames: `{count}`\n"
        f"• Database Path: `{database.DB_PATH}`\n"
    )
    _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=stats))


@dc_cli.on(events.NewMessage(command="/transports"))
def transports_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ This command is only for the administrator."))
        return

    try:
        transports = bot.rpc.list_transports(accid)
    except Exception as e:
        bot.logger.error(f"Failed to list transports: {e}")
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ Failed to list transports."))
        return

    if not transports:
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="No transports configured."))
        return

    # Which relay the core really sends through, its send queue, and per-relay
    # incoming status and storage (see transports_view.py).
    reply = transports_view.build_transports_report(bot.rpc, accid, transports)
    _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=reply))


@dc_cli.on(events.NewMessage(command="/addtransport"))
def addtransport_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ This command is only for the administrator."))
        return

    if not _is_private_chat(bot, accid, msg.chat_id):
        _dc_send_msg_with_stats(
            bot,
            accid,
            msg.chat_id,
            MsgData(text="❌ For security reasons, /addtransport can only be used in a private 1:1 chat with the bot."),
        )
        return

    payload = event.payload.strip()
    if not payload:
        _dc_send_msg_with_stats(
            bot,
            accid,
            msg.chat_id,
            MsgData(
                text="Usage:\n"
                "/addtransport DCACCOUNT:server.example\n"
                "/addtransport user@example.com password123"
            ),
        )
        return

    try:
        if payload.startswith("DCACCOUNT:"):
            bot.rpc.add_transport_from_qr(accid, payload)
            _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="✅ Backup transport added via chatmail URI."))
        else:
            parts = payload.split(None, 1)
            if len(parts) < 2:
                _dc_send_msg_with_stats(
                    bot,
                    accid,
                    msg.chat_id,
                    MsgData(
                        text="❌ For email accounts, provide both address and password:\n"
                        "/addtransport user@example.com password123"
                    ),
                )
                return
            addr, password = parts[0], parts[1]
            bot.rpc.add_or_update_transport(accid, {"addr": addr, "password": password})
            _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"✅ Backup transport `{addr}` added."))
    except Exception as e:
        bot.logger.error(f"Failed to add transport: {e}")
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ Failed to add transport."))


@dc_cli.on(events.NewMessage(command="/rmtransport"))
def rmtransport_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ This command is only for the administrator."))
        return

    addr = event.payload.strip()
    if not addr:
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="Usage: /rmtransport user@example.com"))
        return

    try:
        transports = bot.rpc.list_transports(accid)
        transport_addrs = [t.get("addr", "") if isinstance(t, dict) else getattr(t, "addr", "") for t in transports]
        if len(transport_addrs) <= 1:
            _dc_send_msg_with_stats(
                bot, accid, msg.chat_id, MsgData(text="❌ Cannot remove the last transport. Add another one first.")
            )
            return
        if addr not in transport_addrs:
            _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"❌ Transport `{addr}` not found."))
            return

        bot.rpc.delete_transport(accid, addr)
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"✅ Transport `{addr}` removed."))
    except Exception as e:
        bot.logger.error(f"Failed to remove transport: {e}")
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ Failed to remove transport."))


RELAY_SELECTION_NOTE = (
    "Since core 2.61 the core picks the sending relay itself: it tries the newest relay first "
    "and falls back to the next one if a relay is unreachable. "
    "Use /addtransport and /rmtransport to control relays."
)


@dc_cli.on(events.NewMessage(command="/setprimary"))
def setprimary_command(bot, accid, event):
    """Deprecated: the core no longer uses configured_addr to pick the SMTP relay."""
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ Only the bot administrator can use /setprimary."))
        return
    _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"⚠️ /setprimary is deprecated and disabled. {RELAY_SELECTION_NOTE}"))

@dc_cli.on(events.NewMessage(command="/resilient"))
def resilient_command(bot, accid, event):
    """Deprecated: relay failover is handled by the core."""
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text="❌ Only the bot administrator can use /resilient."))
        return
    _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=f"⚠️ /resilient is deprecated and disabled. {RELAY_SELECTION_NOTE}"))

