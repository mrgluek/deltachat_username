import json
import os
import re
import time
from typing import Optional

from deltachat2 import MsgData

import database
import dc_fingerprint
from ratelimit import SlidingWindowLimiter

# Attachments over 64 KB are not downloaded automatically: the bot only reads commands
DOWNLOAD_LIMIT = 65536

# Messages and their files older than 24 hours are deleted from the local core storage
DELETE_DEVICE_AFTER = 86400


def configure_bot_profile(bot, accid: int):
    """Configure bot display name, status text, and avatar icon from environment or default files."""
    try:
        bot_name = os.environ.get("DISPLAY_NAME")
        if not bot_name and os.path.exists("/data/options.json"):
            try:
                with open("/data/options.json", "r", encoding="utf-8") as f:
                    opts = json.load(f)
                    bot_name = opts.get("display_name", "").strip()
            except Exception:
                pass
        if not bot_name:
            bot_name = "Username Bot"
        bot.rpc.set_config(accid, "displayname", bot_name)
    except Exception as e:
        bot.logger.warning(f"Failed to set displayname: {e}")

    try:
        status_text = os.environ.get("STATUS_TEXT")
        if not status_text and os.path.exists("/data/options.json"):
            try:
                with open("/data/options.json", "r", encoding="utf-8") as f:
                    opts = json.load(f)
                    status_text = opts.get("status_text", "").strip()
            except Exception:
                pass
        if not status_text:
            status_text = "Short custom invite link service for Delta Chat: https://d.gluek.info"
        bot.rpc.set_config(accid, "selfstatus", status_text)
    except Exception as e:
        bot.logger.warning(f"Failed to set selfstatus: {e}")

    try:
        avatar_env = os.environ.get("AVATAR_PATH")
        avatar_paths = []
        base_dir = os.path.dirname(os.path.abspath(__file__))

        if avatar_env:
            if os.path.isabs(avatar_env):
                avatar_paths.append(avatar_env)
            else:
                avatar_paths.append(os.path.join(base_dir, avatar_env))
                avatar_paths.append(os.path.abspath(avatar_env))

        avatar_paths.extend(
            [
                os.path.join(base_dir, "icon.png"),
                os.path.join(base_dir, "icon.jpg"),
                os.path.join(base_dir, "icon.jpeg"),
            ]
        )

        for path in avatar_paths:
            if os.path.exists(path):
                bot.rpc.set_config(accid, "selfavatar", path)
                bot.logger.info(f"Avatar set from {path}")
                break
    except Exception as e:
        bot.logger.warning(f"Failed to set selfavatar: {e}")

    try:
        bot.rpc.set_config(accid, "download_limit", str(DOWNLOAD_LIMIT))
    except Exception as e:
        bot.logger.warning(f"Failed to set download_limit: {e}")

    try:
        bot.rpc.set_config(accid, "delete_device_after", str(DELETE_DEVICE_AFTER))
    except Exception as e:
        bot.logger.warning(f"Failed to set delete_device_after: {e}")


def is_group_chat(bot, accid: int, chat_id: int) -> bool:
    """
    Determine if a chat is a group chat using Delta Chat RPC basic info,
    full chat info, and chat contacts fallback. Matches standard implementation across all repository bots.
    """
    # 1. Primary check: get_basic_chat_info
    try:
        chat_info = bot.rpc.get_basic_chat_info(accid, chat_id)
        if chat_info:
            if isinstance(chat_info, dict):
                chat_type = chat_info.get("chat_type") or chat_info.get("chatType")
                type_val = chat_info.get("type")
            else:
                chat_type = getattr(chat_info, "chat_type", None) or getattr(chat_info, "chatType", None)
                type_val = getattr(chat_info, "type", None)

            if chat_type is not None:
                if str(chat_type).lower() in ("group", "verifiedgroup", "channel"):
                    return True
                if str(chat_type).lower() == "single":
                    return False

            if type_val is not None:
                if str(type_val) in ("100", "120", "130"):
                    return True
                if str(type_val) in ("1", "single"):
                    return False
    except Exception as e:
        bot.logger.debug(f"get_basic_chat_info failed for chat {chat_id}: {e}")

    # 2. Secondary check: get_full_chat_by_id
    try:
        chat_info = bot.rpc.get_full_chat_by_id(accid, chat_id)
        if chat_info:
            if isinstance(chat_info, dict):
                chat_type = chat_info.get("chat_type") or chat_info.get("chatType")
                type_val = chat_info.get("type")
            else:
                chat_type = getattr(chat_info, "chat_type", None) or getattr(chat_info, "chatType", None)
                type_val = getattr(chat_info, "type", None)

            if chat_type is not None:
                if str(chat_type).lower() in ("group", "verifiedgroup", "channel"):
                    return True
                if str(chat_type).lower() == "single":
                    return False

            if type_val is not None:
                if str(type_val) in ("100", "120", "130"):
                    return True
                if str(type_val) in ("1", "single"):
                    return False
    except Exception as e:
        bot.logger.debug(f"get_full_chat_by_id failed for chat {chat_id}: {e}")

    # 3. Tertiary fallback: get_chat_contacts length check
    try:
        contacts = bot.rpc.get_chat_contacts(accid, chat_id)
        if isinstance(contacts, list):
            if len(contacts) > 1:
                return True
            if len(contacts) == 1:
                return False
    except Exception as e:
        bot.logger.debug(f"get_chat_contacts failed for chat {chat_id}: {e}")

    return False


# --- LIMITS ON COMMANDS ---
# Every command can make the bot send a message (a /username reply carries an image) to everyone in the
# chat, and each handler costs database and RPC work on the single event thread. A sender over its
# budget is not answered at all: no reply is sent, so the limit cannot be used to make the bot talk.
COMMAND_RATE_LIMIT = int(os.getenv("COMMAND_RATE_LIMIT", "8"))  # per sender
COMMAND_CHAT_RATE_LIMIT = int(os.getenv("COMMAND_CHAT_RATE_LIMIT", "20"))  # per chat, all senders together
COMMAND_RATE_WINDOW = int(os.getenv("COMMAND_RATE_WINDOW", "60"))  # seconds
# All senders together, the admin excepted: keeps the bot under its relay's sending limit
COMMAND_GLOBAL_RATE_LIMIT = int(os.getenv("COMMAND_GLOBAL_RATE_LIMIT", "40"))
# The commands this bot answers; others (another bot's in a shared group) don't use the global budget
BOT_COMMANDS = frozenset(
    {
        "/help", "/donate", "/initadmin", "/username", "/link", "/unlink", "/names", "/verify", "/url",
        "/inviteurl", "/stats", "/transports", "/addtransport", "/rmtransport", "/setprimary", "/resilient",
    }
)
_global_limiter = SlidingWindowLimiter(COMMAND_GLOBAL_RATE_LIMIT, COMMAND_RATE_WINDOW)
# that the global budget is used up is logged once per window, not on every dropped command
_global_log = SlidingWindowLimiter(1, COMMAND_RATE_WINDOW)
_sender_limiter = SlidingWindowLimiter(COMMAND_RATE_LIMIT, COMMAND_RATE_WINDOW)
_chat_limiter = SlidingWindowLimiter(COMMAND_CHAT_RATE_LIMIT, COMMAND_RATE_WINDOW)


def command_allowed(
    accid: int, chat_id: int, from_id: int, command: str = "", is_admin=None, logger=None
) -> bool:
    """Count one command against the sender's, the chat's and the global budget. `is_admin` is only
    asked when the global budget is used up."""
    if not _sender_limiter.hit((accid, from_id)):
        return False  # a sender over their own budget must not use up the chat's budget for the others
    if not _chat_limiter.hit((accid, chat_id)):
        return False
    if command not in BOT_COMMANDS or _global_limiter.hit("all"):
        return True
    if is_admin and is_admin():
        return True
    if logger and _global_log.hit("all"):
        logger.warning(
            f"Global limit of {COMMAND_GLOBAL_RATE_LIMIT} commands per {COMMAND_RATE_WINDOW} s reached: "
            "not answering until the window has passed"
        )
    return False


def prune_command_limits() -> None:
    _sender_limiter.prune()
    _chat_limiter.prune()
    now = time.monotonic()
    for chat_key in [k for k, (ts, _) in list(_other_bot_cache.items()) if now - ts > OTHER_BOT_CACHE_SECONDS]:
        _other_bot_cache.pop(chat_key, None)


def clear_command_limits() -> None:
    _sender_limiter.clear()
    _chat_limiter.clear()
    _global_limiter.clear()
    _global_log.clear()
    _other_bot_cache.clear()


# "Does this group have another bot": a group of 500 members needs up to 500 get_contact calls to
# tell, so the answer is kept per chat for an hour
OTHER_BOT_CACHE_SECONDS = 3600
_other_bot_cache: dict = {}


def _group_has_other_bot(bot, accid: int, chat_id: int) -> bool:
    key = (accid, chat_id)
    hit = _other_bot_cache.get(key)
    if hit and time.monotonic() - hit[0] < OTHER_BOT_CACHE_SECONDS:
        return hit[1]
    result = False
    try:
        contacts = bot.rpc.get_chat_contacts(accid, chat_id)
        bot_count = 0
        for contact_id in contacts:
            if contact_id == 1:
                bot_count += 1
                continue
            c = bot.rpc.get_contact(accid, contact_id)
            if getattr(c, "is_bot", False):
                bot_count += 1
                if bot_count > 1:
                    break
        result = bot_count > 1
    except Exception:
        pass  # kept as "no other bot" for the hour too, so a failing scan is not repeated per message
    if len(_other_bot_cache) > 5000:
        _other_bot_cache.clear()
    _other_bot_cache[key] = (time.monotonic(), result)
    return result


def setup_custom_command_parser(bot, allowed_prefixes):
    parse_command_unlimited = bot._parse_command

    def original_parse_command(accid: int, event) -> None:
        parse_command_unlimited(accid, event)
        # Throttle here, in front of every command handler
        command = getattr(event, "command", "")
        if command and not command_allowed(
            accid, event.msg.chat_id, event.msg.from_id, command,
            is_admin=lambda: _is_dc_admin(bot, accid, event.msg.from_id),
            logger=bot.logger,
        ):
            bot.logger.debug(f"Command {event.command} from contact {event.msg.from_id} dropped: rate limit")
            event.command = ""
            event.payload = ""

    def custom_parse_command(accid: int, event) -> None:
        text = event.msg.text
        if not text:
            original_parse_command(accid, event)
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0]
        
        if "@" in cmd:
            cmd_name, suffix = cmd.split("@", 1)
            suffix_lower = suffix.lower()
            
            if suffix_lower:
                try:
                    self_address = bot.rpc.get_contact(accid, 1).address.lower()
                except Exception:
                    self_address = ""
                
                matched = False
                for p in allowed_prefixes:
                    if suffix_lower.startswith(p.lower()) or p.lower().startswith(suffix_lower):
                        matched = True
                        break
                if not matched and self_address and suffix_lower == self_address:
                    matched = True
                
                if matched:
                    new_text = cmd_name
                    if len(parts) > 1:
                        new_text += " " + parts[1]
                    
                    original_text = event.msg.text
                    event.msg["text"] = new_text
                    try:
                        original_parse_command(accid, event)
                    finally:
                        event.msg["text"] = original_text
                else:
                    event.command = ""
                    event.payload = ""
            else:
                original_parse_command(accid, event)
        else:
            original_parse_command(accid, event)
            
            # /help is not suppressed: plain /help in a group is answered privately (see help_command)
            if event.command == "/stats":
                try:
                    chat = bot.rpc.get_chat(accid, event.msg.chat_id)
                    is_group = getattr(chat, "chat_type", "Single") != "Single"
                except Exception:
                    is_group = False

                # The member scan is made at most once an hour per chat, whoever asks
                if is_group and _group_has_other_bot(bot, accid, event.msg.chat_id):
                    event.command = ""
                    event.payload = ""

    bot._parse_command = custom_parse_command


def _is_private_chat(bot, accid: int, chat_id: int) -> bool:
    """Check if the given chat is a 1:1 private chat."""
    return not is_group_chat(bot, accid, chat_id)


def _is_dc_admin(bot, accid: int, from_id: int) -> bool:
    """Check whether a contact is an authorized administrator.

    Once a fingerprint is pinned, it alone decides: the contact's key must be exactly that key, and
    an address match counts for nothing (anyone can register an address that the owner has given up).
    Without a pinned fingerprint, a contact that writes from the admin address and has a key is the
    admin, and that key is pinned right away, so the address is trusted only until the first
    encrypted message."""
    admin_email = database.get_admin_email()
    admin_fp = database.get_admin_fingerprint()

    if not admin_email and not admin_fp:
        return False

    try:
        if admin_fp:
            fp = _get_contact_fingerprint(bot, accid, from_id)
            return bool(fp) and fp.strip().upper() == admin_fp.upper()

        contact = bot.rpc.get_contact(accid, from_id)
        if not (contact.address and contact.address.strip().lower() == admin_email.lower()):
            return False
        fp = _get_contact_fingerprint(bot, accid, from_id, contact=contact)
        if not fp:
            return False
        database.set_admin_fingerprint(fp.strip().upper())
        return True
    except Exception:
        return False


def _get_contact_fingerprint(bot, accid: int, contact_id: int, contact=None) -> Optional[str]:
    """The contact's key fingerprint, or None; see dc_fingerprint. `contact` is unused, kept for callers."""
    return dc_fingerprint.get_contact_fingerprint(bot.rpc, accid, contact_id)


def _dc_send_msg_with_stats(bot, accid: int, chat_id: int, msg_data: MsgData):
    """Send a message via Delta Chat RPC."""
    bot.rpc.send_msg(accid, chat_id, msg_data)
