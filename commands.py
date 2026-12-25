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
    MAX_INVITE_LINK_LENGTH,
    format_username_card_text,
    get_invite_base_url,
    is_like_reserved_username,
    is_reserved_username,
    normalize_invite_link,
    rewrite_invite_link,
    to_official_invite_link,
    validate_username_format,
    validate_invite_link,
)
from ratelimit import SlidingWindowLimiter

VERSION = "1.20.0"

dc_cli = BotCli("usernamebot")

# One key may hold this many group claims at a time: a group costs nothing to create, so without a
# limit one account could take any number of names by making a group for each
GROUP_CLAIMS_PER_KEY = int(os.getenv("GROUP_CLAIMS_PER_KEY", "3"))
# Claim changes (/link) of one sender per hour, on top of the per-minute command limit
LINK_CHANGES_PER_HOUR = int(os.getenv("LINK_CHANGES_PER_HOUR", "10"))
_link_limiter = SlidingWindowLimiter(LINK_CHANGES_PER_HOUR, 3600)
# Names newly taken per hour by all senders together (the admin excepted): the per-sender limits don't
# bound what many accounts can take
NEW_NAMES_PER_HOUR = int(os.getenv("NEW_NAMES_PER_HOUR", "30"))
_new_name_limiter = SlidingWindowLimiter(NEW_NAMES_PER_HOUR, 3600, max_keys=4)
# that the common budget is used up is logged once an hour, not on every refusal
_new_name_log = SlidingWindowLimiter(1, 3600, max_keys=4)

# /names: names per reply. /unlink: names per command
NAMES_PAGE_SIZE = 100
BULK_UNLINK_LIMIT = 50

# Card images are rendered and encoded off the event thread, one at a time; a /username that finds
# the queue full is answered with the text card instead
CARD_QUEUE_LIMIT = int(os.getenv("CARD_QUEUE_LIMIT", "20"))
_card_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="card")
_card_slots = threading.BoundedSemaphore(CARD_QUEUE_LIMIT)

GROUP_PERMISSION_REPLY = (
    "❌ Only the member who registered this group's username, or the bot administrator, can rename or unlink it."
)

# --- WHICH NAMES CAN BE TAKEN, AND WHAT RELEASING ONE DOES ---


def _claim_refusal(
    username: str, accid: int, chat_id: int, from_id: int, sender_fp: str, existing_claim, logger
):
    """Why a non-admin can't make this claim change now, or None. A change that is allowed is counted
    against the sender's budget and, for a name their key doesn't hold yet, against everyone's."""
    takes_new_name = False
    if existing_claim is None:  # not this chat's name already
        held_for = database.get_name_hold(username)
        if held_for is None:
            takes_new_name = True
            if is_like_reserved_username(username) or database.has_similar_name(username, chat_id, accid, sender_fp):
                return f"❌ The username `{username}` is too similar to a reserved or registered one. Please choose another."
        elif held_for != sender_fp.upper():
            return (
                f"❌ The username `{username}` was released recently and is kept for its previous owner."
                " Please choose another."
            )
        # else: released by this key and still kept for it, whatever it reads like
    if not _link_limiter.hit((accid, from_id)):
        return "⏳ Too many username changes. Please try again later."
    if takes_new_name and not _new_name_limiter.hit("new"):
        if _new_name_log.hit("new"):
            logger.warning(f"Global limit of {NEW_NAMES_PER_HOUR} new usernames an hour reached: refusing new names")
        return "⏳ Too many new usernames are being registered right now. Please try again later."
    return None


def _removed_note(removed: list) -> str:
    if not removed:
        return ""
    names = ", ".join(f"`{n}`" for n in removed)
    label = "Previous username" if len(removed) == 1 else "Previous usernames"
    return f"\n\n({label} {names} {'was' if len(removed) == 1 else 'were'} unlinked)"


def _withdraw_group_invite(bot, accid: int, claim: dict, actor_fp) -> str:
    """After a group's name was removed by the key that registered it: withdraw the invite the bot
    issued for it, so that saved copies of the link stop working. The next /link in the group gets a new
    one. When the admin removes somebody else's name, or one with no recorded key (to hand it over),
    the invite stays. Links the bot did not issue, and the admin's extra names, are left alone too.
    Returns a note for the reply."""
    if not _is_registrant([claim], actor_fp):
        return ""
    link = claim.get("invite_link") or ""
    if str(claim.get("claimed_by_chat_id")).startswith("admin_") or claim.get("owner_account_id") not in (None, accid):
        return ""
    fingerprint = identicon.parse_invite_metadata(link, light=True).get("fingerprint")
    if not fingerprint or fingerprint != dc_fingerprint.get_self_fingerprint(bot.rpc, accid):
        return ""
    if database.is_group_shared(claim["username"], link):
        return ""
    try:
        # the core recognises its own invite on i.delta.chat, not on a mirror domain
        official = to_official_invite_link(link)
        found = bot.rpc.check_qr(accid, official)
        kind = found.get("kind") if isinstance(found, dict) else getattr(found, "kind", None)
        if kind not in ("withdrawVerifyGroup", "withdrawJoinBroadcast"):
            return ""
        bot.rpc.set_config_from_qr(accid, official)
    except Exception as e:
        bot.logger.warning(f"Could not withdraw the invite of @{claim['username']}: {e}")
        return "\n\n⚠️ Its invite link could not be withdrawn and may still work."
    return "\n\nThe invite link issued for it no longer works."


# --- DELTA CHAT BOT EVENT HANDLERS ---


def _bootstrap_closed() -> bool:
    """set_admin.py --reset: nobody becomes admin by asking until a new one is set on the server."""
    return (
        database.get_config("admin_bootstrap_closed") == "1"
        and not database.get_admin_email()
        and not database.get_admin_fingerprint()
    )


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
        f"When the member who registered a group's username unlinks it, its invite link is withdrawn too.\n"
        f"/donate — Support bot development ❤️\n"
        f"/help — Show this help message\n\n"
    )

    is_actually_admin = _is_dc_admin(bot, accid, from_id)
    if (not admin_email or not database.get_admin_fingerprint()) and not _bootstrap_closed():
        help_text += f"**Initialisation Command:**\n" f"/initadmin — Claim bot ownership or link admin fingerprint\n\n"

    if is_actually_admin:
        admin_fp = database.get_admin_fingerprint()
        fp_suffix = f" ({admin_fp[-8:].upper()})" if admin_fp else ""
        help_text += f"👑 **Admin:** `{admin_email}`{fp_suffix}\n\n"
        help_text += (
            f"**Admin Commands:**\n"
            f"/names [page] — List registered usernames, newest first\n"
            f"/unlink <name> [<name> …] — Force unlink registered usernames\n"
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

    if _bootstrap_closed():
        reply("❌ /initadmin is off. Set the admin with `set_admin.py` on the server.")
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
            refusal = _claim_refusal(
                target_username, accid, msg.chat_id, msg.from_id, sender_fp, existing_claim, bot.logger
            )
            if refusal:
                reply(refusal)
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

        owner_fp = sender_fp
        if is_admin:
            # A change made by the admin leaves the member who registered the group's name in charge of it
            owner_fp = next(
                (c["owner_fingerprint"] for c in chat_claims if c.get("owner_kind") in (None, "group")), None
            )

        actor_fp = sender_fp
        if is_admin:
            actor_fp, _info = _key_of_contact(bot, accid, msg.from_id)
        stored = database.claim_username(
            target_username,
            invite_url,
            msg.chat_id,
            verified=True,  # made by the bot for this group, or set by the admin
            owner_kind="group",
            owner_fingerprint=owner_fp,
            owner_account_id=accid,
            actor_fingerprint=actor_fp,
            by_admin=is_admin,
        )
        for name in [target_username] + stored["removed"]:
            identicon.clear_png_cache(name)

        reply(
            f"Done! This group chat's invite link is now:\n{base_url}/{target_username}"
            + _removed_note(stored["removed"])
        )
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

    if not is_admin:
        if len(invite_url) > MAX_INVITE_LINK_LENGTH:
            reply("❌ This link is too long to be an invite link.")
            return
        # only the parameters an invite link has, each once: every app then reads what the pages show
        invite_url = normalize_invite_link(invite_url)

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
        refusal = _claim_refusal(
            target_username, accid, msg.chat_id, msg.from_id, sender_fp, existing_claim, bot.logger
        )
        if refusal:
            reply(refusal)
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

    owner = {
        "verified": True,
        "owner_kind": "contact",
        "owner_fingerprint": sender_fp,
        "owner_account_id": accid,
        "owner_contact_id": msg.from_id,
    }
    claim_owner = msg.chat_id

    # For Admin: allow registering multiple custom usernames (channels, groups, aliases) without
    # replacing the admin's personal claim or each other. Only a link with the admin's own key is the
    # personal claim; every other name is stored on its own as admin_<name>.
    if is_admin:
        own_fp = (sender_fp or "").upper()
        is_own_link = bool(own_fp) and not is_channel_or_group and meta.get("fingerprint", "").upper() == own_fp
        if not is_own_link:
            claim_owner = f"admin_{target_username}"
            if is_channel_or_group:
                owner = {"verified": True, "owner_kind": "admin", "owner_account_id": accid}
            else:
                owner["owner_kind"] = "admin"  # set by the admin, so the sync must not judge it
        # names that older versions stored on the admin chat itself
        keep = []
        for claim in database.get_chat_claims(msg.chat_id, account_id=accid):
            if claim["username"] == target_username or claim.get("owner_kind") == "group":
                continue
            if (claim.get("owner_fingerprint") or "").upper() not in ("", own_fp):
                continue
            claim_meta = identicon.parse_invite_metadata(claim["invite_link"], light=True)
            personal = claim_meta.get("target_type") == "contact" and claim_meta.get("fingerprint", "").upper() == own_fp
            if not personal:
                keep.append(claim["username"])
        database.move_to_admin_names(keep)

    taken_over = bool(
        is_admin and existing_claim
        and not _claim_is_owned(existing_claim, accid, msg.chat_id, sender_fp, False)
        and not str(existing_claim.get("claimed_by_chat_id")).startswith("admin_")
    )
    # what this replaces in a 1:1 chat is the sender's own claim, so a released name is held for them
    stored = database.claim_username(target_username, invite_url, claim_owner, actor_fingerprint=sender_fp, **owner)
    for name in [target_username] + stored["removed"]:
        identicon.clear_png_cache(name)

    reply_text = f"Done! The invite link for **{target_username}** is now:\n{base_url}/{target_username}"
    if meta.get("arcanechat_only"):
        reply_text += (
            "\n\n⚠️ **ArcaneChat only:** this is an ArcaneChat admin group. It opens only in "
            "ArcaneChat (https://arcanechat.me); Delta Chat would open a 1:1 chat with the inviter instead."
        )
    if taken_over:
        reply_text += f"\n\n(`{target_username}` was registered to another user or chat before)"
    reply_text += _removed_note(stored["removed"])

    reply(reply_text)


@dc_cli.on(events.NewMessage(command="/names"))
def names_command(bot, accid, event):
    """Admin, in a private chat: the registered names, newest first, a page at a time."""
    msg = event.msg

    def reply(text: str):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=text))

    if not _is_dc_admin(bot, accid, msg.from_id):
        reply("❌ This command is only for the administrator.")
        return
    if not _is_private_chat(bot, accid, msg.chat_id):
        reply("❌ /names can only be used in a private 1:1 chat with the bot.")
        return

    parts = event.payload.split()
    page = int(parts[0]) if parts and re.fullmatch(r"[0-9]{1,6}", parts[0]) else 1
    page = max(page, 1)
    total = database.get_username_count()
    rows = database.list_usernames(NAMES_PAGE_SIZE, (page - 1) * NAMES_PAGE_SIZE)
    pages = max(1, -(-total // NAMES_PAGE_SIZE))
    lines = [f"📋 {total} usernames, page {page} of {pages}"]
    for row in rows:
        key = (row.get("owner_fingerprint") or "")[-8:] or "-"
        lines.append(
            f"{row['username']} · {row.get('owner_kind') or 'old'} · {(row.get('linked_at') or '')[:10]}"
            f" · key {key}" + ("" if row.get("verified") else " · not verified")
        )
    reply("\n".join(lines))


@dc_cli.on(events.NewMessage(command="/unlink"))
def unlink_command(bot, accid, event):
    msg = event.msg
    payload = event.payload.strip()

    def reply(text: str):
        _dc_send_msg_with_stats(bot, accid, msg.chat_id, MsgData(text=text))

    # Case 1: /unlink <name> [<name> …] (Admin forced unlinking)
    if payload:
        if not _is_dc_admin(bot, accid, msg.from_id):
            reply("❌ Admin privileges required to unlink other users' usernames.")
            return

        targets = list(dict.fromkeys(p.lower() for p in payload.split()))
        if len(targets) > BULK_UNLINK_LIMIT:
            reply(f"❌ At most {BULK_UNLINK_LIMIT} usernames at a time.")
            return
        admin_fp, _info = _key_of_contact(bot, accid, msg.from_id)
        # invites are withdrawn for a single name only: it takes two core calls per name
        claim = database.get_username_claim(targets[0]) if len(targets) == 1 else None
        unlinked, freed = database.admin_unlink_usernames(targets, actor_fingerprint=admin_fp)
        for name in unlinked:
            identicon.clear_png_cache(name)
        lines = [f"✅ Username `{name}` has been unlinked." for name in unlinked]
        lines += [f"✅ The hold on `{name}` has been removed." for name in freed]
        lines += [f"❌ Username `{name}` not found." for name in targets if name not in unlinked + freed]
        note = _withdraw_group_invite(bot, accid, claim, admin_fp) if claim and unlinked else ""
        reply("\n".join(lines) + note)
        return

    # Case 2: /unlink without parameters (Unlink current chat's username): only the chat's own
    # claim, of this account, and only for the key that made it (in a group also for the admin)
    note = ""
    if is_group_chat(bot, accid, msg.chat_id):
        claims = database.get_chat_claims(msg.chat_id, account_id=accid)
        unbound = None
        if claims:
            sender_fp, _info = _key_of_contact(bot, accid, msg.from_id)
            registrant = _is_registrant(claims, sender_fp)
            if not registrant and not _is_dc_admin(bot, accid, msg.from_id):
                reply(GROUP_PERMISSION_REPLY)
                return
            unbound = claims[0]["username"]
            database.unlink_username(unbound, actor_fingerprint=sender_fp, by_admin=not registrant)
            note = _withdraw_group_invite(bot, accid, claims[0], sender_fp)
    else:
        sender_fp, _info = _key_of_contact(bot, accid, msg.from_id)
        unbound = database.unlink_chat_username(
            msg.chat_id, account_id=accid, sender_fingerprint=sender_fp, require_key=True
        )
    if unbound:
        identicon.clear_png_cache(unbound)
        reply(f"✅ Username `{unbound}` has been unlinked from this chat." + note)
    else:
        reply("You don't have a registered username linked to this chat.")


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

