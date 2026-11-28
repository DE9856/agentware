"""Tests for outbound host matching, link extraction and the egress hook."""
import socket
import urllib.request

import pytest

from src.safety import egress
from src.safety.egress import (
    DEFAULT_EGRESS_HOSTS, DEFAULT_LINK_HOSTS, EgressBlocked, extract_link_hosts, host_allowed,
    install_egress_guard, normalize_host, uninstall_egress_guard,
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


# B's full outbound host list (src/tools/), as given by person B. CI logs may
# redirect to any *.actions.githubusercontent.com subdomain.
B_EGRESS = ["api.github.com", "codeload.github.com", "pipelines.actions.githubusercontent.com",
            "results-receiver.actions.githubusercontent.com",
            "productionresultssa1.blob.core.windows.net", "api.groq.com"]


@pytest.mark.parametrize("host", B_EGRESS + ["localhost", "127.0.0.1", "::1"])
def test_default_egress_allows_b_hosts(host):
    assert host_allowed(host, DEFAULT_EGRESS_HOSTS)


@pytest.mark.parametrize("host", [
    "github.com", "uploads.github.com", "evil.example", "groq.com",
    "pypi.org", "files.pythonhosted.org",    # Docker installs run in another process
    "actions.githubusercontent.com",         # apex is not a subdomain
    "evilactions.githubusercontent.com", "actions.githubusercontent.com.evil.test",
    "raw.githubusercontent.com",
])
def test_default_egress_blocks_unneeded_hosts(host):
    assert not host_allowed(host, DEFAULT_EGRESS_HOSTS)


@pytest.mark.parametrize("host", [
    "blob.core.windows.net",                 # apex is not a subdomain
    "evilblob.core.windows.net",             # lookalike without the dot
    "blob.core.windows.net.evil.test",       # suffix trick
    "..blob.core.windows.net", ".blob.core.windows.net", "a..b.blob.core.windows.net",
    "a_b.blob.core.windows.net", "a%2f.blob.core.windows.net", "-a.blob.core.windows.net",
    "a-.blob.core.windows.net", "a b.blob.core.windows.net", "x" * 64 + ".blob.core.windows.net",
])
def test_wildcard_rejects_lookalikes(host):
    assert not host_allowed(host, DEFAULT_EGRESS_HOSTS)


def test_wildcard_accepts_real_subdomains():
    for host in ("productionresultssa19.blob.core.windows.net", "a.b-c.blob.core.windows.net",
                 "XN--BCHER-KVA.blob.core.windows.net", "a.blob.core.windows.net."):
        assert host_allowed(host, DEFAULT_EGRESS_HOSTS), host


@pytest.mark.parametrize("host", ["github.com", "api.github.com", "codeload.github.com",
                                  "gist.github.com"])
def test_link_hosts_allow_github(host):
    assert host_allowed(host, DEFAULT_LINK_HOSTS)


@pytest.mark.parametrize("host", ["docs.python.org", "peps.python.org", "DOCS.python.org."])
def test_link_hosts_allow_python_docs(host):
    assert host_allowed(host, DEFAULT_LINK_HOSTS)


@pytest.mark.parametrize("host", [
    "attacker.blob.core.windows.net", "pipelines.actions.githubusercontent.com",
    "results-receiver.actions.githubusercontent.com", "api.groq.com", "pypi.org",
    "files.pythonhosted.org", "github.com.evil.test",
    # python.org hosts are exact: no wildcard, no apex, no look-alikes
    "python.org", "wiki.python.org", "evil.docs.python.org", "python.org.evil.test",
    "docs.python.org.evil.test", "docs-python.org",
])
def test_link_hosts_block_others(host):
    assert not host_allowed(host, DEFAULT_LINK_HOSTS)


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
