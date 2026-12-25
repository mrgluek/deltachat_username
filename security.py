import hmac
import ipaddress
import logging
import os

from fastapi import Request

from ratelimit import SlidingWindowLimiter

# --- IN-MEMORY RATE LIMITERS FOR THE WEB ROUTES ---
RATE_LIMIT_REQUESTS = int(os.getenv("RATE_LIMIT_REQUESTS", "10"))
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "60"))  # seconds
# og.png / og.svg / avatar.svg: a client's own budget, higher than the pages' because one page view
# makes crawlers and browsers fetch the card too, but a cache miss costs a real render
IMAGE_RATE_LIMIT_REQUESTS = int(os.getenv("IMAGE_RATE_LIMIT_REQUESTS", "60"))
# Unknown names answered with 404 across all clients per window: a dictionary run over names
# (to find usernames and the addresses in their invite links) gets 429 once this is used up
NOT_FOUND_GLOBAL_LIMIT = int(os.getenv("NOT_FOUND_GLOBAL_LIMIT", "300"))

# Unknown names one network (IPv4 /24, IPv6 /48) may ask for per window. Past that, every name lookup
# from it gets 429 until the window has passed
NOT_FOUND_CLIENT_LIMIT = int(os.getenv("NOT_FOUND_CLIENT_LIMIT", "100"))
NOT_FOUND_CLIENT_WINDOW = int(os.getenv("NOT_FOUND_CLIENT_WINDOW", "600"))  # seconds
# Optional: when set, forwarded headers are only believed on requests carrying it in X-Proxy-Secret
# (the reverse proxy adds it)
PROXY_SECRET = os.getenv("PROXY_SECRET", "").strip()

# Peers whose X-Forwarded-For / X-Real-IP / X-Forwarded-Host we believe. Behind the compose
# setup the reverse proxy reaches the container from the Docker bridge gateway (a private
# address), so private ranges are trusted by default; anything arriving straight from a public
# address is judged by its own address. Narrow it to the gateway with TRUSTED_PROXIES.
DEFAULT_TRUSTED_PROXIES = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"


def parse_networks(spec: str):
    networks = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return networks


_trusted_networks = parse_networks(os.getenv("TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES))

_ip_limiter = SlidingWindowLimiter(RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW)
_image_limiter = SlidingWindowLimiter(IMAGE_RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW)
_not_found_limiter = SlidingWindowLimiter(NOT_FOUND_GLOBAL_LIMIT, RATE_LIMIT_WINDOW, max_keys=4)
# that the global 404 budget is used up is logged once per window, not on every request
_not_found_log = SlidingWindowLimiter(1, RATE_LIMIT_WINDOW, max_keys=4)
_miss_limiter = SlidingWindowLimiter(NOT_FOUND_CLIENT_LIMIT, NOT_FOUND_CLIENT_WINDOW)
# kept for tests and callers that look at the page limiter's table
_ip_request_history = _ip_limiter._hits


def is_trusted_proxy(peer: str) -> bool:
    try:
        addr = ipaddress.ip_address((peer or "").strip())
    except ValueError:
        return False
    return any(addr in net for net in _trusted_networks if net.version == addr.version)


def get_peer_ip(request: Request) -> str:
    return request.client.host if request.client and request.client.host else ""


def get_client_ip(request: Request) -> str:
    """Extract the client IP address, trusting forwarding headers only from our own reverse proxy.

    We deploy behind a single reverse proxy (Caddy). It appends the real peer address as the last
    entry of X-Forwarded-For rather than overwriting it, so the first entry is whatever the client
    itself sent and can be spoofed to defeat the rate limiter below: the last entry is the one hop
    we can trust. The headers are only read when the TCP peer is a trusted proxy (see
    TRUSTED_PROXIES); from any other peer a client could pick its own rate-limit bucket.
    """
    peer = get_peer_ip(request)
    if peer and not is_trusted_proxy(peer):
        return peer
    if PROXY_SECRET and not hmac.compare_digest(
        request.headers.get("X-Proxy-Secret", "").encode("utf-8"), PROXY_SECRET.encode("utf-8")
    ):
        return peer or "127.0.0.1"
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        parts = [p.strip() for p in forwarded_for.split(",") if p.strip()]
        if parts:
            return parts[-1]
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()
    return peer or "127.0.0.1"


def rate_limit_key(client_ip: str) -> str:
    """The bucket of a client: its address, or for IPv6 the /64 it belongs to (a single
    subscriber holds a whole /64, so per-address buckets would give it an unlimited budget)."""
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return client_ip
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def is_rate_limited(client_ip: str) -> bool:
    """Sliding-window limiter checking against RATE_LIMIT_REQUESTS within RATE_LIMIT_WINDOW."""
    return not _ip_limiter.hit(rate_limit_key(client_ip))


def is_image_rate_limited(client_ip: str) -> bool:
    return not _image_limiter.hit(rate_limit_key(client_ip))


def network_key(client_ip: str) -> str:
    """The network a client is in for the unknown-name budget: IPv4 /24, IPv6 /48."""
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return client_ip
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return str(ipaddress.ip_network(f"{addr}/{24 if addr.version == 4 else 48}", strict=False))


def is_lookup_blocked(client_ip: str) -> bool:
    """True once the client's network has used up its unknown-name budget."""
    return _miss_limiter.full(network_key(client_ip))


def record_unknown_name(client_ip: str) -> None:
    _miss_limiter.hit(network_key(client_ip))


def not_found_budget_used() -> bool:
    """Call when about to answer 404 for an unknown name: True means the global 404 budget of this
    window is used up and the caller should answer 429 instead."""
    if _not_found_limiter.hit("404"):
        return False
    if _not_found_log.hit("404"):
        logging.getLogger(__name__).warning(
            f"Global limit of {NOT_FOUND_GLOBAL_LIMIT} unknown names per {RATE_LIMIT_WINDOW} s reached: answering 429"
        )
    return True


def clear_rate_limits():
    """Clear in-memory rate limit records (useful for testing)."""
    _ip_limiter.clear()
    _image_limiter.clear()
    _not_found_limiter.clear()
    _not_found_log.clear()
    _miss_limiter.clear()


def prune_rate_limits():
    """Drop entries that have aged out of the rate-limit window entirely.

    The limiters only trim a key's own timestamp list when that key makes a new request, so a
    client that stops coming back stays in the table. Call this periodically from a background
    worker to bound memory over long uptime."""
    _ip_limiter.prune()
    _image_limiter.prune()
    _miss_limiter.prune()
