import ipaddress
import logging
import socket
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)


def is_private_ip(hostname: str) -> bool:
    """
    Check if a hostname resolves to a private/internal IP address.
    Protects against SSRF attacks by blocking access to internal networks.
    """
    try:
        # Try to parse as IP address directly
        ip = ipaddress.ip_address(hostname)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
    except ValueError:
        # Not a direct IP, try to resolve hostname
        try:
            # Get all IP addresses for this hostname
            addr_info = socket.getaddrinfo(hostname, None)
            for info in addr_info:
                ip_str = info[4][0]
                ip = ipaddress.ip_address(ip_str)
                # Block if ANY resolved IP is private/internal
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                    return True
            return False
        except (socket.gaierror, socket.error) as exc:
            # Cannot resolve.
            # Fail securely: block unresolved domains to prevent DNS rebinding
            # and SSRF bypasses via unresolvable addresses.
            logger.warning("Could not resolve hostname, blocking connection (%s)", type(exc).__name__)
            return True


def hostname_without_port(value: str) -> str:
    """Return the bare host name of a configured host.

    ``EXTERNAL_HOSTNAME`` may carry a port (``nas.local:8000``) or a scheme. Host header checks compare
    the name alone, so everything else is dropped. Wildcards such as ``*.example.com`` are kept.
    """
    value = value.strip()
    try:
        return urlsplit(value if "://" in value else f"//{value}").hostname or ""
    except ValueError:
        return ""


def join_url(base: str, *parts: str) -> str:
    """
    Safely join a base URL with one or more path parts.

    Uses urllib.parse to correctly handle scheme/netloc/query/fragment so that
    only the path component is modified.  Leading and trailing slashes are
    stripped from each part before joining, preventing double-slash sequences
    at segment boundaries without touching the scheme separator or query string.

    Examples:
        join_url("https://example.com/dav/", "/remote/", "file.pdf")
        -> "https://example.com/dav/remote/file.pdf"
    """
    parsed = urlsplit(base)
    # Strip each part once and filter out empty segments; use walrus operator
    # to avoid calling strip twice per iteration.
    stripped_parts = [s for p in parts if (s := p.strip("/"))]
    base_path = parsed.path.rstrip("/")
    new_path = base_path + "/" + "/".join(stripped_parts) if stripped_parts else base_path
    # Ensure path is non-empty so the reconstructed URL is valid.
    if not new_path:
        new_path = "/"
    return urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, parsed.fragment))


def _allowed_private_entries() -> list[str]:
    """Return the operator's allow-list of private integration hosts (lower-case, stripped)."""
    from app.config import settings

    raw = getattr(settings, "integration_allowed_private_hosts", None) or ""
    return [entry.strip().lower() for entry in str(raw).split(",") if entry.strip()]


def _is_allowlisted(hostname: str, entries: list[str]) -> bool:
    """Return True when *hostname* matches an allow-list entry (exact host, IP, or CIDR)."""
    host = hostname.strip().lower().rstrip(".")
    if host in entries:
        return True
    networks = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    if not networks:
        return False
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host, None)}
        except (socket.gaierror, OSError):
            return False
    # Every resolved address must be covered, otherwise DNS could mix in another internal target.
    return bool(addresses) and all(any(addr in net for net in networks) for addr in addresses)


def is_blocked_integration_host(hostname: str) -> bool:
    """Return True when a user-supplied integration host must not be contacted.

    Private, loopback, link-local, reserved and unresolvable hosts are blocked (see
    :func:`is_private_ip`) unless the operator lists them in ``INTEGRATION_ALLOWED_PRIVATE_HOSTS``.
    """
    if not is_private_ip(hostname):
        return False
    entries = _allowed_private_entries()
    return not (entries and _is_allowlisted(hostname, entries))


def resolve_allowed_address(hostname: str, port: int) -> str | None:
    """Resolve a user-supplied host once and return an address to connect to, or None when it is not allowed.

    The caller connects to exactly this address, so the name cannot point somewhere else between check and
    connection. Every address the name resolves to must be public or on the operator's allow-list.
    """
    entries = _allowed_private_entries()
    listed_name = hostname.strip().lower().rstrip(".") in entries
    try:
        found = [info[4][0] for info in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)]
    except (OSError, UnicodeError) as exc:
        logger.warning("Could not resolve the host of an integration (%s)", type(exc).__name__)
        return None
    for text in found:
        ip = ipaddress.ip_address(text)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if (not ip.is_global or ip.is_multicast) and not listed_name and not _is_allowlisted(str(ip), entries):
            logger.warning("Integration host resolves to an address that is not allowed")
            return None
    return str(found[0]) if found else None


def _extract_hostname(value: object) -> str | None:
    """Return the hostname from a URL (``https://host:8000/x``) or a bare ``host[:port]`` value."""
    text = str(value or "").strip()
    if not text:
        return None
    # A bare IPv6 address has no brackets and cannot be parsed as a URL authority.
    if text.count(":") > 1 and "://" not in text:
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            pass
    try:
        parsed = urlsplit(text if "://" in text else f"//{text}")
        return parsed.hostname or None
    except ValueError:
        # Malformed values (e.g. bad IPv6 brackets) are treated as unsafe by returning the raw text.
        return text


# Config keys that hold a user-supplied network target, per integration type.
_INTEGRATION_HOST_KEYS: dict[str, tuple[str, ...]] = {
    "IMAP": ("host",),
    "S3": ("endpoint_url",),
    "WEBDAV": ("url",),
    "NEXTCLOUD": ("url",),
    "FTP": ("host",),
    "SFTP": ("host",),
    "EMAIL": ("host",),
    "PAPERLESS": ("host", "url"),
    "OUTGOING_WEBHOOK": ("url",),
}
# Watch-folder sources whose config carries a user-supplied endpoint.
_WATCH_FOLDER_HOST_KEYS: dict[str, tuple[str, ...]] = {
    "ftp": ("host",),
    "sftp": ("host",),
    "s3": ("endpoint_url",),
    "webdav": ("url",),
    "nextcloud": ("url",),
}


def find_blocked_integration_host(integration_type: str, config: dict | None) -> str | None:
    """Return the first user-supplied host in an integration config that must not be contacted.

    Used both when an integration is saved and right before a worker connects, so a host
    that later resolves to an internal address (DNS rebinding) is caught as well.

    Args:
        integration_type: The ``IntegrationType`` value (e.g. ``"WEBDAV"``).
        config: The decoded, non-secret integration config.

    Returns:
        The offending hostname, or ``None`` when every configured host is allowed.
    """
    if not isinstance(config, dict):
        return None
    if integration_type == "WATCH_FOLDER":
        keys = _WATCH_FOLDER_HOST_KEYS.get(str(config.get("source_type") or "").lower(), ())
    else:
        keys = _INTEGRATION_HOST_KEYS.get(integration_type, ())
    # IMAP connections are checked with the strict is_private_ip() at connect time (no allow-list),
    # so saving must apply the same rule.
    check = is_private_ip if integration_type == "IMAP" else is_blocked_integration_host
    for key in keys:
        hostname = _extract_hostname(config.get(key))
        if hostname and check(hostname):
            return hostname
    return None
