import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List

DB_PATH = os.getenv("DB_PATH", "username.db")
_lock = threading.Lock()

# A name released by its owner is kept for the same key for this long (0 turns it off), so that links
# already published under it do not start to lead somewhere else at once
NAME_HOLD_DAYS = int(os.getenv("NAME_HOLD_DAYS", "30"))
# At most this many released names are kept for one key; the oldest is freed first. Without a limit,
# renaming again and again would keep any number of names out of use
NAME_HOLDS_PER_KEY = int(os.getenv("NAME_HOLDS_PER_KEY", "5"))


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db():
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()

            # Config table for admin settings, base_url, etc.
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS config (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            ''')

            # Usernames mapping table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS usernames (
                    username TEXT PRIMARY KEY,
                    invite_link TEXT NOT NULL,
                    claimed_by_chat_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    linked_at TEXT
                )
            ''')
            # linked_at (v1.18.0) keeps the claim date: contact sync rewrites the link and bumps
            # updated_at, which used to make the card show the sync time as "Linked".
            # Older rows only have updated_at, so it is the best guess for their claim date.
            columns = [r[1] for r in cursor.execute("PRAGMA table_info(usernames)")]
            if "linked_at" not in columns:
                cursor.execute("ALTER TABLE usernames ADD COLUMN linked_at TEXT")
            cursor.execute("UPDATE usernames SET linked_at = updated_at WHERE linked_at IS NULL")
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_usernames_chat_id ON usernames(claimed_by_chat_id)')

            # v1.19.0: who owns a claim and whether the link is proven to belong to them.
            #   verified            1 = the link's key is the claimant's own key (checked by the bot), the
            #                       link was issued by the bot for the group, or the admin set it
            #   owner_kind          'contact' (1:1 chat), 'group', 'admin'; NULL = old row, resolved by the sync
            #   owner_fingerprint   the owner's key; the chat id alone is no proof of who owns a claim
            #   owner_account_id    the core account the chat id belongs to
            #   owner_contact_id    the other member of a 1:1 chat, so the sync needs no chat lookups
            if "verified" not in columns:
                for column, ddl in (
                    ("verified", "INTEGER NOT NULL DEFAULT 0"),
                    ("owner_kind", "TEXT"),
                    ("owner_fingerprint", "TEXT"),
                    ("owner_account_id", "INTEGER"),
                    ("owner_contact_id", "INTEGER"),
                ):
                    cursor.execute(f"ALTER TABLE usernames ADD COLUMN {column} {ddl}")
                # admin_<name> rows are only ever written for the admin
                cursor.execute(
                    "UPDATE usernames SET verified = 1, owner_kind = 'admin' WHERE claimed_by_chat_id LIKE 'admin\\_%' ESCAPE '\\'"
                )
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_usernames_owner_fp ON usernames(owner_fingerprint)')

            # Released names still kept for their previous owner (see NAME_HOLD_DAYS)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS released_names (
                    username TEXT PRIMARY KEY,
                    owner_fingerprint TEXT NOT NULL,
                    released_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL
                )
            ''')

            # Pending username state table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS pending_usernames (
                    chat_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
            ''')

            # Transport statistics table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS transport_stats (
                    addr TEXT PRIMARY KEY,
                    msgs_sent INTEGER DEFAULT 0,
                    msgs_received INTEGER DEFAULT 0,
                    last_sent_at INTEGER,
                    last_received_at INTEGER
                )
            ''')

            conn.commit()
        finally:
            conn.close()


# The admin address and key and the two base URLs are read on every incoming message, command and page
# request. The running bot caches them for a few seconds (enable_config_cache(), called at start;
# set_admin.py runs in another process, so it cannot invalidate this cache: a change there takes effect
# after at most CONFIG_CACHE_TTL seconds). Off (0) until enabled, so that tests and scripts always
# read the table.
CONFIG_CACHE_TTL = 0.0
_CACHED_KEYS = ("admin_dc_email", "admin_dc_fingerprint", "base_url", "invite_base_url")
_config_cache: Dict[str, tuple] = {}


def enable_config_cache(ttl: Optional[float] = None):
    global CONFIG_CACHE_TTL
    CONFIG_CACHE_TTL = float(os.getenv("CONFIG_CACHE_TTL", "30")) if ttl is None else float(ttl)
    _config_cache.clear()


def invalidate_config_cache():
    _config_cache.clear()


def set_config(key: str, value: str):
    _config_cache.pop(key, None)
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, str(value) if value is not None else None))
            conn.commit()
        finally:
            conn.close()


def get_config(key: str) -> Optional[str]:
    if key in _CACHED_KEYS and CONFIG_CACHE_TTL > 0:
        hit = _config_cache.get(key)
        if hit and time.monotonic() - hit[0] < CONFIG_CACHE_TTL:
            return hit[1]
        value = _read_config(key)
        _config_cache[key] = (time.monotonic(), value)
        return value
    return _read_config(key)


def _read_config(key: str) -> Optional[str]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM config WHERE key = ?", (key,))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()


def get_admin_email() -> Optional[str]:
    db_val = get_config("admin_dc_email")
    if db_val and db_val.strip():
        return db_val.strip().lower()
    env_val = os.getenv("ADMIN_DC_EMAIL")
    return env_val.strip().lower() if env_val else None


def set_admin_email(email: str):
    if email:
        email = email.strip().lower()
    set_config("admin_dc_email", email)


def get_admin_fingerprint() -> Optional[str]:
    fp = get_config("admin_dc_fingerprint")
    if not fp:
        fp = os.getenv("ADMIN_DC_FINGERPRINT", "")
    if fp:
        cleaned = fp.strip().replace(" ", "").replace(":", "").upper()
        if re.match(r"^[0-9A-F]{32,64}$", cleaned):
            return cleaned
    return None


def set_admin_fingerprint(fp: str):
    if fp:
        cleaned = fp.strip().replace(" ", "").replace(":", "").upper()
        set_config("admin_dc_fingerprint", cleaned)
    else:
        set_config("admin_dc_fingerprint", "")


def is_authorized_sender(sender_addr: str, fingerprint: Optional[str] = None) -> bool:
    admin_email = get_admin_email()
    admin_fp = get_admin_fingerprint()

    if not admin_email and not admin_fp:
        return False

    sender_addr_clean = (sender_addr or "").strip().lower()

    if admin_email and sender_addr_clean == admin_email:
        if admin_fp:
            if fingerprint:
                fp_clean = fingerprint.strip().replace(" ", "").replace(":", "").upper()
                return admin_fp in fp_clean
            return False
        return True

    if admin_fp and fingerprint:
        fp_clean = fingerprint.strip().replace(" ", "").replace(":", "").upper()
        return admin_fp in fp_clean

    return False


def get_username_claim(username: str) -> Optional[Dict[str, Any]]:
    clean_username = username.strip().lower()
    with _lock:
        conn = get_connection()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM usernames WHERE username = ?", (clean_username,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def _owner_scope_sql(account_id: Optional[int]) -> tuple:
    """SQL and args limiting a lookup by chat id to one core account. Old rows have no account
    (NULL) and match any, until the next claim by the same chat stores it."""
    if account_id is None:
        return "", ()
    return " AND (owner_account_id IS NULL OR owner_account_id = ?)", (int(account_id),)


def _key_scope_sql(key_fingerprint: Optional[str]) -> tuple:
    """SQL and args limiting a lookup in a 1:1 chat to the claims of one key (and old rows without a
    key, except group claims)."""
    if not key_fingerprint:
        return "", ()
    return (
        " AND (owner_fingerprint = ? OR (owner_fingerprint IS NULL AND owner_kind IS NOT 'group'))",
        (key_fingerprint.upper(),),
    )


def get_username_by_chat(
    chat_id: str, account_id: Optional[int] = None, key_fingerprint: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    str_chat_id = str(chat_id)
    scope_sql, scope_args = _owner_scope_sql(account_id)
    key_sql, key_args = _key_scope_sql(key_fingerprint)
    scope_sql, scope_args = scope_sql + key_sql, scope_args + key_args
    with _lock:
        conn = get_connection()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM usernames WHERE claimed_by_chat_id = ?" + scope_sql, (str_chat_id, *scope_args)
            )
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def get_chat_claims(chat_id: str, account_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Every claim stored for a chat, whoever made it: what a change in a group would replace."""
    scope_sql, scope_args = _owner_scope_sql(account_id)
    with _lock:
        conn = get_connection()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM usernames WHERE claimed_by_chat_id = ?" + scope_sql, (str(chat_id), *scope_args)
            )
            return [dict(r) for r in cursor.fetchall()]
        finally:
            conn.close()


def count_group_claims_by_owner(owner_fingerprint: str, exclude_chat_id: Optional[str] = None) -> int:
    """How many group claims one key holds (not counting the claim of `exclude_chat_id`)."""
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM usernames WHERE owner_kind = 'group' AND owner_fingerprint = ?"
                " AND claimed_by_chat_id != ?",
                (owner_fingerprint, str(exclude_chat_id) if exclude_chat_id is not None else ""),
            )
            return cursor.fetchone()[0]
        finally:
            conn.close()


def canonical_name(username: str) -> str:
    """The form two names that read alike share: no separators, 0 as o, 1 and i as l."""
    name = username.strip().lower().replace("-", "").replace("_", "")
    return name.replace("0", "o").replace("1", "l").replace("i", "l")


def _hold_fingerprint(row: Dict[str, Any], actor_fingerprint: Optional[str], by_admin: bool) -> Optional[str]:
    """The key a released claim's name is kept for, or None when it is free at once: the owner's key,
    or for an old claim without one the key of whoever releases it. A name the admin takes from somebody
    else, and the admin's extra names (admin_<name>), are free at once."""
    if str(row["claimed_by_chat_id"]).startswith("admin_"):
        return None
    owner = (row["owner_fingerprint"] or "").upper()
    actor = (actor_fingerprint or "").upper()
    if by_admin:
        return owner if owner and owner == actor else None
    return owner or actor or None


def _release_rows(cursor, where: str, args: tuple, actor_fingerprint: Optional[str], by_admin: bool) -> List[str]:
    """Delete the claims matching `where` in the caller's transaction and keep their names on hold.
    Returns the released names."""
    columns = ("username", "claimed_by_chat_id", "owner_fingerprint")
    cursor.execute(f"SELECT {', '.join(columns)} FROM usernames WHERE {where}", args)
    rows = [dict(zip(columns, r)) for r in cursor.fetchall()]
    if not rows:
        return []
    cursor.execute(f"DELETE FROM usernames WHERE {where}", args)
    now_ts = int(time.time())
    held_for = set()
    for row in rows:
        fingerprint = _hold_fingerprint(row, actor_fingerprint, by_admin)
        if fingerprint and NAME_HOLD_DAYS > 0:
            cursor.execute(
                "INSERT OR REPLACE INTO released_names (username, owner_fingerprint, released_at, expires_at)"
                " VALUES (?, ?, ?, ?)",
                (row["username"], fingerprint, now_ts, now_ts + NAME_HOLD_DAYS * 86400),
            )
            held_for.add(fingerprint)
    for fingerprint in held_for:
        cursor.execute(
            "DELETE FROM released_names WHERE owner_fingerprint = ? AND username NOT IN ("
            " SELECT username FROM released_names WHERE owner_fingerprint = ?"
            " ORDER BY released_at DESC, rowid DESC LIMIT ?)",
            (fingerprint, fingerprint, max(NAME_HOLDS_PER_KEY, 0)),
        )
    return [row["username"] for row in rows]


def get_name_hold(username: str) -> Optional[str]:
    """The key a released name is still kept for, or None."""
    with _lock:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT owner_fingerprint FROM released_names WHERE username = ? AND expires_at > ?",
                (username.strip().lower(), int(time.time())),
            ).fetchone()
            return row[0] if row else None
        finally:
            conn.close()


def has_similar_name(username: str, chat_id: str, account_id: int, owner_fingerprint: str) -> bool:
    """Whether another owner holds (or has on hold) a different name that reads like this one.
    The claimant's own names don't count: the ones of their key, and this chat's claims without one."""
    name = username.strip().lower()
    canonical = canonical_name(name)
    fingerprint = (owner_fingerprint or "").upper()
    scope_sql, scope_args = _owner_scope_sql(account_id)
    with _lock:
        conn = get_connection()
        try:
            conn.create_function("canonical_name", 1, canonical_name, deterministic=True)
            row = conn.execute(
                "SELECT 1 FROM usernames WHERE username != ? AND canonical_name(username) = ?"
                " AND IFNULL(owner_fingerprint, '') != ?"
                " AND NOT (owner_fingerprint IS NULL AND claimed_by_chat_id = ?" + scope_sql + ")"
                " UNION ALL "
                "SELECT 1 FROM released_names WHERE username != ? AND canonical_name(username) = ?"
                " AND owner_fingerprint != ? AND expires_at > ? LIMIT 1",
                (name, canonical, fingerprint, str(chat_id), *scope_args, name, canonical, fingerprint, int(time.time())),
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def move_to_admin_names(usernames: List[str]) -> None:
    """Store claims as the admin's extra names (admin_<name>), apart from the admin chat's own claim,
    so that a later claim in that chat does not replace them. Nothing else about them changes."""
    if not usernames:
        return
    with _lock:
        conn = get_connection()
        try:
            conn.executemany(
                "UPDATE usernames SET claimed_by_chat_id = 'admin_' || username, owner_kind = 'admin' WHERE username = ?",
                [(name,) for name in usernames],
            )
            conn.commit()
        finally:
            conn.close()


def _invite_group(invite_link: str) -> Optional[tuple]:
    """(key, group id) of a group or channel invite link, whatever its domain; None for other links."""
    head, *query = re.split(r"[&?]", invite_link.partition("/#")[2], maxsplit=1)
    for part in (query[0] if query else "").split("&"):
        name, _, value = part.partition("=")
        if name == "x" and value:
            return re.sub(r"[^0-9A-Fa-f]", "", head).upper(), value
    return None


def is_group_shared(username: str, invite_link: str) -> bool:
    """Whether another name leads to the same group or channel. The core puts a new token in every
    link it makes, so links to one group differ: the key and the group id say which group it is."""
    group = _invite_group(invite_link)
    if not group:
        return False
    with _lock:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT invite_link FROM usernames WHERE username != ? AND instr(invite_link, ?) > 0",
                (username.strip().lower(), "x=" + group[1]),
            ).fetchall()
            return any(_invite_group(row[0]) == group for row in rows)
        finally:
            conn.close()


def list_usernames(limit: int, offset: int = 0) -> List[Dict[str, Any]]:
    """One page of claims, newest first."""
    with _lock:
        conn = get_connection()
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT username, owner_kind, verified, linked_at, owner_fingerprint FROM usernames"
                " ORDER BY linked_at DESC, username LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def claim_username(
    username: str,
    invite_link: str,
    chat_id: str,
    *,
    verified: bool = False,
    owner_kind: Optional[str] = None,
    owner_fingerprint: Optional[str] = None,
    owner_account_id: Optional[int] = None,
    owner_contact_id: Optional[int] = None,
    actor_fingerprint: Optional[str] = None,
    by_admin: bool = False,
) -> Dict[str, Any]:
    """Store a claim. Other claims of the same chat are replaced; their names are in "removed" of the
    result and are kept on hold as _hold_fingerprint() says."""
    clean_username = username.strip().lower()
    str_chat_id = str(chat_id)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    scope_sql, scope_args = _owner_scope_sql(owner_account_id)
    # A claim of a 1:1 chat replaces only that chat's claims of the same key (or without a key): a
    # stranger who ends up with a recycled chat id must not delete the previous owner's claim
    key_sql, key_args = _key_scope_sql(owner_fingerprint if owner_kind == "contact" else None)

    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            # Re-linking the same name from the same chat only replaces the invite link,
            # so the original claim date is kept; any other claim starts a new one
            cursor.execute(
                "SELECT linked_at FROM usernames WHERE username = ? AND claimed_by_chat_id = ?" + scope_sql,
                (clean_username, str_chat_id, *scope_args),
            )
            row = cursor.fetchone()
            linked_at = (row[0] if row else None) or now_iso
            removed = _release_rows(
                cursor,
                "claimed_by_chat_id = ? AND username != ?" + scope_sql + key_sql,
                (str_chat_id, clean_username, *scope_args, *key_args),
                actor_fingerprint,
                by_admin,
            )
            cursor.execute("DELETE FROM released_names WHERE username = ?", (clean_username,))
            cursor.execute(
                """
                INSERT INTO usernames (username, invite_link, claimed_by_chat_id, updated_at, linked_at,
                                       verified, owner_kind, owner_fingerprint, owner_account_id, owner_contact_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    invite_link = excluded.invite_link,
                    claimed_by_chat_id = excluded.claimed_by_chat_id,
                    updated_at = excluded.updated_at,
                    linked_at = excluded.linked_at,
                    verified = excluded.verified,
                    owner_kind = excluded.owner_kind,
                    owner_fingerprint = excluded.owner_fingerprint,
                    owner_account_id = excluded.owner_account_id,
                    owner_contact_id = excluded.owner_contact_id
                """,
                (
                    clean_username, invite_link, str_chat_id, now_iso, linked_at,
                    1 if verified else 0, owner_kind, owner_fingerprint, owner_account_id, owner_contact_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    return {
        "username": clean_username,
        "invite_link": invite_link,
        "claimed_by_chat_id": str_chat_id,
        "updated_at": now_iso,
        "linked_at": linked_at,
        "verified": 1 if verified else 0,
        "owner_kind": owner_kind,
        "owner_fingerprint": owner_fingerprint,
        "owner_account_id": owner_account_id,
        "owner_contact_id": owner_contact_id,
        "removed": removed,
    }


def update_username_invite_metadata(username: str, new_invite_link: str) -> bool:
    """Update invite link for an existing claimed username and refresh updated_at (linked_at stays)."""
    clean_username = username.strip().lower()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE usernames SET invite_link = ?, updated_at = ? WHERE username = ?",
                (new_invite_link, now_iso, clean_username),
            )
            changed = cursor.rowcount > 0
            conn.commit()
            return changed
        finally:
            conn.close()


def get_sync_rows() -> List[Dict[str, Any]]:
    """Every claim that belongs to a chat with a numeric id (not admin_<name>), in one query."""
    with _lock:
        conn = get_connection()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM usernames WHERE owner_kind IS NULL OR owner_kind != 'admin'"
            )
            return [dict(r) for r in cursor.fetchall() if str(r["claimed_by_chat_id"]).isdigit()]
        finally:
            conn.close()


def apply_sync_updates(updates: List[Dict[str, Any]]) -> int:
    """Write the results of one contact sync pass in a single connection and transaction.

    Each update has `username` and any of: invite_link (also moves updated_at), verified,
    owner_kind, owner_contact_id, owner_fingerprint, owner_account_id. An update that carries
    `expect_chat` and `expect_link` (what the pass read) only applies if the row still has them:
    a pass takes seconds, and a claim changed meanwhile must not be overwritten with stale data.
    Returns how many rows changed."""
    if not updates:
        return 0
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    changed = 0
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            for u in updates:
                sets, args = [], []
                if "invite_link" in u:
                    sets += ["invite_link = ?", "updated_at = ?"]
                    args += [u["invite_link"], now_iso]
                for column in ("verified", "owner_kind", "owner_contact_id", "owner_fingerprint", "owner_account_id"):
                    if column in u:
                        sets.append(f"{column} = ?")
                        args.append(int(u[column]) if column == "verified" else u[column])
                if not sets:
                    continue
                where, where_args = "username = ?", [u["username"].strip().lower()]
                if "expect_chat" in u:
                    where += " AND claimed_by_chat_id = ? AND invite_link = ?"
                    where_args += [str(u["expect_chat"]), u["expect_link"]]
                cursor.execute(f"UPDATE usernames SET {', '.join(sets)} WHERE {where}", (*args, *where_args))
                changed += max(cursor.rowcount, 0)
            conn.commit()
        finally:
            conn.close()
    return changed


def unlink_username(username: str, actor_fingerprint: Optional[str] = None, by_admin: bool = False) -> bool:
    clean_username = username.strip().lower()
    with _lock:
        conn = get_connection()
        try:
            released = _release_rows(conn.cursor(), "username = ?", (clean_username,), actor_fingerprint, by_admin)
            conn.commit()
            return bool(released)
        finally:
            conn.close()


def admin_unlink_usernames(usernames: List[str], actor_fingerprint: Optional[str] = None) -> tuple:
    """The admin's removal of names, in one transaction: claims are deleted, and a name that is only on
    hold is freed. Returns (unlinked names, names whose hold was removed)."""
    names = list(dict.fromkeys(n.strip().lower() for n in usernames))
    if not names:
        return [], []
    marks = ", ".join("?" * len(names))
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(f"SELECT username FROM released_names WHERE username IN ({marks})", names)
            held = [r[0] for r in cursor.fetchall()]
            cursor.execute(f"DELETE FROM released_names WHERE username IN ({marks})", names)
            released = _release_rows(cursor, f"username IN ({marks})", tuple(names), actor_fingerprint, True)
            conn.commit()
            return released, [n for n in held if n not in released]
        finally:
            conn.close()


def unlink_chat_username(
    chat_id: str,
    account_id: Optional[int] = None,
    sender_fingerprint: Optional[str] = None,
    require_key: bool = False,
) -> Optional[str]:
    """Remove the claim of a chat. It is only removed for the account it belongs to and, with
    require_key (1:1 chats), only when the stored owner key is the sender's key; a claim without a
    stored key (old rows) is removed on the chat id alone, unless it is a group claim. Who may remove
    a group's claim is decided by the caller."""
    str_chat_id = str(chat_id)
    scope_sql, scope_args = _owner_scope_sql(account_id)
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            key_sql, key_args = _key_scope_sql(sender_fingerprint) if require_key else ("", ())
            if require_key and not sender_fingerprint:
                key_sql, key_args = " AND owner_fingerprint IS NULL AND owner_kind IS NOT 'group'", ()
            cursor.execute(
                "SELECT username FROM usernames WHERE claimed_by_chat_id = ?" + scope_sql + key_sql,
                (str_chat_id, *scope_args, *key_args),
            )
            row = cursor.fetchone()
            if not row:
                return None
            _release_rows(cursor, "username = ?", (row[0],), sender_fingerprint, False)
            conn.commit()
            return row[0]
        finally:
            conn.close()


def set_pending_username(chat_id: str, username: str):
    str_chat_id = str(chat_id)
    clean_username = username.strip().lower()
    now_ts = int(time.time())

    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO pending_usernames (chat_id, username, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    username = excluded.username,
                    created_at = excluded.created_at
                """,
                (str_chat_id, clean_username, now_ts),
            )
            conn.commit()
        finally:
            conn.close()


def get_pending_username(chat_id: str, ttl_seconds: int = 600) -> Optional[str]:
    str_chat_id = str(chat_id)
    now_ts = int(time.time())

    with _lock:
        conn = get_connection()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT username, created_at FROM pending_usernames WHERE chat_id = ?", (str_chat_id,))
            row = cursor.fetchone()

            if not row:
                return None

            created_at = row["created_at"]
            username = row["username"]

            if now_ts - created_at > ttl_seconds:
                cursor.execute("DELETE FROM pending_usernames WHERE chat_id = ?", (str_chat_id,))
                conn.commit()
                return None

            return username
        finally:
            conn.close()


def clear_pending_username(chat_id: str):
    str_chat_id = str(chat_id)
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM pending_usernames WHERE chat_id = ?", (str_chat_id,))
            conn.commit()
        finally:
            conn.close()


def cleanup_expired_pending(ttl_seconds: int = 600):
    cutoff = int(time.time()) - ttl_seconds
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM pending_usernames WHERE created_at < ?", (cutoff,))
            conn.commit()
        finally:
            conn.close()


def cleanup_expired_holds():
    with _lock:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM released_names WHERE expires_at <= ?", (int(time.time()),))
            conn.commit()
        finally:
            conn.close()


def get_all_usernames() -> Dict[str, Dict[str, Any]]:
    with _lock:
        conn = get_connection()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM usernames")
            rows = cursor.fetchall()
            result = {}
            for r in rows:
                result[r["username"]] = {
                    "invite_link": r["invite_link"],
                    "claimed_by_chat_id": r["claimed_by_chat_id"],
                    "updated_at": r["updated_at"],
                    "linked_at": r["linked_at"],
                    "verified": r["verified"],
                    "owner_kind": r["owner_kind"],
                    "owner_fingerprint": r["owner_fingerprint"],
                    "owner_account_id": r["owner_account_id"],
                    "owner_contact_id": r["owner_contact_id"],
                }
            return result
        finally:
            conn.close()


def get_username_count() -> int:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM usernames")
            count = cursor.fetchone()[0]
            return count
        finally:
            conn.close()


# Transport statistics tracking (buffered in memory)
_transport_stats_buffer: dict[str, dict[str, int]] = {}
_transport_stats_lock = threading.Lock()
_last_transport_flush = time.time()
TRANSPORT_FLUSH_INTERVAL = 30.0  # seconds


def increment_transport_sent(addr: str):
    """Increment the sent counter for a transport address (buffered in memory)."""
    if not addr or not isinstance(addr, str) or "@" not in addr:
        return
    now = int(time.time())
    should_flush = False
    with _transport_stats_lock:
        if addr not in _transport_stats_buffer:
            _transport_stats_buffer[addr] = {"sent": 0, "recv": 0, "last_sent": 0, "last_recv": 0}
        _transport_stats_buffer[addr]["sent"] += 1
        _transport_stats_buffer[addr]["last_sent"] = now
        global _last_transport_flush
        if now - _last_transport_flush >= TRANSPORT_FLUSH_INTERVAL:
            should_flush = True
    if should_flush:
        flush_transport_stats()


def increment_transport_received(addr: str):
    """Increment the received counter for a transport address (buffered in memory)."""
    if not addr or not isinstance(addr, str) or "@" not in addr:
        return
    now = int(time.time())
    should_flush = False
    with _transport_stats_lock:
        if addr not in _transport_stats_buffer:
            _transport_stats_buffer[addr] = {"sent": 0, "recv": 0, "last_sent": 0, "last_recv": 0}
        _transport_stats_buffer[addr]["recv"] += 1
        _transport_stats_buffer[addr]["last_recv"] = now
        global _last_transport_flush
        if now - _last_transport_flush >= TRANSPORT_FLUSH_INTERVAL:
            should_flush = True
    if should_flush:
        flush_transport_stats()


def flush_transport_stats():
    """Flush buffered transport stats to the database in a single transaction."""
    global _last_transport_flush
    with _transport_stats_lock:
        if not _transport_stats_buffer:
            _last_transport_flush = time.time()
            return
        pending = dict(_transport_stats_buffer)
        _transport_stats_buffer.clear()
        _last_transport_flush = time.time()

    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            for addr, counts in pending.items():
                if not isinstance(addr, str) or "@" not in addr:
                    continue
                sent = int(counts.get("sent", 0))
                recv = int(counts.get("recv", 0))
                last_s = counts.get("last_sent") or None
                last_r = counts.get("last_recv") or None
                cursor.execute(
                    """
                    INSERT INTO transport_stats (addr, msgs_sent, msgs_received, last_sent_at, last_received_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(addr) DO UPDATE SET
                        msgs_sent = msgs_sent + excluded.msgs_sent,
                        msgs_received = msgs_received + excluded.msgs_received,
                        last_sent_at = COALESCE(excluded.last_sent_at, transport_stats.last_sent_at),
                        last_received_at = COALESCE(excluded.last_received_at, transport_stats.last_received_at)
                    """,
                    (addr, sent, recv, last_s, last_r),
                )
            conn.commit()
        finally:
            conn.close()


def get_all_transport_stats() -> List[Dict[str, Any]]:
    """Get statistics for all tracked transports."""
    flush_transport_stats()
    with _lock:
        conn = get_connection()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM transport_stats ORDER BY msgs_sent + msgs_received DESC")
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def cleanup_old_records(retention_days: int = 1) -> dict[str, int]:
    """Clean up expired pending usernames and flush transport stats."""
    flush_transport_stats()
    cleanup_expired_pending(ttl_seconds=retention_days * 86400)
    cleanup_expired_holds()
    return {"status": "ok"}


init_db()
