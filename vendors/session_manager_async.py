"""
Async Session Manager for Vendor Adapters

Centralized HTTP session pooling using aiohttp for all vendor adapters.

Benefits:
- Connection reuse across all adapters (2-5x faster syncs)
- One session per vendor (not per city)
- Async I/O for concurrent city fetching
- Automatic cleanup on shutdown

Replaces: vendors/session_manager.py (sync version with requests)
"""

import asyncio
import os
import ssl
import aiohttp
from aiohttp_socks import ProxyConnector
from typing import Any, Awaitable, Callable, Dict, List, Optional

from config import config, get_logger
from vendors.network_routes import routes_via_tunnel
from vendors.rate_limiter_async import PER_HOST_SLOTS, SLOTS, TUNNEL_CONNECTIONS

logger = get_logger(__name__).bind(component="vendor")

# Vendors whose TLS chain anchors in a root that the system ca-certificates
# package has dropped. We add those roots (data/ca_supplement.pem) on top of the
# system defaults for these vendors only -- proper verification, not disabled.
# eScribe: ca-certificates 20260601 removed AAA Certificate Services, which its
# Cloudflare/SSL.com chain still anchors to.
_VENDORS_NEEDING_CA_SUPPLEMENT = frozenset({"escribe"})
_CA_SUPPLEMENT_PATH = os.path.join(config.DB_DIR, "ca_supplement.pem")
_supplemented_ssl_context: Optional[ssl.SSLContext] = None


def _ca_supplemented_context() -> ssl.SSLContext:
    """System trust store plus the supplemental roots in data/ca_supplement.pem.

    Cached process-wide. Falls back to the plain default context if the file is
    missing so a packaging slip degrades to standard trust rather than breaking
    TLS outright.
    """
    global _supplemented_ssl_context
    if _supplemented_ssl_context is None:
        ctx = ssl.create_default_context()
        if os.path.exists(_CA_SUPPLEMENT_PATH):
            ctx.load_verify_locations(cafile=_CA_SUPPLEMENT_PATH)
        else:
            logger.warning("ca supplement file missing", path=_CA_SUPPLEMENT_PATH)
        _supplemented_ssl_context = ctx
    return _supplemented_ssl_context


# Bumped 2026-09-11. Keep this within a year or two of current Chrome.
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)


class AsyncSessionManager:
    """
    Manages aiohttp client sessions for vendor adapters.

    Creates one shared session per vendor with connection pooling.
    Sessions are created lazily and reused for process lifetime.
    """

    _sessions: Dict[str, aiohttp.ClientSession] = {}
    # Adapters that hold non-aiohttp clients (curl_cffi, etc.) register an
    # async closer here so close_all() can tear them down too. Without this,
    # libcurl handles in adapters like municode/visioninternet stay open past
    # process shutdown, leaving CLOSE_WAIT sockets and deadlocking asyncpg's
    # Pool.close() teardown path.
    _extra_closers: List[Callable[[], Awaitable[None]]] = []
    _closed = False

    # Budget for any single foreign-session close. curl_cffi sessions can hold
    # in-flight requests that won't unblock; we'd rather log+move on than hang
    # the event loop.
    _FOREIGN_CLOSE_TIMEOUT_SECONDS = 10

    @classmethod
    async def get_session(
        cls, vendor: str, timeout_total: int = 30, *, url: Optional[str] = None
    ) -> aiohttp.ClientSession:
        """
        Get or create aiohttp session for vendor.

        Args:
            vendor: Vendor name (e.g., "legistar", "primegov", "granicus")
            timeout_total: Total timeout in seconds (default: 30s)
            url: The request's URL. When its host sits on a network that
                blocks the VPS (vendors.network_routes), the vendor's
                tunneled session is returned instead of the direct one.

        Returns:
            Shared aiohttp.ClientSession for vendor
        """
        if cls._closed:
            raise RuntimeError("AsyncSessionManager has been closed")

        tunneled = bool(url) and await routes_via_tunnel(url)
        key = f"{vendor}+tunnel" if tunneled else vendor
        if key not in cls._sessions or cls._sessions[key].closed:
            # Create new session with connection pooling
            timeout = aiohttp.ClientTimeout(
                total=timeout_total,
                connect=10,  # 10s to establish connection
                sock_read=timeout_total  # Total time to read response
            )

            # Connection pooling configuration
            # Request pacing belongs to the rate limiter; these caps only bound
            # concurrent transfers, so they derive from the same slot counts.
            # A flat 20 total starved 30 CivicPlus workers into timeouts that
            # count the pool wait, and a flat 5 per host held CivicClerk to five
            # downloads from its one Azure blob host (2026-10-03).
            vendor_slots = SLOTS.get(vendor, 1)
            connector_kwargs: Dict[str, Any] = {
                "limit": 0 if vendor in PER_HOST_SLOTS else max(20, 4 * vendor_slots),
                "limit_per_host": max(5, vendor_slots),
                "ttl_dns_cache": 300,  # Cache DNS for 5 minutes
                "enable_cleanup_closed": True,  # Clean up closed connections
            }
            if vendor in _VENDORS_NEEDING_CA_SUPPLEMENT:
                connector_kwargs["ssl"] = _ca_supplemented_context()
            if tunneled:
                # Home bandwidth: a few connections in total, one per host.
                connector = ProxyConnector.from_url(
                    config.RESIDENTIAL_PROXY,
                    rdns=True,
                    limit=TUNNEL_CONNECTIONS,
                    limit_per_host=1,
                    ttl_dns_cache=300,
                    enable_cleanup_closed=True,
                    **({"ssl": connector_kwargs["ssl"]} if "ssl" in connector_kwargs else {}),
                )
            else:
                connector = aiohttp.TCPConnector(**connector_kwargs)

            # Browser-like headers to avoid bot detection.
            #
            # The version here is load-bearing and it expires. Chrome/119 was
            # pinned in 2024; by 2026 WAFs reject it as a stale-browser
            # signature, and a vendor blocked this way looks exactly like a
            # vendor that publishes nothing. Sebastopol returned 403 to
            # Chrome/119 and 200 to Chrome/131 and everything above it on the
            # same URL (verified 2026-09-11), which is how three adapters sat
            # at zero coverage through a sweep that filled 4,788 rows.
            # Re-check this when an adapter's coverage is zero across a whole
            # vendor rather than assuming the sites are empty.
            headers = {
                "User-Agent": _BROWSER_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                # Let aiohttp advertise only compression formats it can decode.
                "Connection": "keep-alive"
            }

            cls._sessions[key] = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                headers=headers,
                raise_for_status=False  # Don't raise on 4xx/5xx (handle in adapters)
            )

            logger.debug(
                "created async session",
                vendor=vendor,
                max_connections=20,
                timeout_seconds=timeout_total
            )

        return cls._sessions[key]

    @classmethod
    def register_closer(cls, closer: Callable[[], Awaitable[None]]) -> None:
        """Register an async cleanup callback for non-aiohttp clients.

        Adapters that lazy-init curl_cffi (or any other client outside this
        manager's bookkeeping) must call this so close_all() can tear them
        down. The callback should be idempotent.
        """
        if cls._closed:
            logger.warning("register_closer called after close_all; resource may leak")
            return
        cls._extra_closers.append(closer)

    @classmethod
    async def close_all(cls):
        """
        Close all active sessions (cleanup on shutdown).

        Call this when application is shutting down to properly
        close all HTTP connections.
        """
        if cls._closed:
            return

        logger.info(
            "closing async sessions",
            session_count=len(cls._sessions),
            extra_closer_count=len(cls._extra_closers),
        )

        for vendor, session in cls._sessions.items():
            if not session.closed:
                await session.close()
                logger.debug("closed async session", vendor=vendor)

        # Close non-aiohttp clients (e.g. curl_cffi). Bound each call so a
        # stuck libcurl handle can't deadlock the whole shutdown -- we'd rather
        # leak one fd than hang asyncpg's Pool.close().
        for closer in cls._extra_closers:
            try:
                await asyncio.wait_for(closer(), timeout=cls._FOREIGN_CLOSE_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                logger.warning("foreign session close timed out", timeout_seconds=cls._FOREIGN_CLOSE_TIMEOUT_SECONDS)
            except Exception as e:
                logger.warning("foreign session close failed", error=str(e), error_type=type(e).__name__)

        cls._sessions.clear()
        cls._extra_closers.clear()
        cls._closed = True

    @classmethod
    async def close_session(cls, vendor: str):
        """
        Close session for specific vendor.

        Args:
            vendor: Vendor name to close session for
        """
        for key in (vendor, f"{vendor}+tunnel"):
            session = cls._sessions.pop(key, None)
            if session is not None and not session.closed:
                await session.close()
                logger.debug("closed async session", vendor=key)

    @classmethod
    def get_stats(cls) -> Dict[str, Any]:
        """Get statistics about active sessions"""
        stats: Dict[str, Any] = {
            "total_sessions": len(cls._sessions),
            "closed": cls._closed,
            "vendors": {}
        }

        for vendor, session in cls._sessions.items():
            connector = session.connector
            if connector and hasattr(connector, "_conns"):
                stats["vendors"][vendor] = {
                    "closed": session.closed,
                    "active_connections": len(connector._conns) if hasattr(connector, "_conns") else 0
                }

        return stats
