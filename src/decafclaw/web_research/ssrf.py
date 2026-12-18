"""SSRF protection for fetched URLs.

Blocks requests that would target loopback, link-local (including the
cloud-metadata endpoint ``169.254.169.254``), RFC1918 private ranges, or any
other non-globally-routable address — before any outbound request is made.

The guard is deliberately resolver-injectable so tests (and callers with a
custom DNS strategy) never depend on live name resolution. Hostnames are
resolved to their addresses and every resolved address must be globally
routable; an explicit ``allowlist`` opts specific hosts or networks back in.

See issue #2620 (epic #2616).
"""

import ipaddress
import socket
from collections.abc import Callable, Iterable, Sequence
from typing import Any
from urllib.parse import urlsplit

# An address resolver maps a hostname to the list of IP addresses it resolves
# to. Inject a custom resolver (e.g. one that refuses all names) to change the
# DNS strategy; the default uses :func:`socket.getaddrinfo`.
Resolver = Callable[[str], Sequence[ipaddress.IPv4Address | ipaddress.IPv6Address]]

# Ranges that are never safe to fetch by default. ``is_blocked_address`` also
# applies the comprehensive ``is_global``/``is_private`` checks below, so this
# tuple is the explicit, documented subset the issue calls out plus the usual
# special-purpose reservations.
_BLOCKED_V4 = (
    ipaddress.ip_network("0.0.0.0/8"),  # "this host" / broadcast reserved
    ipaddress.ip_network("10.0.0.0/8"),  # RFC1918 private
    ipaddress.ip_network("100.64.0.0/10"),  # RFC6598 CGNAT
    ipaddress.ip_network("127.0.0.0/8"),  # loopback
    ipaddress.ip_network("169.254.0.0/16"),  # link-local + cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),  # RFC1918 private
    ipaddress.ip_network("192.0.0.0/24"),  # IETF protocol assignments
    ipaddress.ip_network("192.0.2.0/24"),  # TEST-NET-1
    ipaddress.ip_network("192.168.0.0/16"),  # RFC1918 private
    ipaddress.ip_network("198.18.0.0/15"),  # benchmarking
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),  # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),  # multicast
    ipaddress.ip_network("240.0.0.0/4"),  # reserved / future + broadcast
    ipaddress.ip_network("255.255.255.255/32"),  # limited broadcast
)
_BLOCKED_V6 = (
    ipaddress.ip_network("::/128"),  # unspecified
    ipaddress.ip_network("::1/128"),  # loopback
    ipaddress.ip_network("fc00::/7"),  # unique local (ULA)
    ipaddress.ip_network("fe80::/10"),  # link-local
    ipaddress.ip_network("ff00::/8"),  # multicast
)
_BLOCKED_NETWORKS = (*_BLOCKED_V4, *_BLOCKED_V6)


class SSRFBlockedError(Exception):
    """Raised when a URL resolves to an address that is not safe to fetch."""


def _unwrap(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Flatten an IPv4-mapped IPv6 address (``::ffff:127.0.0.1``) to IPv4."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def is_blocked_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True when ``address`` must not be fetched: non-globally-routable.

    Covers loopback, link-local (the ``169.254.169.254`` metadata endpoint),
    RFC1918/ULA private ranges, multicast, reserved, and unspecified ranges,
    plus any address that is not globally routable.
    """
    address = _unwrap(address)
    if any(address in network for network in _BLOCKED_NETWORKS):
        return True
    if address.is_loopback or address.is_link_local or address.is_private or address.is_reserved:
        return True
    if address.is_multicast or address.is_unspecified:
        return True
    return not address.is_global


def _default_resolver(host: str) -> Sequence[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve ``host`` to its IP addresses via :func:`socket.getaddrinfo`."""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise SSRFBlockedError(f"could not resolve host {host!r}: {e}") from e
    return [ipaddress.ip_address(info[4][0]) for info in infos]


def _addresses_for_host(host: str, resolver: Resolver | None) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve ``host`` (an IP literal short-circuits) to its addresses.

    Fails closed: any resolution error becomes :class:`SSRFBlockedError` so an
    unresolvable or hostile host is never fetched.
    """
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        if resolver is None:
            return list(_default_resolver(host))
        return list(resolver(host))
    except SSRFBlockedError:
        raise
    except Exception as e:
        raise SSRFBlockedError(f"could not resolve host {host!r}: {e}") from e


def _host_allowlisted(host: str, allowlist: Iterable[str]) -> bool:
    """True when ``host`` exactly matches an allowlist hostname entry."""
    host = host.strip(".").lower()
    for entry in allowlist:
        entry = entry.strip()
        if not entry:
            continue
        # Hostname entries (no "/" and not an IP/CIDR literal) match by name.
        if "/" in entry:
            continue
        try:
            ipaddress.ip_address(entry)
            continue  # a bare IP belongs to the network check, not the name check
        except ValueError:
            pass
        if entry.strip(".").lower() == host:
            return True
    return False


def _addresses_allowlisted(
    addresses: Sequence[ipaddress.IPv4Address | ipaddress.IPv6Address], allowlist: Iterable[str]
) -> bool:
    """True when any resolved address falls inside an allowlisted IP/CIDR."""
    for entry in allowlist:
        entry = entry.strip()
        if not entry:
            continue
        try:
            network: Any = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        for address in addresses:
            if _unwrap(address) in network:
                return True
    return False


def assert_url_allowed(url: str, *, allowlist: Iterable[str] = (), resolver: Resolver | None = None) -> None:
    """Raise :class:`SSRFBlockedError` unless ``url`` is safe to fetch.

    Call this before any outbound request. ``allowlist`` accepts hostnames
    (exact, case-insensitive) and IP/CIDR literals; an allowlisted host or
    network is permitted even when it would otherwise be blocked.
    """
    try:
        parsed = urlsplit(url)
    except ValueError as e:
        raise SSRFBlockedError(f"malformed URL: {url!r}") from e
    if parsed.scheme not in ("http", "https"):
        raise SSRFBlockedError(f"unsupported scheme {parsed.scheme!r} in {url!r}")
    host = parsed.hostname
    if not host:
        raise SSRFBlockedError(f"URL has no host: {url!r}")

    allowlist = list(allowlist)
    if _host_allowlisted(host, allowlist):
        return

    addresses = _addresses_for_host(host, resolver)
    if not addresses:
        raise SSRFBlockedError(f"host {host!r} resolved to no addresses")
    if _addresses_allowlisted(addresses, allowlist):
        return

    blocked = next((addr for addr in addresses if is_blocked_address(addr)), None)
    if blocked is not None:
        raise SSRFBlockedError(f"host {host!r} resolves to blocked address {blocked}")


def check_url(url: str, *, allowlist: Iterable[str] = (), resolver: Resolver | None = None) -> bool:
    """Non-raising companion to :func:`assert_url_allowed`: True when allowed."""
    try:
        assert_url_allowed(url, allowlist=allowlist, resolver=resolver)
        return True
    except SSRFBlockedError:
        return False


async def guarded_fetch(
    url: str,
    fetch: Callable[..., Any],
    *,
    allowlist: Iterable[str] = (),
    resolver: Resolver | None = None,
    **fetch_kwargs: Any,
) -> Any:
    """Apply the SSRF guard, then ``await fetch(url, **fetch_kwargs)``.

    The guard runs first, so a blocked URL raises :class:`SSRFBlockedError`
    before ``fetch`` (and therefore any network I/O) is invoked.
    """
    assert_url_allowed(url, allowlist=allowlist, resolver=resolver)
    return await fetch(url, **fetch_kwargs)
