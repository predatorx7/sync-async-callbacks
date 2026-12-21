"""The callback URL rules and the address check. DNS is stubbed; nothing hits the network."""

import socket

import pytest
from aiohttp.abc import AbstractResolver, ResolveResult

from callbacks.core.config import Settings
from callbacks.core.url_guard import (
    BlockedAddressError,
    CallbackUrlError,
    GuardedResolver,
    parse_callback_url,
)

PROD = Settings(env="prod", callback_allow_private="receiver:9000")
DEV = Settings(env="dev", callback_allow_private="receiver:9000")


class StubResolver(AbstractResolver):
    """Answers every lookup with a fixed list of addresses."""

    def __init__(self, addresses: list[str]) -> None:
        self._addresses = addresses

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        return [
            ResolveResult(
                hostname=host,
                host=address,
                port=port,
                family=socket.AF_INET6 if ":" in address else socket.AF_INET,
                proto=0,
                flags=socket.AI_NUMERICHOST,
            )
            for address in self._addresses
        ]

    async def close(self) -> None:
        pass


def test_accepts_public_https_url() -> None:
    parsed = parse_callback_url("https://Hooks.Example.com/callbacks?x=1", PROD)
    assert (parsed.host, parsed.port) == ("hooks.example.com", 443)
    assert parsed.url == "https://Hooks.Example.com/callbacks?x=1"


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@example.com/hook",  # userinfo
        "https://@example.com/hook",  # empty userinfo
        "http://example.com/hook",  # wrong scheme
        "ftp://example.com/hook",
        "example.com/hook",  # no scheme
        "https:///hook",  # no host
        "https://example.com:8443/hook",  # non-443 port in prod
        "http://receiver:9000/hook",  # the allowlist is dev only
        "https://example.com/" + "a" * 2048,  # too long
        "https://exam\tple.com/hook",  # control character
        "https://127.0.0.1/hook",  # literal addresses never reach the resolver
        "https://[::1]/hook",
        "https://[::ffff:10.0.0.1]/hook",
        "https://[64:ff9b::10.0.0.1]/hook",  # NAT64 with a private address inside
        "https://[::10.0.0.1]/hook",  # IPv4-compatible IPv6
        "https://" + "a" * 64 + ".com/hook",  # a label over 63 characters
        "https://a..b.com/hook",  # an empty label
        "https://" + ".".join(["a" * 60] * 5) + "/hook",  # a name over 253 characters
        "https://2130706433/hook",  # 127.0.0.1 as one number
        "https://127.1/hook",  # short form of 127.0.0.1
    ],
)
def test_rejects_url_in_prod(url: str) -> None:
    with pytest.raises(CallbackUrlError):
        parse_callback_url(url, PROD)


def test_dev_allowlist_permits_exactly_its_host_and_port() -> None:
    assert parse_callback_url("http://receiver:9000/hook", DEV).port == 9000
    assert parse_callback_url("https://example.com:8443/hook", DEV).port == 8443
    for url in ("http://receiver:9001/hook", "http://other:9000/hook", "http://receiver/hook"):
        with pytest.raises(CallbackUrlError):
            parse_callback_url(url, DEV)


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],  # loopback
        ["10.1.2.3"],  # RFC 1918
        ["172.16.0.1"],
        ["192.168.1.1"],
        ["169.254.169.254"],  # link-local: cloud metadata service
        ["::1"],  # IPv6 loopback
        ["fd12:3456:789a::1"],  # IPv6 unique local
        ["fe80::1"],  # IPv6 link-local
        ["::ffff:10.0.0.1"],  # IPv4-mapped IPv6, private inside
        ["::ffff:169.254.169.254"],
        ["64:ff9b::a00:1"],  # NAT64 (RFC 6052), 10.0.0.1 inside
        ["64:ff9b::a9fe:a9fe"],  # NAT64, 169.254.169.254 inside
        ["::10.0.0.1"],  # IPv4-compatible IPv6
        ["0.0.0.0"],  # noqa: S104 - an address under test, not a bind
        ["93.184.216.34", "10.0.0.1"],  # one public, one private
        ["2606:4700:4700::1111", "::1"],
    ],
)
async def test_resolver_refuses_non_global_addresses(addresses: list[str]) -> None:
    resolver = GuardedResolver(PROD, inner=StubResolver(addresses))
    with pytest.raises(BlockedAddressError):
        await resolver.resolve("hooks.example.com", 443, socket.AF_UNSPEC)


async def test_resolver_returns_public_addresses() -> None:
    addresses = [
        "93.184.216.34",
        "2606:4700:4700::1111",
        "::ffff:93.184.216.34",
        "64:ff9b::5db8:d822",  # NAT64 with a public address inside
    ]
    resolver = GuardedResolver(PROD, inner=StubResolver(addresses))
    results = await resolver.resolve("hooks.example.com", 443, socket.AF_UNSPEC)
    assert [result["host"] for result in results] == addresses


async def test_resolver_allowlist_covers_only_its_host_and_port_in_dev() -> None:
    private = StubResolver(["172.18.0.5"])
    assert await GuardedResolver(DEV, inner=private).resolve("receiver", 9000)
    for settings, host, port in (
        (DEV, "receiver", 9001),
        (DEV, "other", 9000),
        (PROD, "receiver", 9000),
    ):
        with pytest.raises(BlockedAddressError):
            await GuardedResolver(settings, inner=private).resolve(host, port)
