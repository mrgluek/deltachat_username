import base64
import functools
import io
import os
import re
from urllib.parse import parse_qs, urlsplit

from fastapi import Request

try:
    import qrcode
except ImportError:
    qrcode = None

import database
import identicon

BASE_URL = os.getenv("BASE_URL", "https://deltachat.id").rstrip("/")


def _allowed_hosts(configured: str) -> set:
    """Hosts the pages may print as their own address: the configured base URL's and ALLOWED_HOSTS."""
    hosts = {h.strip().lower() for h in os.getenv("ALLOWED_HOSTS", "").split(",") if h.strip()}
    for url in (BASE_URL, configured):
        host = urlsplit(url).netloc.lower()
        if host:
            hosts.add(host)
    return hosts


def get_request_base_url(request: Request) -> str:
    """The public base URL printed on pages and cards.

    It is the configured base URL, unless the request came in on another host that is listed in
    ALLOWED_HOSTS (a second domain for the same bot). The Host and X-Forwarded-Host headers are
    chosen by the client, so any other value would let one request decide what every visitor
    sees in the page and in cached cards."""
    configured = (database.get_config("base_url") or BASE_URL).rstrip("/")
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip().lower()
    if not host or host not in _allowed_hosts(configured):
        return configured
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    if scheme not in ("http", "https"):
        scheme = "https"
    return f"{scheme}://{host}".rstrip("/")

ARCANECHAT_ONLY_NOTE = (
    "⚠️ **ArcaneChat only:** this admin group opens only in ArcaneChat (https://arcanechat.me), "
    "not in Delta Chat."
)


def format_username_card_text(
    username: str, invite_link: str, linked_at_iso: str, base_url: str, updated_at_iso: str = "",
    verified: "bool | None" = None,
) -> str:
    """Generate rich verification card text with identicon, emoji badge, and formatted fingerprint."""
    metadata = identicon.parse_invite_metadata(invite_link, linked_at_iso, updated_at_iso)
    raw_link = metadata["canonical_link"]
    if "/#" in raw_link:
        canonical_link = "https://i.delta.chat/#" + raw_link[raw_link.find("/#") + 2 :]
    else:
        canonical_link = raw_link

    lines = [f"🔗 **Username @{username}**"]
    if verified is False:
        lines.append("⚠️ **Not verified:** the name and address in this link were not checked against its key.")

    if metadata.get("relative_time"):
        lines.append(f"📅 **Linked:** {metadata['relative_time']}")
    if metadata.get("updated_time"):
        lines.append(f"🔄 **Updated:** {metadata['updated_time']}")

    target_type = metadata.get("target_type", "contact")
    if target_type == "group":
        if metadata.get("display_name"):
            lines.append(f"👥 **Group:** {metadata['display_name']}")
        if metadata.get("arcanechat_only"):
            lines.append(ARCANECHAT_ONLY_NOTE)
    elif target_type == "channel":
        if metadata.get("display_name"):
            lines.append(f"📢 **Channel:** {metadata['display_name']}")
    else:
        if metadata.get("email"):
            lines.append(f"📧 **Email:** `{metadata['email']}`")
        if metadata.get("display_name"):
            lines.append(f"👤 **Name:** {metadata['display_name']}")

    line1, line2 = metadata.get("formatted_fp", ("", ""))
    if line1 or line2:
        lines.append("\n🔐 **Fingerprint:**")
        if line1:
            lines.append(f"`{line1}`")
        if line2:
            lines.append(f"`{line2}`")

    if metadata.get("identicon"):
        lines.append("\n🛡️ **Visual Key Art:**")
        lines.append("```")
        lines.append(metadata["identicon"])
        lines.append("```")

    if metadata.get("emoji_hash"):
        lines.append(f"✨ **Visual Badge:** {metadata['emoji_hash']}")

    lines.append(f"\n🌐 **Direct Invite Link:**\n{canonical_link}")
    lines.append(f"\n🔗 **Short Link:** {base_url}/{username}")

    return "\n".join(lines)


# --- HELPER FUNCTIONS ---


def get_invite_base_url() -> str:
    """Get configured invite base URL (e.g. https://i.gluek.info/# or https://i.delta.chat/#)."""
    db_val = database.get_config("invite_base_url")
    if db_val:
        url = db_val.strip()
        if not url.endswith("#"):
            url = url.rstrip("/") + "/#"
        return url

    env_val = os.getenv("INVITE_BASE_URL", "https://i.delta.chat/#").strip()
    if not env_val.endswith("#"):
        env_val = env_val.rstrip("/") + "/#"
    return env_val


def rewrite_invite_link(url: str) -> str:
    """Rewrite any standard or existing invite link to use the currently configured invite base URL."""
    if not url:
        return ""
    target_base = get_invite_base_url()
    if "/#" in url:
        hash_idx = url.find("/#")
        return target_base + url[hash_idx + 2 :]
    return url


def to_official_invite_link(link: str) -> str:
    """The invite link on i.delta.chat, which Delta Chat apps open directly
    (a mirror domain like i.deltachat.id would go through the browser)."""
    if "/#" in link:
        return "https://i.delta.chat/#" + link[link.find("/#") + 2 :]
    return link


def to_openpgp4fpr_link(link: str) -> str:
    """The invite as an openpgp4fpr: URI (FINGERPRINT#params), which opens the installed
    chat app directly instead of going through the browser. Used for ArcaneChat-only links,
    since i.delta.chat would offer Delta Chat, which can't join them."""
    if "/#" not in link:
        return link
    fragment = link[link.find("/#") + 2 :]
    fingerprint, _, params = fragment.partition("&")
    return f"openpgp4fpr:{fingerprint}#{params}" if params else f"openpgp4fpr:{fingerprint}"


# Names nobody but the admin may claim: they read like the bot's, the service's or an
# authority's own name, or collide with a route of the web service. Extend with RESERVED_USERNAMES.
RESERVED_USERNAMES = frozenset(
    {
        "admin", "administrator", "root", "support", "help", "official", "deltachat", "delta", "delta-chat",
        "deltachat-id", "deltachatid", "api", "health", "favicon", "static", "www", "bot", "bots", "username",
        "usernamebot", "system", "security", "abuse", "postmaster", "webmaster", "hostmaster", "mod",
        "moderator", "staff", "team", "info", "contact", "about", "status", "donate", "invite", "card",
        "og", "avatar", "bouncer", "bouncerbot", "chatmail", "arcanechat",
    }
)


def is_reserved_username(username: str) -> bool:
    name = username.strip().lower()
    extra = {n.strip().lower() for n in os.getenv("RESERVED_USERNAMES", "").split(",") if n.strip()}
    return name in RESERVED_USERNAMES or name in extra


def is_like_reserved_username(username: str) -> bool:
    """Whether a name reads like a reserved one: separators, trailing digits and the look-alikes 0/o
    and 1/l/i don't make it a different name, nor does joining reserved words (support-team)."""
    name = username.strip().lower()
    extra = {n.strip().lower() for n in os.getenv("RESERVED_USERNAMES", "").split(",") if n.strip()}
    reserved = {database.canonical_name(n) for n in RESERVED_USERNAMES | extra}

    def reads_reserved(word: str) -> bool:
        return any(database.canonical_name(w) in reserved for w in (word, word.rstrip("0123456789").rstrip("-_")))

    parts = [p for p in re.split(r"[-_]+", name) if p]
    if reads_reserved(name):
        return True
    return any(not p.isdigit() for p in parts) and all(p.isdigit() or reads_reserved(p) for p in parts)


def validate_username_format(username: str) -> tuple[bool, str]:
    """Validate username rules: length >= 3, alphanumeric with underscores/hyphens."""
    clean = username.strip()
    if len(clean) < 3:
        return (
            False,
            "Usernames shorter than 3 characters are not available for self-selection yet. Please use a name with 3 or more characters.",
        )
    if not re.match(r"^[a-zA-Z0-9_-]{3,32}$", clean):
        return (
            False,
            "Username can only contain letters, numbers, underscores, and hyphens (3 to 32 characters).",
        )
    return (True, "")


# A longer link is not one an app made; its QR code would be slow to build
MAX_INVITE_LINK_LENGTH = int(os.getenv("MAX_INVITE_LINK_LENGTH", "1500"))

# The parameters of an invite link. Anything else a sender adds is not stored
INVITE_LINK_PARAMS = ("v", "x", "j", "i", "s", "a", "r", "n", "g", "b", "z")


def normalize_invite_link(url: str) -> str:
    """The link with its key as plain hex and each known parameter once (the first non-empty value,
    which is the one the pages show). Values stay as they were encoded."""
    prefix, mark, fragment = url.partition("/#")
    if not mark:
        return url
    head, *rest = re.split(r"[&?]", fragment, maxsplit=1)
    params: dict = {}
    for part in (rest[0] if rest else "").split("&"):
        key, equals, value = part.partition("=")
        if equals and key in INVITE_LINK_PARAMS and not params.get(key):
            params[key] = value
    fingerprint = re.sub(r"[^0-9A-Fa-f]", "", head).upper()
    return prefix + "/#" + "&".join([fingerprint] + [f"{k}={v}" for k, v in params.items()])


def validate_invite_link(url: str) -> bool:
    """
    Validate Delta Chat invite link:
    Supports 1-on-1 contact links (i, s, a, n), channel/broadcast links (x, j, s, a, n, b),
    and group links across official and mirror domains.
    """
    if not url or "/#" not in url:
        return False

    hash_idx = url.find("/#")
    fragment_part = url[hash_idx + 2 :]
    if "?" in fragment_part:
        query_str = fragment_part.split("?", 1)[1]
    else:
        query_str = fragment_part

    params = parse_qs(query_str)

    # Must contain at least one token parameter (i or x or j or g)
    token_present = any(k in params and params[k][0] for k in ["i", "x", "j", "g"])
    # Must contain at least signature, address, or broadcast parameter
    id_present = any(k in params and params[k][0] for k in ["s", "a", "b", "n"])

    if not (token_present and id_present):
        return False

    if "v" in params and params["v"][0] != "3":
        return False

    return True


def extract_invite_link(text: str) -> str:
    """Extract Delta Chat invite link from text if present (supports mirror domains)."""
    if not text:
        return ""
    match = re.search(r"https?://\S+?/#\S+", text)
    return match.group(0) if match else ""


# A QR code is pure Python work of tens of milliseconds; a page asks for the same one again and again
@functools.lru_cache(maxsize=256)
def generate_qr_data_uri(text: str) -> str:
    """Generate a base64 Data URI for a QR code image."""
    if not qrcode or not text:
        return ""
    try:
        qr = qrcode.QRCode(version=1, box_size=6, border=2)
        qr.add_data(text)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{encoded}"
    except Exception:
        return ""
