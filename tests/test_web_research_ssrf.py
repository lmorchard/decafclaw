"""Tests for the web_research SSRF guard (issue #2620).

These prove the acceptance criterion: private/metadata IP URLs are rejected
before any outbound request. No test touches the network — hostnames use an
injected resolver and literal IPs short-circuit resolution.
"""

import ipaddress

import pytest

from decafclaw.web_research import (
    SSRFBlockedError,
    assert_url_allowed,
    check_url,
    guarded_fetch,
    is_blocked_address,
)


def _addr(text: str):
    return ipaddress.ip_address(text)


# -- Acceptance criterion: private/metadata IPs are blocked -------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.0.0.1:8080/admin",
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata endpoint
        "http://169.254.1.1/",
        "http://10.0.0.5/",
        "http://10.255.255.255/",
        "http://172.16.0.5/",
        "http://172.31.99.99/",
        "http://192.168.1.10/",
        "http://[::1]/",
        "http://[fd00::1]/",  # IPv6 ULA
        "http://[fe80::1]/",  # IPv6 link-local
        "http://0.0.0.0/",
        "http://100.64.1.1/",  # CGNAT
        "http://224.0.0.1/",  # multicast
    ],
)
def test_private_and_metadata_urls_blocked(url):
    assert check_url(url) is False
    with pytest.raises(SSRFBlockedError):
        assert_url_allowed(url)


def test_ipv4_mapped_ipv6_loopback_blocked():
    """``::ffff:127.0.0.1`` must not smuggle loopback past the guard."""
    assert is_blocked_address(_addr("::ffff:127.0.0.1")) is True
    assert check_url("http://[::ffff:127.0.0.1]/") is False


# -- Public addresses are allowed --------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://8.8.8.8/",
        "https://example.com/page",
        "http://93.184.216.34/",
        "http://[2606:2800:220:1:248:1893:25c8:1946]/",
    ],
)
def test_public_urls_allowed(url):
    assert check_url(url) is True
    assert_url_allowed(url)  # does not raise


# -- Hostname resolution (injected resolver, no network) ---------------------


def test_hostname_resolving_to_private_is_blocked():
    resolver = lambda host: [_addr("127.0.0.1")]  # noqa: E731
    assert check_url("http://evil.example/", resolver=resolver) is False


def test_hostname_resolving_to_public_is_allowed():
    resolver = lambda host: [_addr("93.184.216.34")]  # noqa: E731
    assert check_url("http://good.example/", resolver=resolver) is True


def test_any_private_resolution_among_many_blocks():
    """A host with several A records is blocked if any record is private."""
    resolver = lambda host: [_addr("93.184.216.34"), _addr("10.0.0.1")]  # noqa: E731
    assert check_url("http://mixed.example/", resolver=resolver) is False


def test_resolution_failure_fails_closed():
    def resolver(host):
        raise OSError("dns unreachable")

    assert check_url("http://x.example/", resolver=resolver) is False
    with pytest.raises(SSRFBlockedError):
        assert_url_allowed("http://x.example/", resolver=resolver)


# -- Allowlist ---------------------------------------------------------------


def test_allowlist_permits_specific_hostname():
    assert check_url("http://localhost:8080/api", allowlist=["localhost"]) is True
    # A different host is still blocked.
    assert check_url("http://127.0.0.1:8080/api", allowlist=["localhost"]) is False


def test_allowlist_permits_cidr_network():
    assert check_url("http://10.1.2.3/", allowlist=["10.0.0.0/8"]) is True
    assert check_url("http://192.168.1.1/", allowlist=["10.0.0.0/8"]) is False


def test_allowlist_is_case_insensitive_on_host():
    assert check_url("http://LOCALHOST:8080/", allowlist=["localhost"]) is True


# -- Scheme / malformed input ------------------------------------------------


@pytest.mark.parametrize("url", ["ftp://127.0.0.1/x", "file:///etc/passwd", "gopher://127.0.0.1/"])
def test_non_http_scheme_blocked(url):
    assert check_url(url) is False


def test_url_without_host_blocked():
    assert check_url("http:///path") is False
    with pytest.raises(SSRFBlockedError):
        assert_url_allowed("http:///path")


# -- guarded_fetch enforces ordering (no outbound request on block) ----------


async def test_guarded_fetch_blocks_before_calling_fetch():
    called: list[str] = []

    async def fetch(url, **kwargs):
        called.append(url)
        return "body"

    with pytest.raises(SSRFBlockedError):
        await guarded_fetch("http://169.254.169.254/latest/meta-data/", fetch)
    assert called == []  # the fetch never ran


async def test_guarded_fetch_allows_and_returns_fetch_result():
    called: list[str] = []

    async def fetch(url, **kwargs):
        called.append(url)
        return "body"

    result = await guarded_fetch("https://example.com/", fetch)
    assert result == "body"
    assert called == ["https://example.com/"]


async def test_guarded_fetch_honors_allowlist():
    called: list[str] = []

    async def fetch(url, **kwargs):
        called.append(url)
        return "body"

    result = await guarded_fetch("http://127.0.0.1:9/x", fetch, allowlist=["127.0.0.1"])
    assert result == "body"
    assert called == ["http://127.0.0.1:9/x"]
