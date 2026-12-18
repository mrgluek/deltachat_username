"""Keep personal invite links in sync with their owner's contact: address, relays and name.

A link is only touched when the key of the contact in the claiming 1:1 chat has the link's
fingerprint, so a link registered for another profile is never rewritten with the sender's data.
The same comparison decides a claim's `verified` flag (the link's key is the owner's key).

Cost of the hourly pass (v1.19.0): one database read, the contacts of all claims in batches of
CONTACT_BATCH (`get_contacts_by_ids`), one `get_contact_encryption_info` per claim that still needs
its key and relays checked, and one transaction for all changes. Group claims and claims that are
already verified with a non-personal link need no RPC call at all. Older versions made up to five
RPC calls per claim and opened a database connection per changed claim.

Relay changes reach the bot as core "keyupdate" messages (core 2.60+): the core merges the new
key with its relay list and trashes the message, so no NewMessage event fires. That's why
`sync_all_claims` also runs periodically from bot.py, not only on incoming messages.
"""
import re
import time
from typing import Dict, List, Optional

import database
import dc_fingerprint
import identicon
from dc_helpers import _is_private_chat

# How often bot.py re-checks every personal link against the core's contact data
SYNC_INTERVAL_SECONDS = 3600

# get_contacts_by_ids is asked for this many contacts at a time
CONTACT_BATCH = 200

# A claimed chat's own messages re-check its link at most this often
MESSAGE_SYNC_MIN_INTERVAL = 300
_last_message_sync: Dict[tuple, float] = {}

# A claim whose chat cannot be resolved (deleted chat) is tried again after this long, not every pass
UNRESOLVED_RETRY_SECONDS = 86400
_unresolved_until: Dict[tuple, float] = {}

# Contact ids up to this one are special (self, info, device...) in the core
_LAST_SPECIAL_CONTACT_ID = 9


def parse_relays(encryption_info: str) -> List[str]:
    """Relay addresses from get_contact_encryption_info: the lines after "Relays:".

    The core lists the relays published in the contact's key there. An empty list means
    the key has none (older clients) or the format changed; callers then keep `r` as is."""
    if not encryption_info:
        return []
    parts = re.split(r"^Relays:\s*$", encryption_info, maxsplit=1, flags=re.MULTILINE)
    if len(parts) < 2:
        return []
    relays = []
    for line in parts[1].strip().splitlines():
        line = line.strip()
        if not line:
            break
        if "@" in line and " " not in line:
            relays.append(line)
    return relays


def _link_summary(link: str) -> dict:
    return identicon.parse_invite_metadata(link, light=True)


def is_key_contact(contact) -> bool:
    """False only for a contact the core explicitly marks as an address contact. Core 2.71 removed
    the `is_key_contact` field (every contact there is a key contact), so an absent field counts as
    a key contact; the fingerprint comparison that follows decides what is trusted."""
    return bool(contact) and getattr(contact, "is_key_contact", True) is not False


def evaluate_claim(claim: dict, contact, info: str, self_fp: Optional[str], contact_id=None) -> dict:
    """What should change in a claim given its owner's contact and encryption info: a dict of
    column updates (empty if nothing). Pure: no RPC and no database access."""
    meta = _link_summary(claim.get("invite_link") or "")
    if not meta.get("fingerprint") or not contact or not is_key_contact(contact):
        return {}
    fp = dc_fingerprint.fingerprint_from_info(info, self_fp, contact_id)
    if fp is None:
        return {}  # the contact's key is not known: leave the claim as it is
    update: dict = {}
    if fp != meta["fingerprint"]:
        # The link is not this contact's: it can't be shown as theirs, and it is never rewritten
        if claim.get("verified"):
            update["verified"] = False
        return update
    if not claim.get("verified"):
        update["verified"] = True
    if (claim.get("owner_fingerprint") or "").upper() != fp:
        update["owner_fingerprint"] = fp
    # Group, channel and ArcaneChat links describe a chat, not the contact
    if meta.get("target_type") == "contact":
        updated_link, changed = identicon.update_invite_link_contact_info(
            claim["invite_link"],
            new_email=getattr(contact, "address", ""),
            # auth_name is the name the contact set; display_name falls back to the address
            new_display_name=getattr(contact, "auth_name", "") or getattr(contact, "name", ""),
            new_relays=parse_relays(info),
        )
        if changed:
            update["invite_link"] = updated_link
    return update


def _expect(row: dict) -> dict:
    """What the claim looked like when it was read: the write is skipped if it changed meanwhile."""
    return {"expect_chat": row.get("claimed_by_chat_id"), "expect_link": row.get("invite_link")}


def _apply(updates: List[dict], logger=None) -> int:
    """Write updates in one transaction and drop the cached cards of the names that changed."""
    if not updates:
        return 0
    database.apply_sync_updates(updates)
    link_changed = 0
    for u in updates:
        if "invite_link" in u or "verified" in u:
            identicon.clear_png_cache(u["username"])
        if "invite_link" in u:
            link_changed += 1
            if logger:
                logger.info(f"Contact sync: updated invite link of @{u['username']}")
    return link_changed


def sync_claim(bot, accid: int, claim: dict, contact_id: int) -> bool:
    """Update one claim from the contact's current data (used on a claimed chat's message).
    Two RPC calls. Returns True if the stored link changed."""
    if claim.get("owner_kind") in ("group", "admin"):
        return False
    meta = _link_summary(claim.get("invite_link") or "")
    if not meta.get("fingerprint"):
        return False
    contact = bot.rpc.get_contact(accid, contact_id)
    if not contact or not is_key_contact(contact):
        return False
    info = bot.rpc.get_contact_encryption_info(accid, contact_id)
    self_fp = dc_fingerprint.get_self_fingerprint(bot.rpc, accid)
    update = evaluate_claim(claim, contact, info, self_fp, contact_id)
    if not update:
        return False
    update["username"] = claim["username"]
    update.update(_expect(claim))
    return bool(_apply([update], bot.logger))


def sync_message(bot, accid: int, chat_id: int, from_id: int) -> bool:
    """Re-check the claim of the chat a message came in on, at most every MESSAGE_SYNC_MIN_INTERVAL
    seconds per chat (the previous code ran this, with up to five RPC calls, on every message)."""
    if not from_id:
        return False
    key = (accid, chat_id)
    now = time.monotonic()
    last = _last_message_sync.get(key)
    if last is not None and now - last < MESSAGE_SYNC_MIN_INTERVAL:
        return False
    if len(_last_message_sync) > 5000:
        _last_message_sync.clear()
    _last_message_sync[key] = now
    claim = database.get_username_by_chat(str(chat_id), account_id=accid)
    if not claim or not claim.get("invite_link"):
        return False
    # Judge a claim only by its own owner's messages (a stranger in a recycled chat id must not be able
    # to make a key mismatch that unverifies someone else's claim)
    if claim.get("owner_contact_id") and claim["owner_contact_id"] != from_id:
        return False
    return sync_claim(bot, accid, claim, from_id)


def _single_contact_id(bot, accid: int, chat_id: int) -> Optional[int]:
    """The other member of a 1:1 chat, or None for groups and missing chats."""
    if not _is_private_chat(bot, accid, chat_id):
        return None
    chat = bot.rpc.get_full_chat_by_id(accid, chat_id)
    contact_ids = [c for c in (getattr(chat, "contact_ids", None) or []) if c > _LAST_SPECIAL_CONTACT_ID]
    return contact_ids[0] if len(contact_ids) == 1 else None


def _contacts_by_id(bot, accid: int, ids) -> dict:
    found: dict = {}
    wanted = sorted(set(ids))
    for i in range(0, len(wanted), CONTACT_BATCH):
        try:
            result = bot.rpc.get_contacts_by_ids(accid, wanted[i : i + CONTACT_BATCH]) or {}
        except Exception as e:
            bot.logger.debug(f"Contact sync: get_contacts_by_ids failed: {e}")
            continue
        for key, contact in result.items():
            try:
                found[int(key)] = contact
            except (TypeError, ValueError):
                continue
    return found


def sync_all_claims(bot, accid: int) -> int:
    """Re-check the claims of numeric chats (not admin_<name>). Returns how many links changed.

    Per pass: 1 database read, 1 database write transaction, ceil(claims / CONTACT_BATCH) batched
    contact reads, and one encryption-info call for each claim whose key or relays are still to be
    checked. Claims whose owner chat was never resolved (rows from before v1.19.0) cost two more
    calls once; the result is stored."""
    rows = [r for r in database.get_sync_rows() if r.get("owner_account_id") in (None, accid)]
    updates: List[dict] = []
    self_fp = None
    need_contact: List[dict] = []

    for row in rows:
        username = row["username"]
        kind = row.get("owner_kind")
        try:
            if kind is None:
                retry_key = (accid, username)
                if _unresolved_until.get(retry_key, 0) > time.monotonic():
                    continue
                try:
                    contact_id = _single_contact_id(bot, accid, int(row["claimed_by_chat_id"]))
                except Exception:
                    _unresolved_until[retry_key] = time.monotonic() + UNRESOLVED_RETRY_SECONDS
                    raise
                kind = "contact" if contact_id else "group"
                row["owner_kind"], row["owner_contact_id"] = kind, contact_id
                updates.append({
                    "username": username, "owner_kind": kind, "owner_contact_id": contact_id,
                    "owner_account_id": accid, **_expect(row),
                })
            meta = _link_summary(row.get("invite_link") or "")
            if not meta.get("fingerprint"):
                continue
            if kind == "group":
                # A group link made by the bot carries the bot's own key (a link typed in by a member does not)
                if not row.get("verified"):
                    if self_fp is None:
                        self_fp = dc_fingerprint.get_self_fingerprint(bot.rpc, accid) or ""
                    if self_fp and meta["fingerprint"] == self_fp:
                        updates.append({"username": username, "verified": True, **_expect(row)})
                continue
            if not row.get("owner_contact_id"):
                continue
            if (not row.get("verified")) or meta.get("target_type") == "contact" or not row.get("owner_fingerprint"):
                need_contact.append(row)
        except Exception as e:
            bot.logger.debug(f"Contact sync: @{username} (chat {row['claimed_by_chat_id']}) skipped: {e}")

    if need_contact:
        contacts = _contacts_by_id(bot, accid, [r["owner_contact_id"] for r in need_contact])
        if self_fp is None:
            self_fp = dc_fingerprint.get_self_fingerprint(bot.rpc, accid) or ""
        for row in need_contact:
            contact = contacts.get(row["owner_contact_id"])
            if not contact or not is_key_contact(contact):
                continue
            try:
                info = bot.rpc.get_contact_encryption_info(accid, row["owner_contact_id"])
                update = evaluate_claim(row, contact, info, self_fp or None, row["owner_contact_id"])
            except Exception as e:
                bot.logger.debug(f"Contact sync: @{row['username']} skipped: {e}")
                continue
            if update:
                update["username"] = row["username"]
                update.update(_expect(row))
                updates.append(update)

    return _apply(updates, bot.logger)
