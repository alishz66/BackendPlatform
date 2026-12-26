"""Outbound URL allowlist and SSRF protection validator."""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Iterable, Sequence
from urllib.parse import urlsplit

from platform_core.errors import ValidationAppError

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_THIS_NET = ipaddress.ip_network("0.0.0.0/8")
_METADATA_IP = ipaddress.ip_address("169.254.169.254")
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")


class SSRFValidationError(ValidationAppError):
    """Raised when an outbound URL fails allowlist, scheme, or IP safety checks."""

    code = "SSRF_BLOCKED"


def is_blocked_ip(ip_value: str | IPAddress) -> bool:
    """Return True if an IP (including IPv6-mapped IPv4) targets private/local/reserved space."""
    parsed = ipaddress.ip_address(ip_value) if isinstance(ip_value, str) else ip_value
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped

    if (
        parsed.is_private
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
    ):
        return True

    return isinstance(parsed, ipaddress.IPv4Address) and (
        parsed == _METADATA_IP or parsed in _CGNAT_NET or parsed in _THIS_NET
    )


def _default_dns_resolver(hostname: str, port: int) -> Sequence[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def validate_outbound_url(
    url: str,
    *,
    allowed_hosts: Iterable[str],
    allow_http: bool = False,
    resolve_dns: bool = False,
    dns_resolver: Callable[[str, int], Sequence[str]] | None = None,
) -> str:
    """Validate an outbound URL against strict scheme, allowlist, and IP SSRF guards."""
    if not url or _CTRL_OR_WS_RE.search(url):
        raise SSRFValidationError("Outbound URL is empty or malformed.")

    allowlist = frozenset(h.strip().lower().rstrip(".") for h in allowed_hosts if h.strip())
    if not allowlist:
        raise SSRFValidationError("Outbound host allowlist is empty.")

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise SSRFValidationError("Outbound URL is malformed.") from exc

    scheme = parts.scheme.lower()
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if scheme not in allowed_schemes:
        raise SSRFValidationError(f"Outbound URL scheme '{scheme}' is not allowed.")

    if parts.username is not None or parts.password is not None:
        raise SSRFValidationError("Embedded credentials in outbound URLs are forbidden.")

    hostname = parts.hostname
    if not hostname:
        raise SSRFValidationError("Outbound URL must include a valid hostname.")

    normalized_host = hostname.lower().rstrip(".")

    # Always block dangerous IP literals even if mistakenly placed in allowlist.
    literal_ip: IPAddress | None = None
    try:
        literal_ip = ipaddress.ip_address(normalized_host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None and is_blocked_ip(literal_ip):
        raise SSRFValidationError("Outbound IP address is forbidden.")

    if normalized_host not in allowlist:
        raise SSRFValidationError("Outbound hostname is not in the allowlist.")

    if literal_ip is None and (resolve_dns or dns_resolver is not None):
        resolver = dns_resolver or _default_dns_resolver
        effective_port = port if port is not None else (443 if scheme == "https" else 80)
        try:
            resolved_ips = resolver(normalized_host, effective_port)
        except OSError as exc:
            raise SSRFValidationError("Outbound hostname could not be resolved.") from exc
        if not resolved_ips:
            raise SSRFValidationError("Outbound hostname resolved to zero addresses.")
        for raw_ip in resolved_ips:
            try:
                if is_blocked_ip(raw_ip):
                    raise SSRFValidationError("Outbound hostname resolves to a forbidden IP.")
            except ValueError as exc:
                raise SSRFValidationError("Outbound hostname resolved to an invalid IP.") from exc

    return url
