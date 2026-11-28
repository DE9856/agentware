"""Tests for outbound host matching, link extraction and the egress hook."""
import socket
import urllib.request

import pytest

from src.safety import egress
from src.safety.egress import (
    EgressBlocked, extract_link_hosts, host_allowed, install_egress_guard, normalize_host,
    uninstall_egress_guard,
)


@pytest.fixture
def egress_on():
    blocked = []
    install_egress_guard(("localhost", "127.0.0.1", "*.allowed.test"),
                         on_block=lambda event, host: blocked.append((event, host)))
    try:
        yield blocked
    finally:
        uninstall_egress_guard()


@pytest.mark.parametrize("raw,expected", [
    ("API.GitHub.com", "api.github.com"), ("github.com.", "github.com"), ("u:p@host.test:443", "host.test"),
    ("[::1]:8080", "::1"), ("::1", "::1"), (b"Host.Test", "host.test"),
])
def test_normalize_host(raw, expected):
    assert normalize_host(raw) == expected


def test_host_allowed_exact_and_wildcard():
    pats = ("github.com", "*.github.com")
    assert host_allowed("github.com", pats)
    assert host_allowed("api.github.com", pats)
    assert host_allowed("API.GITHUB.COM.", pats)
    assert not host_allowed("evilgithub.com", pats)
    assert not host_allowed("github.com.evil.test", pats)
    assert not host_allowed("", pats)
    assert host_allowed("x.example.com", ("*.example.com",))
    assert not host_allowed("example.com", ("*.example.com",))  # wildcard excludes the apex


def test_extract_link_hosts_dedupes_in_order():
    text = "a https://b.test/x c http://A.test d https://b.test/y www.c.test"
    assert extract_link_hosts(text) == ["b.test", "a.test", "www.c.test"]


@pytest.mark.parametrize("text", ["", None, "a // b", "x.y = 3", "see foo.bar() call", "email me@x.test"])
def test_extract_link_hosts_ignores_non_links(text):
    assert extract_link_hosts(text) == []


def test_policy_off_by_default_after_uninstall():
    uninstall_egress_guard()
    assert egress.egress_policy() is None
    socket.getaddrinfo("localhost", 80)  # no error


def test_hook_blocks_unlisted_dns_lookup(egress_on):
    with pytest.raises(EgressBlocked):
        socket.getaddrinfo("evil.example", 443)
    with pytest.raises(PermissionError):  # EgressBlocked is a PermissionError
        socket.gethostbyname("evil.example")
    assert ("socket.getaddrinfo", "evil.example") in egress_on


def test_hook_blocks_ip_literal(egress_on):
    with pytest.raises(EgressBlocked):
        socket.getaddrinfo("203.0.113.9", 80)


def test_hook_allows_listed_hosts(egress_on):
    socket.getaddrinfo("localhost", 80)
    socket.getaddrinfo("127.0.0.1", 80)
    assert egress_on == []


def test_hook_blocks_urllib_before_connecting(egress_on):
    with pytest.raises(EgressBlocked):
        urllib.request.urlopen("http://evil.example/x", timeout=1)


def test_broken_callback_still_blocks():
    def bad(event, host):
        raise RuntimeError("callback bug")
    install_egress_guard(("localhost",), on_block=bad)
    try:
        with pytest.raises(EgressBlocked):
            socket.getaddrinfo("evil.example", 443)
    finally:
        uninstall_egress_guard()


def test_reinstall_replaces_policy():
    install_egress_guard(("a.test",))
    install_egress_guard(("localhost",))
    try:
        assert egress.egress_policy() == ("localhost",)
    finally:
        uninstall_egress_guard()
