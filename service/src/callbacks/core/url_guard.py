"""Keeps callbacks away from private networks (server-side request forgery).

The guard has two parts, and a callback has to pass both:

- ``parse_callback_url`` checks the URL text. It runs at admission and again
  before every attempt. It does no DNS lookup.
- ``GuardedResolver`` checks the addresses a host name resolves to, at the
  moment of the connection. aiohttp connects to the addresses the resolver
  returns, so the address that's checked is the address that's used. A host
  can't pass the check with one address and then be reached at another.
"""

import ipaddress
import socket
from dataclasses import dataclass

from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import ThreadedResolver
from yarl import URL

from callbacks.core.config import Settings, get_settings


@dataclass(frozen=True, slots=True)
class ParsedCallbackUrl:
    """A callback URL that passed the syntax checks."""

    host: str
    port: int
    url: str


class CallbackUrlError(ValueError):
    """The callback URL isn't allowed. ``reason`` is safe to show to the caller."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BlockedAddressError(CallbackUrlError):
    """The host resolves to an address that callbacks must not reach.

    It isn't an ``OSError``, so aiohttp doesn't wrap it in a DNS error and the
    delivery worker can tell a blocked address from a failed lookup.
    """


# IPv6 ranges whose last 32 bits are an IPv4 address that the packet can end
# up at: NAT64 (RFC 6052) and the deprecated IPv4-compatible form.
_EMBEDDED_IPV4_NETWORKS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("::/96"),
)

_MAX_HOST_CHARS = 253
_MAX_LABEL_CHARS = 63


def is_global_address(address: str) -> bool:
    """Returns whether an IP address is on the public internet.

    An IPv6 address that embeds an IPv4 address, such as the IPv4-mapped
    ``::ffff:10.0.0.1`` or the NAT64 ``64:ff9b::10.0.0.1``, reaches the IPv4
    address inside it, so that inner address is the one to check.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in network for network in _EMBEDDED_IPV4_NETWORKS):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global


def is_allowlisted(host: str, port: int, settings: Settings) -> bool:
    """Returns whether ``host:port`` is a private target that dev permits.

    The match is on the exact host and port. Production has no allowlist.
    """
    if settings.env != "dev":
        return False
    target = f"{_normalize_host(host)}:{port}"
    entries = settings.callback_allow_private.split(",")
    return any(target == _normalize_entry(entry) for entry in entries if entry.strip())


def parse_callback_url(url: str, settings: Settings | None = None) -> ParsedCallbackUrl:
    """Checks the syntax of a callback URL and returns its host and port.

    The URL is parsed with yarl, the parser aiohttp uses to connect, so the
    host that's checked here is the host that's connected to.

    Raises:
        CallbackUrlError: The URL breaks one of the callback URL rules.
    """
    settings = settings or get_settings()
    if len(url) > settings.max_url_chars:
        raise CallbackUrlError(f"The URL is longer than {settings.max_url_chars} characters.")
    if any(char.isspace() or not char.isprintable() for char in url):
        raise CallbackUrlError("The URL contains whitespace or control characters.")
    try:
        parsed = URL(url)
        host, port = parsed.raw_host, parsed.port
    except ValueError as exc:
        raise CallbackUrlError("The URL isn't a valid URL.") from exc
    if "@" in _authority(url):
        raise CallbackUrlError("The URL must not contain a user name or password.")
    if not host or port is None:
        raise CallbackUrlError("The URL must have a host.")
    if not _is_ip_literal(host) and not _has_valid_labels(host):
        raise CallbackUrlError("The URL's host isn't a valid DNS name.")

    allowlisted = is_allowlisted(host, port, settings)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and allowlisted):
        raise CallbackUrlError("The URL must use https.")
    if settings.env != "dev" and port != 443:
        raise CallbackUrlError("The URL must use port 443.")
    if _is_ip_literal(host) and not allowlisted and not is_global_address(host):
        raise CallbackUrlError("The URL must not point to a private or reserved address.")
    return ParsedCallbackUrl(host=host, port=port, url=url)


class GuardedResolver(AbstractResolver):
    """Resolves a host and refuses it unless every address is global.

    One private address among several public ones is enough to refuse: the
    connection could go to any of them.
    """

    def __init__(self, settings: Settings, inner: AbstractResolver | None = None) -> None:
        self._settings = settings
        self._inner = inner or ThreadedResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        results = await self._inner.resolve(host, port, family)
        if not results:
            raise OSError(f"No addresses found for {host}")
        if is_allowlisted(host, port, self._settings):
            return results
        if not all(is_global_address(result["host"]) for result in results):
            raise BlockedAddressError("The host resolves to a private or reserved address.")
        return results

    async def close(self) -> None:
        await self._inner.close()


def _authority(url: str) -> str:
    """Returns the text between ``://`` and the path, as the caller wrote it.

    The parser drops an empty user name (``https://@host``), so the check for
    user information reads the raw text.
    """
    rest = url.partition("://")[2]
    for delimiter in "/?#":
        rest = rest.partition(delimiter)[0]
    return rest


def _is_ip_literal(host: str) -> bool:
    """Mirrors aiohttp's test for hosts that it connects to without a lookup.

    aiohttp skips the resolver for any host that is all digits and dots, or
    that contains a colon. Such a host never reaches ``GuardedResolver``, so
    it's checked as an address here. A form that isn't a strict IP address,
    such as ``127.1`` or ``2130706433``, fails that check and is refused.
    """
    return ":" in host or host.replace(".", "").isdigit()


def _has_valid_labels(host: str) -> bool:
    """Returns whether a host name fits the DNS length limits (RFC 1035).

    A name that breaks them can't be looked up: the lookup fails with an
    encoding error, not with a DNS error. One trailing dot is allowed.
    """
    name = host.removesuffix(".")
    labels = name.split(".")
    return len(name) <= _MAX_HOST_CHARS and all(
        1 <= len(label) <= _MAX_LABEL_CHARS for label in labels
    )


def _normalize_host(host: str) -> str:
    return host.lower().rstrip(".").removeprefix("[").removesuffix("]")


def _normalize_entry(entry: str) -> str:
    host, _, port = entry.strip().rpartition(":")
    return f"{_normalize_host(host)}:{port}"
