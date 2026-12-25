"""
Identicon, Visual Key Hash, and Metadata Parsing Module for Delta Chat Username Bot.
Provides:
- 5x5 symmetric Unicode block identicon
- 256-emoji deterministic visual hash
- Formatted PGP fingerprint groups (10 groups of 4 hex chars)
- Invite link metadata parser with relative registration age
- Dynamic PNG and SVG OpenGraph card generators with caching
"""

import hashlib
import io
import os
import re
import tempfile
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Dict, Any, List, Tuple, Optional
from urllib.parse import parse_qs, unquote, quote_plus
from xml.sax.saxutils import escape as xml_escape

try:
    import resvg_py
    HAS_RESVG = True
except ImportError:
    HAS_RESVG = False

try:
    from PIL import Image, ImageDraw, ImageFont
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# Curated list of 256 visually distinct, universally supported Unicode emojis
EMOJI_PALETTE = [
    # Animals & Nature (0-63)
    "🐶", "🐱", "🐭", "🐹", "🐰", "🦊", "🐻", "🐼", "🐨", "🐯", "🦁", "🐮", "🐷", "🐸", "🐵", "🐔",
    "🐧", "🐦", "🐤", "🦆", "🦅", "🦉", "🦇", "🐺", "🐗", "🐴", "🦄", "🐝", "🐛", "🦋", "🐌", "🐞",
    "🐜", "🐢", "🐍", "🦎", "🐙", "🦑", "🦐", "🦞", "🦀", "🐡", "🐠", "🐟", "🐬", "🐳", "🦈", "🐊",
    "🐅", "🐆", "🦓", "🦍", "🦧", "🐘", "🦛", "🦏", "🐪", "🐫", "🦒", "🦘", "🦥", "🦦", "🦨", "🦔",
    # Plants & Celestial (64-103)
    "🌸", "🌹", "🌺", "🌻", "🌼", "🌷", "🌱", "🌲", "🌳", "🌴", "🌵", "🌾", "🌿", "🍀", "🍁", "🍂",
    "🍃", "🍄", "🌰", "🌍", "🌕", "🌙", "⭐", "🌟", "⚡", "☄️", "💥", "🔥", "🌈", "☀️", "☁️", "❄️",
    "🌊", "💧", "🪐", "✨", "💫", "🌋", "🏔️", "🏕️",
    # Food & Drink (104-143)
    "🍏", "🍎", "🍐", "🍊", "🍋", "🍌", "🍉", "🍇", "🍓", "🫐", "🍈", "🍒", "🍑", "🥭", "🍍", "🥥",
    "🥝", "🍅", "🥑", "🍆", "🥦", "🌽", "🥕", "🍞", "🧀", "🍖", "🍗", "🍔", "🍟", "🍕", "🌭", "🥪",
    "🌮", "🌯", "🥚", "🍿", "🍩", "🍪", "🎂", "🧁",
    # Activities, Objects & Tech (144-207)
    "⚽", "🏀", "🏈", "⚾", "🎾", "🏐", "🏉", "🎱", "🏓", "🏸", "🥊", "🏹", "🎣", "🛹", "🎯", "🎮",
    "🎲", "🧩", "🎨", "🎭", "🎪", "🎤", "🎧", "🎷", "🎸", "🎹", "🎺", "🎻", "🥁", "🎬", "📡", "🔋",
    "🔌", "💻", "🖥️", "📷", "📹", "🔍", "💡", "🔦", "🏮", "📖", "📚", "🏷️", "🔑", "🗝️", "🔨", "🪓",
    "🔧", "⚙️", "🧲", "🧪", "🧬", "🔬", "🔭", "💎", "👑", "🏆", "🥇", "🥈", "🥉", "🎖️", "🏅", "🎟️",
    # Travel & Transport (208-231)
    "🚗", "🚕", "🚙", "🚌", "🏎️", "🚓", "🚑", "🚒", "🚐", "🚚", "🚜", "🛵", "🏍️", "🚲", "🛴", "🚀",
    "🛸", "🚁", "🛶", "⛵", "🚤", "🚢", "⚓", "🪂",
    # Badges, Shields & Symbols (232-255)
    "🔮", "🧿", "🪄", "🛡️", "⚔️", "🗡️", "🔔", "📣", "📢", "🧭", "⏱️", "⏳", "⌛", "🔒", "🔓", "🔏",
    "✉️", "📦", "💌", "📮", "📌", "📍", "🚩", "🏁"
]

# Ensure exact length of 256 for 1-byte indexing
assert len(EMOJI_PALETTE) == 256, f"EMOJI_PALETTE must contain exactly 256 items, got {len(EMOJI_PALETTE)}"

class _CardCache:
    """Thread-safe LRU of rendered cards, with an index by username so that one name's entries
    can be dropped without throwing away everyone else's."""

    def __init__(self, max_items: int):
        self.max_items = max_items
        self._items: "OrderedDict[str, Any]" = OrderedDict()
        self._by_name: Dict[str, set] = {}
        self._name_of: Dict[str, str] = {}
        self._lock = threading.Lock()

    def get(self, key: str):
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: str, username: str, value) -> None:
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            self._by_name.setdefault(username, set()).add(key)
            self._name_of[key] = username
            while len(self._items) > self.max_items:
                old_key, _ = self._items.popitem(last=False)
                owner = self._name_of.pop(old_key, None)
                keys = self._by_name.get(owner)
                if keys is not None:
                    keys.discard(old_key)
                    if not keys:
                        del self._by_name[owner]

    def drop(self, username: Optional[str] = None) -> None:
        with self._lock:
            if username is None:
                self._items.clear()
                self._by_name.clear()
                self._name_of.clear()
                return
            for key in self._by_name.pop(username.strip().lower(), ()):
                self._items.pop(key, None)
                self._name_of.pop(key, None)

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, key) -> bool:
        return key in self._items


# Rendered PNG cards and WebP cards (for chat replies), key -> bytes / file path
_PNG_CACHE_MAX_ITEMS = 500
_PNG_CACHE = _CardCache(_PNG_CACHE_MAX_ITEMS)
_WEBP_CACHE = _CardCache(_PNG_CACHE_MAX_ITEMS)
_WEBP_PATHS = _CardCache(_PNG_CACHE_MAX_ITEMS)

# A cache miss costs a render (resvg: tens of ms of CPU, font files read on each call). At most this
# many run at once, so a burst of different names queues instead of taking every CPU of the container
_RENDER_SLOTS = threading.BoundedSemaphore(max(1, int(os.getenv("RENDER_CONCURRENCY", "2"))))

# Common Linux and macOS font directories, looked up once
_FONT_DIRS = [
    d
    for d in (
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        "/usr/share/fonts/truetype",
        "/System/Library/Fonts",
        "/Library/Fonts",
    )
    if os.path.exists(d)
]


def card_cache_key(username: str, metadata: Dict[str, Any], base_url: str) -> str:
    """Everything the card shows is in the key: name, base URL, key, address, display name, type,
    claim age and whether it is verified. A changed link gives a new key by itself; clear_png_cache(name)
    only frees the memory of the old ones."""
    parts = (
        username, base_url, metadata.get("fingerprint", ""), metadata.get("email", ""),
        metadata.get("display_name", ""), metadata.get("target_type", ""),
        "1" if metadata.get("arcanechat_only") else "0", metadata.get("relative_time", ""),
        "1" if metadata.get("verified") else "0",
    )
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def format_fingerprint_groups(raw_hex: str) -> Tuple[str, str]:
    """
    Format a 32/40/64-character hexadecimal fingerprint into standard Delta Chat / PGP groups:
    10 groups of 4 hex digits split across 2 lines (5 groups per line).
    """
    clean_hex = re.sub(r"[^0-9A-Fa-f]", "", raw_hex).upper()
    if not clean_hex:
        return ("", "")

    # Group into 4-character chunks
    chunks = [clean_hex[i:i + 4] for i in range(0, len(clean_hex), 4)]

    # Split into 2 lines
    mid = (len(chunks) + 1) // 2
    line1 = " ".join(chunks[:mid])
    line2 = " ".join(chunks[mid:])
    return (line1, line2)


def generate_symmetric_identicon(hex_fingerprint: str) -> str:
    """
    Generate a 5x5 horizontally symmetric Unicode identicon from fingerprint bytes.
    Symmetry: columns 0, 1, 2 determine columns 4, 3, 2 ([c0, c1, c2, c1, c0]).
    Uses full block characters ('██') for foreground and spaces ('  ') for background.
    """
    clean_hex = re.sub(r"[^0-9A-Fa-f]", "", hex_fingerprint)
    if not clean_hex:
        clean_hex = hashlib.sha256(b"default").hexdigest()

    # Convert hex to bytes (pad with sha256 if needed)
    try:
        raw_bytes = bytes.fromhex(clean_hex)
    except ValueError:
        raw_bytes = hashlib.sha256(clean_hex.encode("utf-8")).digest()

    if len(raw_bytes) < 4:
        raw_bytes = hashlib.sha256(raw_bytes).digest()

    # We need 15 bits for a 5x3 half-matrix (5 rows * 3 cells)
    # Extract bits from first 2-3 bytes
    bit_stream = 0
    for b in raw_bytes[:3]:
        bit_stream = (bit_stream << 8) | b

    lines = []
    lines.append("+---[ IDENTICON ]---+")
    for row in range(5):
        c0 = (bit_stream >> (row * 3 + 0)) & 1
        c1 = (bit_stream >> (row * 3 + 1)) & 1
        c2 = (bit_stream >> (row * 3 + 2)) & 1

        # 5 cells: c0, c1, c2, c1, c0
        cells = [c0, c1, c2, c1, c0]
        row_str = "".join("██" if c else "  " for c in cells)
        lines.append(f"|   {row_str}    |")
    lines.append("+-------------------+")

    return "\n".join(lines)


def generate_emoji_hash(hex_fingerprint: str, count: int = 5) -> str:
    """
    Deterministically map fingerprint bytes to a sequence of `count` distinct emojis (default: 5).
    Provides ~40 bits of visual entropy.
    """
    clean_hex = re.sub(r"[^0-9A-Fa-f]", "", hex_fingerprint)
    if not clean_hex:
        clean_hex = hashlib.sha256(b"default").hexdigest()

    try:
        raw_bytes = bytes.fromhex(clean_hex)
    except ValueError:
        raw_bytes = hashlib.sha256(clean_hex.encode("utf-8")).digest()

    # If raw_bytes is shorter than needed, expand with SHA-256
    if len(raw_bytes) < count:
        raw_bytes = hashlib.sha256(raw_bytes).digest()

    # Select `count` bytes spread across the fingerprint
    selected_emojis = []
    step = max(1, len(raw_bytes) // count)
    for i in range(count):
        idx = (i * step) % len(raw_bytes)
        byte_val = raw_bytes[idx]
        selected_emojis.append(EMOJI_PALETTE[byte_val % len(EMOJI_PALETTE)])

    return " ".join(selected_emojis)


def format_relative_time(iso_timestamp: str, now_dt: Optional[datetime] = None) -> str:
    """
    Format an ISO timestamp (e.g. '2026-08-19T14:30:00Z') into a human-readable relative time string.
    Example: '19 Aug 2026 (2 days ago)', 'Today (3 hours ago)', 'Just now'.
    """
    if not iso_timestamp:
        return "Unknown date"

    try:
        clean_ts = iso_timestamp.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        current_now = now_dt or datetime.now(timezone.utc)
        diff = current_now - dt

        total_seconds = int(diff.total_seconds())
        formatted_date = dt.strftime("%d %b %Y")

        if total_seconds < 60:
            return f"{formatted_date} (just now)"
        elif total_seconds < 3600:
            mins = total_seconds // 60
            return f"{formatted_date} ({mins} min{'s' if mins != 1 else ''} ago)"
        elif total_seconds < 86400:
            hours = total_seconds // 3600
            return f"{formatted_date} ({hours} hour{'s' if hours != 1 else ''} ago)"
        elif total_seconds < 86400 * 30:
            days = total_seconds // 86400
            return f"{formatted_date} ({days} day{'s' if days != 1 else ''} ago)"
        elif total_seconds < 86400 * 365:
            months = total_seconds // (86400 * 30)
            return f"{formatted_date} ({months} month{'s' if months != 1 else ''} ago)"
        else:
            years = total_seconds // (86400 * 365)
            return f"{formatted_date} ({years} year{'s' if years != 1 else ''} ago)"
    except Exception:
        return iso_timestamp


def _parse_iso(iso_timestamp: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def format_updated_time(linked_at_iso: str, updated_at_iso: str) -> str:
    """Relative update time, or "" when the claim was not changed after it was linked."""
    linked_dt, updated_dt = _parse_iso(linked_at_iso), _parse_iso(updated_at_iso)
    if not linked_dt or not updated_dt or (updated_dt - linked_dt).total_seconds() < 60:
        return ""
    return format_relative_time(updated_at_iso)


def parse_invite_metadata(
    invite_link: str, linked_at_iso: str = "", updated_at_iso: str = "", verified: bool = False, light: bool = False
) -> Dict[str, Any]:
    """
    Parse Delta Chat invite link and return structured metadata:
    - fingerprint (40 hex string)
    - formatted_fp (tuple of 2 lines)
    - email (address from `a` param)
    - display_name (name from `n` param)
    - target_type ('contact', 'group', 'channel', or 'broadcast')
    - arcanechat_only (True for ArcaneChat admin-group links with a `z` param: upstream
      Delta Chat does not know `z` and would open a 1:1 chat with the inviter instead)
    - identicon (5x5 text identicon)
    - emoji_hash (5-emoji string)
    - relative_time (formatted claim date)
    - updated_time (formatted date of the last link change, "" if unchanged since the claim)
    - canonical_link (clean invite URL)
    - verified (the `verified` argument: the claim is proven to belong to this key, see database.py)

    `light` skips the identicon, emoji hash and fingerprint formatting, for callers that only need
    fingerprint, type and address (the contact sync parses every claim).
    """
    result: Dict[str, Any] = {
        "fingerprint": "",
        "formatted_fp": ("", ""),
        "email": "",
        "display_name": "",
        "target_type": "contact",
        "arcanechat_only": False,
        "identicon": "",
        "emoji_hash": "",
        "relative_time": "" if light else format_relative_time(linked_at_iso),
        "updated_time": "" if light else format_updated_time(linked_at_iso, updated_at_iso),
        "canonical_link": invite_link,
        "verified": bool(verified),
    }

    if not invite_link or "/#" not in invite_link:
        return result

    hash_idx = invite_link.find("/#")
    fragment_part = invite_link[hash_idx + 2:]

    # The fragment starts with the hex fingerprint or parameters
    query_str = ""
    fp_part = ""

    if "&" in fragment_part:
        fp_part, query_str = fragment_part.split("&", 1)
    elif "?" in fragment_part:
        fp_part, query_str = fragment_part.split("?", 1)
    else:
        fp_part = fragment_part

    # Clean fingerprint
    clean_fp = re.sub(r"[^0-9A-Fa-f]", "", fp_part).upper()
    result["fingerprint"] = clean_fp
    if not light:
        result["formatted_fp"] = format_fingerprint_groups(clean_fp)
        result["identicon"] = generate_symmetric_identicon(clean_fp)
        result["emoji_hash"] = generate_emoji_hash(clean_fp, count=5)

    # Parse query parameters
    if query_str:
        params = parse_qs(query_str)
        if "a" in params and params["a"][0]:
            result["email"] = unquote(params["a"][0].strip())

        # Determine target type & primary display name
        if "z" in params and params["z"][0].strip():
            # ArcaneChat admin group: `z` holds the group name
            result["target_type"] = "group"
            result["arcanechat_only"] = True
            result["group_name"] = unquote(params["z"][0].strip())
            result["display_name"] = result["group_name"]
            if "n" in params and params["n"][0]:
                result["inviter_name"] = unquote(params["n"][0].strip())
        elif "g" in params and params["g"][0]:
            result["target_type"] = "group"
            result["group_name"] = unquote(params["g"][0].strip())
            result["display_name"] = result["group_name"]
            if "n" in params and params["n"][0]:
                result["inviter_name"] = unquote(params["n"][0].strip())
        elif "b" in params and params["b"][0]:
            result["target_type"] = "channel"
            result["channel_name"] = unquote(params["b"][0].strip())
            result["display_name"] = result["channel_name"]
            if "n" in params and params["n"][0]:
                result["inviter_name"] = unquote(params["n"][0].strip())
        elif "x" in params and "j" in params:
            result["target_type"] = "channel"
            if "n" in params and params["n"][0]:
                result["display_name"] = unquote(params["n"][0].strip())
        else:
            result["target_type"] = "contact"
            if "n" in params and params["n"][0]:
                result["display_name"] = unquote(params["n"][0].strip())

    return result


# Delta Chat core reads at most this many addresses from `a` + `r` (MAX_RELAYS in core)
MAX_LINK_RELAYS = 5


def update_invite_link_contact_info(
    invite_link: str,
    new_email: Optional[str] = None,
    new_display_name: Optional[str] = None,
    new_relays: Optional[List[str]] = None,
    allow_chat_links: bool = False,
) -> Tuple[str, bool]:
    """
    Updates email, relay and display_name parameters in a personal Delta Chat invite link if changed.
    Preserves cryptographic tokens, keys, and formatting.

    `new_relays` is the contact's relay list from their key (newest core publishes it there).
    When given, `a` becomes one of those relays (`new_email` if listed, else the current `a`
    if still listed, else the first relay) and `r` lists the others, as the core's own links do.
    `allow_chat_links` also rewrites group, channel and ArcaneChat links (`g`, `b`, `z`): used when a
    user links their own key, so the address and inviter name in it are the owner's, not typed text.
    Returns (updated_link, is_changed).
    """
    if not invite_link or "/#" not in invite_link:
        return invite_link, False

    prefix, frag = invite_link.split("/#", 1)
    if "&" not in frag and "?" not in frag:
        return invite_link, False

    sep = "&" if "&" in frag else "?"
    parts = frag.split(sep, 1)
    fp_part = parts[0]
    query_str = parts[1]

    params = parse_qs(query_str, keep_blank_values=True)
    changed = False

    # Do not mutate group, channel or ArcaneChat admin-group (`z`) invite links
    if not allow_chat_links and ("g" in params or "b" in params or "z" in params):
        return invite_link, False

    current_email = params.get("a", [""])[0].strip()
    relays = [r.strip() for r in (new_relays or []) if "@" in r][:MAX_LINK_RELAYS]
    if relays:
        relays_lower = [r.lower() for r in relays]
        if new_email and new_email.strip().lower() in relays_lower:
            primary = relays[relays_lower.index(new_email.strip().lower())]
        elif current_email.lower() in relays_lower:
            primary = relays[relays_lower.index(current_email.lower())]
        else:
            primary = relays[0]
        extra = [r for r in relays if r.lower() != primary.lower()]
        current_extra = [r for r in params.get("r", [""])[0].split(",") if r]
        if current_email != primary:
            params["a"] = [primary]
            changed = True
        if [r.lower() for r in current_extra] != [r.lower() for r in extra]:
            if extra:
                params["r"] = [",".join(extra)]
            else:
                params.pop("r", None)
            changed = True
    elif new_email and new_email.strip():
        clean_email = new_email.strip()
        if current_email != clean_email:
            params["a"] = [clean_email]
            changed = True

    if new_display_name and new_display_name.strip():
        clean_name = new_display_name.strip()
        current_name = unquote(params.get("n", [""])[0])
        if current_name != clean_name:
            params["n"] = [clean_name]
            changed = True

    if not changed:
        return invite_link, False

    def _encode(key: str, value: str) -> str:
        # `r` is a comma-separated address list: the core splits it on raw commas,
        # so each address is encoded on its own (a quoted "," would become %2C)
        if key == "r":
            return ",".join(quote_plus(part) for part in value.split(","))
        return quote_plus(value)

    ordered_keys = ["v", "x", "i", "s", "a", "r", "n"]
    query_parts = []
    for k in ordered_keys:
        if k in params:
            for v in params[k]:
                query_parts.append(f"{k}={_encode(k, v)}")
    for k, vals in params.items():
        if k not in ordered_keys:
            for v in vals:
                query_parts.append(f"{k}={_encode(k, v)}")

    new_query = "&".join(query_parts)
    updated_link = f"{prefix}/#{fp_part}&{new_query}"
    return updated_link, True


def get_color_from_fingerprint(hex_fp: str) -> Tuple[int, int, int]:
    """Derive a vibrant RGB color from fingerprint for identicon rendering."""
    clean_hex = re.sub(r"[^0-9A-Fa-f]", "", hex_fp)
    if len(clean_hex) >= 6:
        r = int(clean_hex[0:2], 16)
        g = int(clean_hex[2:4], 16)
        b = int(clean_hex[4:6], 16)
    else:
        r, g, b = 56, 189, 248  # Delta Chat sky blue fallback

    # Ensure good brightness/contrast on dark background
    max_val = max(r, g, b, 1)
    if max_val < 140:
        factor = 180 / max_val
        r = min(255, int(r * factor))
        g = min(255, int(g * factor))
        b = min(255, int(b * factor))

    return (r, g, b)


def generate_svg_card(username: str, metadata: Dict[str, Any], base_url: str = "https://deltachat.id") -> str:
    """Generate a clean, scalable SVG card (1200x630) for web and OpenGraph preview."""
    fp = metadata.get("fingerprint", "")
    line1, line2 = metadata.get("formatted_fp", ("", ""))
    email = metadata.get("email", "")
    name = metadata.get("display_name", username)
    emoji_hash = metadata.get("emoji_hash", "")
    rel_time = metadata.get("relative_time", "")
    target_type_raw = metadata.get("target_type", "contact")
    target_type = target_type_raw.capitalize()
    if metadata.get("arcanechat_only"):
        target_type += " • ArcaneChat only"
    # The SVG is served as image/svg+xml, so user-controlled text must be XML-escaped:
    # a name with "&" would break the image and one with "<script>" would run on our domain
    name = xml_escape(name)
    username = xml_escape(username)
    base_url = xml_escape(base_url)
    rel_time = xml_escape(rel_time)
    if target_type_raw == "group":
        detail_label = "Group"
        detail_val = name
    elif target_type_raw == "channel":
        detail_label = "Channel"
        detail_val = name
    else:
        detail_label = "Email"
        detail_val = xml_escape(email or "Not specified")

    footer_label = "Verified invite short link" if metadata.get("verified") else "Invite short link"

    fg_r, fg_g, fg_b = get_color_from_fingerprint(fp)
    fg_color = f"rgb({fg_r}, {fg_g}, {fg_b})"

    # Calculate 5x5 identicon cell rects
    clean_hex = re.sub(r"[^0-9A-Fa-f]", "", fp)
    try:
        raw_bytes = bytes.fromhex(clean_hex) if clean_hex else b"\x00" * 3
    except ValueError:
        raw_bytes = b"\x00" * 3

    bit_stream = 0
    for b in raw_bytes[:3]:
        bit_stream = (bit_stream << 8) | b

    identicon_rects = []
    cell_size = 36
    start_x = 90
    start_y = 190

    for row in range(5):
        c0 = (bit_stream >> (row * 3 + 0)) & 1
        c1 = (bit_stream >> (row * 3 + 1)) & 1
        c2 = (bit_stream >> (row * 3 + 2)) & 1
        cells = [c0, c1, c2, c1, c0]
        for col, active in enumerate(cells):
            if active:
                x = start_x + col * cell_size
                y = start_y + row * cell_size
                identicon_rects.append(f'<rect x="{x}" y="{y}" width="{cell_size-2}" height="{cell_size-2}" rx="4" fill="{fg_color}" />')

    rects_svg = "\n        ".join(identicon_rects)

    # Font family definitions with broad cross-platform support (Linux DejaVu/Liberation, macOS System, Windows)
    sans_font = "DejaVu Sans, Liberation Sans, -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, Helvetica, Arial, sans-serif"
    mono_font = "DejaVu Sans Mono, Liberation Mono, Menlo, Monaco, Consolas, Courier New, monospace"
    emoji_font = "Apple Color Emoji, Segoe UI Emoji, Noto Color Emoji, Android Emoji, EmojiSymbols, sans-serif"

    emojis = metadata.get("emoji_hash", "").split()
    emoji_tags = []
    for i, em in enumerate(emojis):
        cx = 80 + 20 + i * 40
        emoji_tags.append(
            f'<text x="{cx}" y="440" font-family="{emoji_font}" font-size="32" text-anchor="middle">{em}</text>'
        )
    emojis_svg = "\n    ".join(emoji_tags)

    svg = f"""<svg width="1200" height="630" viewBox="0 0 1200 630" xmlns="http://www.w3.org/2000/svg">
    <defs>
        <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" stop-color="#0f172a" />
            <stop offset="100%" stop-color="#1e1b4b" />
        </linearGradient>
        <linearGradient id="card-bg" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" stop-color="#1e293b" stop-opacity="0.9" />
            <stop offset="100%" stop-color="#0f172a" stop-opacity="0.9" />
        </linearGradient>
    </defs>

    <!-- Background -->
    <rect width="1200" height="630" fill="url(#bg)" />

    <!-- Main Container Card -->
    <rect x="50" y="50" width="1100" height="530" rx="28" fill="url(#card-bg)" stroke="rgba(255,255,255,0.12)" stroke-width="2" />

    <!-- Header Badge -->
    <rect x="90" y="90" width="160" height="40" rx="20" fill="rgba(56,189,248,0.15)" />
    <text x="170" y="116" font-family="{sans_font}" font-size="16" font-weight="bold" fill="#38bdf8" text-anchor="middle">DELTA CHAT</text>

    <text x="270" y="116" font-family="{sans_font}" font-size="16" fill="#94a3b8">{target_type} • Linked: {rel_time}</text>

    <!-- Identicon Frame -->
    <rect x="80" y="180" width="200" height="200" rx="16" fill="rgba(15,23,42,0.6)" stroke="rgba(255,255,255,0.08)" stroke-width="1.5" />
    <g>
        {rects_svg}
    </g>

    <!-- Info Column -->
    <text x="320" y="215" font-family="{sans_font}" font-size="44" font-weight="800" fill="#f8fafc">{name}</text>
    <text x="320" y="260" font-family="{sans_font}" font-size="26" font-weight="600" fill="#38bdf8">@{username}</text>

    <!-- Details -->
    <text x="320" y="315" font-family="{sans_font}" font-size="20" fill="#94a3b8">{detail_label}: <tspan font-family="{mono_font}" fill="#e2e8f0">{detail_val}</tspan></text>

    <!-- Fingerprint Box -->
    <rect x="320" y="340" width="790" height="110" rx="12" fill="rgba(15,23,42,0.7)" stroke="rgba(255,255,255,0.06)" stroke-width="1" />
    <text x="340" y="372" font-family="{sans_font}" font-size="15" font-weight="bold" fill="#94a3b8">🔐 CRYPTOGRAPHIC FINGERPRINT</text>
    <text x="340" y="405" font-family="{mono_font}" font-size="20" font-weight="bold" fill="#38bdf8" letter-spacing="2">{line1}</text>
    <text x="340" y="435" font-family="{mono_font}" font-size="20" font-weight="bold" fill="#38bdf8" letter-spacing="2">{line2}</text>

    <!-- Emojis aligned under Identicon -->
    {emojis_svg}

    <line x1="90" y1="490" x2="1110" y2="490" stroke="rgba(255,255,255,0.08)" stroke-width="1" />
    <text x="90" y="535" font-family="{sans_font}" font-size="18" fill="#64748b">{footer_label}: <tspan fill="#38bdf8">{base_url}/{username}</tspan></text>
</svg>"""
    return svg


def generate_og_png_bytes(username: str, metadata: Dict[str, Any], base_url: str = "https://deltachat.id") -> bytes:
    """
    Generate crisp 1200x630 PNG card using resvg (matching browser SVG exactly),
    with Pillow fallback and fast in-memory caching.
    Guarantees full compatibility across Telegram, WhatsApp, Twitter, Discord, iMessage.
    """
    fp = metadata.get("fingerprint", "")
    cache_key = card_cache_key(username, metadata, base_url)

    cached = _PNG_CACHE.get(cache_key)
    if cached is not None:
        return cached

    with _RENDER_SLOTS:
        # another request may have rendered the same card while this one waited for a slot
        cached = _PNG_CACHE.get(cache_key)
        if cached is not None:
            return cached
        return _render_og_png(username, metadata, base_url, fp, cache_key)


def _render_og_png(username: str, metadata: Dict[str, Any], base_url: str, fp: str, cache_key: str) -> bytes:
    svg_text = generate_svg_card(username, metadata, base_url=base_url)

    if HAS_RESVG:
        try:
            png_bytes = resvg_py.svg_to_bytes(
                svg_text,
                font_dirs=_FONT_DIRS if _FONT_DIRS else None,
            )
            _PNG_CACHE.put(cache_key, username, png_bytes)
            return png_bytes
        except Exception:
            pass

    if not HAS_PIL:
        return b""

    width, height = 1200, 630
    img = Image.new("RGBA", (width, height), (15, 23, 42, 255))
    draw = ImageDraw.Draw(img)

    # Draw rounded background card
    card_rect = [50, 50, 1150, 580]
    draw.rounded_rectangle(card_rect, radius=28, fill=(30, 41, 59, 240), outline=(255, 255, 255, 30), width=2)

    # Load default fonts
    try:
        font_title = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 44)
        font_uname = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 26)
        font_body = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 20)
        font_mono = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", 21)
        font_badge = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 15)
    except Exception:
        font_title = ImageFont.load_default()
        font_uname = ImageFont.load_default()
        font_body = ImageFont.load_default()
        font_mono = ImageFont.load_default()
        font_badge = ImageFont.load_default()

    # Draw Header Badge
    draw.rounded_rectangle([90, 90, 250, 130], radius=20, fill=(56, 189, 248, 40))
    draw.text((170, 100), "DELTA CHAT", font=font_badge, fill=(56, 189, 248), anchor="mt")

    target_type = metadata.get("target_type", "contact").capitalize()
    if metadata.get("arcanechat_only"):
        target_type += " • ArcaneChat only"
    rel_time = metadata.get("relative_time", "")
    draw.text((270, 100), f"{target_type} • Linked: {rel_time}", font=font_body, fill=(148, 163, 184))

    # Identicon Box & Drawing
    draw.rounded_rectangle([80, 180, 280, 380], radius=16, fill=(15, 23, 42, 180), outline=(255, 255, 255, 20), width=1)
    fg_r, fg_g, fg_b = get_color_from_fingerprint(fp)
    fg_color = (fg_r, fg_g, fg_b, 255)

    clean_hex = re.sub(r"[^0-9A-Fa-f]", "", fp)
    try:
        raw_bytes = bytes.fromhex(clean_hex) if clean_hex else b"\x00" * 3
    except ValueError:
        raw_bytes = b"\x00" * 3

    bit_stream = 0
    for b in raw_bytes[:3]:
        bit_stream = (bit_stream << 8) | b

    cell_size = 36
    start_x = 90
    start_y = 190
    for row in range(5):
        c0 = (bit_stream >> (row * 3 + 0)) & 1
        c1 = (bit_stream >> (row * 3 + 1)) & 1
        c2 = (bit_stream >> (row * 3 + 2)) & 1
        cells = [c0, c1, c2, c1, c0]
        for col, active in enumerate(cells):
            if active:
                x0 = start_x + col * cell_size
                y0 = start_y + row * cell_size
                draw.rounded_rectangle([x0, y0, x0 + cell_size - 2, y0 + cell_size - 2], radius=4, fill=fg_color)

    # Info column
    name = metadata.get("display_name", username) or username
    draw.text((320, 175), name, font=font_title, fill=(248, 250, 252))
    draw.text((320, 235), f"@{username}", font=font_uname, fill=(56, 189, 248))

    email = metadata.get("email", "")
    draw.text((320, 285), f"Email: {email or 'Not specified'}", font=font_body, fill=(148, 163, 184))

    # Fingerprint Box
    draw.rounded_rectangle([320, 330, 1110, 450], radius=12, fill=(15, 23, 42, 200), outline=(255, 255, 255, 15), width=1)
    draw.text((340, 345), "🔐 CRYPTOGRAPHIC FINGERPRINT", font=font_badge, fill=(148, 163, 184))

    line1, line2 = metadata.get("formatted_fp", ("", ""))
    draw.text((340, 375), line1, font=font_mono, fill=(56, 189, 248))
    draw.text((340, 408), line2, font=font_mono, fill=(56, 189, 248))

    # Footer
    draw.line([90, 490, 1110, 490], fill=(255, 255, 255, 20), width=1)
    draw.text((90, 520), f"{'Verified invite short link' if metadata.get('verified') else 'Invite short link'}: {base_url}/{username}", font=font_body, fill=(100, 116, 139))

    # Convert to PNG buffer
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    png_bytes = buf.getvalue()

    _PNG_CACHE.put(cache_key, username, png_bytes)
    return png_bytes


def generate_og_webp_bytes(
    username: str, metadata: Dict[str, Any], base_url: str = "https://deltachat.id"
) -> bytes:
    """Generate lightweight (~20KB) WebP card for instant Delta Chat messenger transmission.
    Cached like the PNG: a /username reply used to re-encode the WebP every time."""
    cache_key = card_cache_key(username, metadata, base_url)
    cached = _WEBP_CACHE.get(cache_key)
    if cached is not None:
        return cached
    png_bytes = generate_og_png_bytes(username, metadata, base_url=base_url)
    if not png_bytes:
        return b""
    try:
        from PIL import Image

        with _RENDER_SLOTS:
            img = Image.open(io.BytesIO(png_bytes))
            out = io.BytesIO()
            # method 4 is about 4x faster than 6 for a file a few percent larger
            img.save(out, format="WEBP", quality=85, method=4)
        webp_bytes = out.getvalue()
    except Exception:
        return png_bytes
    _WEBP_CACHE.put(cache_key, username, webp_bytes)
    return webp_bytes


_cards_dir: Optional[str] = None
_cards_dir_lock = threading.Lock()


def _card_directory() -> str:
    """This process's own directory for card files: a new name each start, open to its user only."""
    global _cards_dir
    with _cards_dir_lock:
        if not _cards_dir or not os.path.isdir(_cards_dir):
            _cards_dir = tempfile.mkdtemp(prefix="deltachat_cards_")
        return _cards_dir


def get_or_create_card_webp_path(
    username: str, metadata: Dict[str, Any], base_url: str = "https://deltachat.id"
) -> Optional[str]:
    """Generate and write cached WebP card image file to temp directory for Delta Chat file attachments.

    The file name carries a hash of the card, so a changed card is a new file and a card that is
    still cached is not written again."""
    try:
        clean_username = username.strip().lower()
        cache_key = card_cache_key(clean_username, metadata, base_url)
        known = _WEBP_PATHS.get(cache_key)
        if known and os.path.exists(known):
            return known

        webp_bytes = generate_og_webp_bytes(clean_username, metadata, base_url=base_url)
        if not webp_bytes:
            return None

        cards_dir = _card_directory()
        file_path = os.path.join(cards_dir, f"{clean_username}-{cache_key[:12]}.webp")
        tmp_path = f"{file_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "wb") as f:
            f.write(webp_bytes)
        os.replace(tmp_path, file_path)
        # older versions of this name's card are not needed any more
        own_file = re.compile(rf"{re.escape(clean_username)}-[0-9a-f]{{12}}\.webp")
        for entry in os.listdir(cards_dir):
            if own_file.fullmatch(entry) and entry != os.path.basename(file_path):
                try:
                    os.remove(os.path.join(cards_dir, entry))
                except OSError:
                    pass
        _WEBP_PATHS.put(cache_key, clean_username, file_path)
        return file_path
    except Exception:
        return None


def clear_png_cache(username: Optional[str] = None):
    """Drop cached cards: those of one username, or all of them without an argument."""
    _PNG_CACHE.drop(username)
    _WEBP_CACHE.drop(username)
    _WEBP_PATHS.drop(username)
