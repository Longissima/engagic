"""Which destinations must be reached through the residential tunnel.

Routing is by the address a host resolves to, not by vendor or city: a block
is a network fact, and every client that lands on a blocked network (adapter,
pulse probe, document download, whatever vendor label it carries) needs the
same route. Hosts not on a blocked network keep the direct path.
"""

import asyncio
import time
from ipaddress import ip_address, ip_network
from typing import Dict, Tuple
from urllib.parse import urlparse

from config import config, get_logger

logger = get_logger(__name__).bind(component="vendor")

# CivicPlus's own hosting (ARIN: CivicPlus, LLC) has silently dropped every TCP
# connection from the VPS (5.78.189.81, Hetzner) since about 2026-10-26, while
# the same sites answer from the residential tunnel and Cloudflare-fronted
# CivicPlus sites answer directly. Remove a range once a direct connect works
# again; the tunnel carries home bandwidth and is paced accordingly
# (rate_limiter_async.TUNNEL_DELAY). The list is every net ARIN registers to
# org ICONE-2 (whois.arin.net/rest/org/ICONE-2/nets, checked 2026-12-09);
# 131.149.240.0/22 was missed at first and left Canby OR, Winchester KY and
# others failing discovery with direct connects timing out.
TUNNELED_NETWORKS = tuple(
    ip_network(cidr) for cidr in (
        "208.90.188.0/22", "207.38.72.0/21", "192.196.0.0/24", "131.149.240.0/22",
    )
)

# Hosts whose WAF challenges the VPS and answers only a browser TLS fingerprint
# arriving from the residential tunnel (curl_cffi Chrome impersonation). Tested
# 2026-12-09 on meetings.municode.com: plain via tunnel 403, impersonation direct
# 403, impersonation via tunnel 200. Adapters that own such a host route it
# through their curl_cffi client; pacing shares the tunnel-wide budget.
IMPERSONATED_TUNNEL_HOSTS = frozenset({"meetings.municode.com"})

_ROUTE_TTL_SECONDS = 600
_routes: Dict[str, Tuple[bool, float]] = {}
# One TCP connect to the proxy at most this often answers "is the tunnel up" for
# every adapter in the process, so an outage costs one probe, not a timeout per request.
_TUNNEL_CHECK_SECONDS = 15
_tunnel_state: Tuple[bool, float] = (True, 0.0)


def tunnel_proxy_url() -> str:
    """The tunnel's proxy URL for curl-based clients, with remote DNS. The
    tunnel drops connections whose name the client resolved itself (curl error
    97 on socks5://, tested 2026-12-09), so socks5:// becomes socks5h://.
    aiohttp-socks rejects socks5h and takes rdns=True instead
    (session_manager_async)."""
    url = config.RESIDENTIAL_PROXY
    if url.startswith("socks5://"):
        url = "socks5h://" + url[len("socks5://"):]
    return url


def mark_tunnel_down() -> None:
    """Invalidate a cached positive tunnel check after a live connection failure."""
    global _tunnel_state
    now = time.monotonic()
    if _tunnel_state[0]:
        proxy = urlparse(config.RESIDENTIAL_PROXY)
        logger.warning("residential tunnel down", proxy=f"{proxy.hostname}:{proxy.port}")
    _tunnel_state = (False, now + _TUNNEL_CHECK_SECONDS)


async def tunnel_listening(*, force: bool = False) -> bool:
    """Whether the residential tunnel accepts a connection right now.

    It is a reverse SSH forward from a laptop (launchd com.engagic.residential-tunnel):
    when the laptop sleeps or loses its network nothing listens on the port, and every
    tunneled request fails with connection refused (05:54-06:10 on 2026-12-09).

    Pass force=True after a failed tunneled request so a mid-window drop is not
    masked by the positive cache.
    """
    global _tunnel_state
    if not config.RESIDENTIAL_PROXY:
        return False
    now = time.monotonic()
    if not force and _tunnel_state[1] > now:
        return _tunnel_state[0]
    proxy = urlparse(config.RESIDENTIAL_PROXY)
    if not proxy.hostname or not proxy.port:
        return False
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(proxy.hostname, proxy.port), timeout=3)
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        up = True
    except (OSError, asyncio.TimeoutError):
        up = False
    if up != _tunnel_state[0]:
        log = logger.info if up else logger.warning
        log("residential tunnel up" if up else "residential tunnel down", proxy=f"{proxy.hostname}:{proxy.port}")
    _tunnel_state = (up, now + _TUNNEL_CHECK_SECONDS)
    return up


async def routes_via_tunnel(url: str) -> bool:
    """True when url's host resolves into a tunneled network and a tunnel is
    configured. Cached per host; a resolution failure means direct, so the
    caller reports the real DNS error."""
    if not config.RESIDENTIAL_PROXY or not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    cached = _routes.get(host)
    now = time.monotonic()
    if cached and cached[1] > now:
        return cached[0]
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443)
        routed = any(
            ip_address(info[4][0]) in net for info in infos for net in TUNNELED_NETWORKS
        )
    except OSError:
        routed = False
    _routes[host] = (routed, now + _ROUTE_TTL_SECONDS)
    if routed and not cached:
        logger.info("routing host through residential tunnel", host=host)
    return routed
