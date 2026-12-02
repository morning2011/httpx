from __future__ import annotations

import ipaddress
import os
import re
import typing
from urllib.request import getproxies

from ._types import PrimitiveData

if typing.TYPE_CHECKING:  # pragma: no cover
    from ._urls import URL


def primitive_value_to_str(value: PrimitiveData) -> str:
    """
    Coerce a primitive data type into a string value.

    Note that we prefer JSON-style 'true'/'false' for boolean values here.
    """
    if value is True:
        return "true"
    elif value is False:
        return "false"
    elif value is None:
        return ""
    return str(value)


def get_environment_proxies() -> dict[str, str | None]:
    """Gets proxy information from the environment"""

    # urllib.request.getproxies() falls back on System
    # Registry and Config for proxies on Windows and macOS.
    # We don't want to propagate non-HTTP proxies into
    # our configuration such as 'TRAVIS_APT_PROXY'.
    #
    # Note that `getproxies()` already resolves the case of the environment
    # variables for us -- `HTTP_PROXY`, `http_proxy`, `HttP_PrOxY` and
    # friends all end up keyed by their lowercased scheme, with the
    # lowercase spelling of the variable taking precedence.
    proxy_info = getproxies()
    mounts: dict[str, str | None] = {}

    for scheme in ("http", "https", "all"):
        if proxy_info.get(scheme):
            hostname = proxy_info[scheme]
            mounts[f"{scheme}://"] = (
                hostname if "://" in hostname else f"http://{hostname}"
            )

    no_proxy_hosts = [host.strip() for host in proxy_info.get("no", "").split(",")]
    for hostname in no_proxy_hosts:
        # See https://curl.haxx.se/libcurl/c/CURLOPT_NOPROXY.html for details
        # on how names in `NO_PROXY` are handled.
        if hostname == "*":
            # If NO_PROXY=* is used or if "*" occurs as any one of the comma
            # separated hostnames, then we should just bypass any information
            # from HTTP_PROXY, HTTPS_PROXY, ALL_PROXY, and always ignore
            # proxies.
            return {}
        elif hostname:
            # NO_PROXY=.google.com is marked as "all://*.google.com",
            #   which disables "www.google.com" but not "google.com".
            # NO_PROXY=google.com is marked as "all://*google.com",
            #   which disables "www.google.com" and "google.com".
            #   (But not "wwwgoogle.com".)
            #
            # `get_no_proxy_key` handles domains (with optional wildcard and
            # port), IPv4/IPv6 addresses (with optional ports), IPv4/IPv6
            # networks in CIDR notation, "localhost", and full URL entries.
            # It returns `None` for entries that cannot be represented as a
            # valid proxy pattern, so that a single malformed NO_PROXY entry
            # cannot break proxy resolution for the whole client.
            key = get_no_proxy_key(hostname)
            if key is not None:
                mounts[key] = None

    return mounts


def get_no_proxy_key(hostname: str) -> str | None:
    """
    Convert a single comma-separated `NO_PROXY` entry into a proxy mount key,
    such as `"all://example.com"`, `"all://[::1]:8080"`, or
    `"all:///192.168.0.0/16"`.

    Returns `None` if the entry cannot be represented as a valid proxy
    pattern. Matching itself is case-insensitive, so hostnames are normalized
    to lowercase. See https://curl.haxx.se/libcurl/c/CURLOPT_NOPROXY.html.
    """
    # Entries that include a scheme are used as mount keys, with the
    # scheme/host normalized to lowercase for case-insensitive matching.
    if "://" in hostname:
        try:
            from ._urls import URL

            url = URL(hostname)
        except Exception:
            return None
        # Require a well-formed scheme plus a host; otherwise the entry
        # cannot be turned into a valid proxy pattern.
        if not url.scheme or not url.host:
            return None
        return str(url)

    # Split off an optional port, taking care to keep bracketed IPv6
    # literals (e.g. "[::1]:8080") intact.
    host, port = _split_no_proxy_host_and_port(hostname)
    if host is None:
        return None

    if "/" in host and not (is_ipv4_network(host) or is_ipv6_network(host)):
        # A slash only makes sense for a valid IP network in CIDR notation.
        # Reject malformed values such as "1.2.3.4/99" or "::1/129".
        return None

    if is_ipv4_network(host) or is_ipv6_network(host):
        # IP network in CIDR notation, e.g. "192.168.0.0/16" or
        # "2001:db8::/32". The network prefix is carried in the URL path.
        return f"all:///{host}"
    if is_ipv4_hostname(host):
        # Bare IPv4 address, with an optional port.
        suffix = f":{port}" if port is not None else ""
        return f"all://{host}{suffix}"
    if is_ipv6_hostname(host):
        # Bare IPv6 address. Bracket the literal, including any port,
        # e.g. "::1" -> "all://[::1]", "[::1]:8080" -> "all://[::1]:8080".
        suffix = f":{port}" if port is not None else ""
        return f"all://[{host}]{suffix}"
    if host.lower() == "localhost":
        suffix = f":{port}" if port is not None else ""
        return f"all://localhost{suffix}"

    # Otherwise treat the entry as a domain name. Matching is
    # case-insensitive, so normalize to lowercase.
    domain = host.lower()
    # Normalize any leading wildcard markers to either "*." (subdomains
    # only) or "*" (the domain and its subdomains).
    if domain.startswith("*"):
        subdomains_only = domain.lstrip("*").startswith(".")
        domain = domain.lstrip("*.").rstrip(".")
        domain = ("*." if subdomains_only else "*") + domain
    elif domain.startswith("."):
        # A leading dot (".example.com") matches subdomains only.
        domain = "*." + domain.lstrip(".")
    else:
        # A plain "example.com" matches the domain and its subdomains.
        domain = "*" + domain

    suffix = f":{port}" if port is not None else ""
    return f"all://{domain}{suffix}"


def _split_no_proxy_host_and_port(
    entry: str,
) -> tuple[str | None, int | None]:
    """
    Split a scheme-less NO_PROXY entry into a `(host, port)` pair.

    Bracketed IPv6 literals such as "[::1]:8080" are handled explicitly.
    Returns `(None, None)` if the entry (or its port) is malformed.
    """
    if entry.startswith("["):
        # Bracketed IPv6 literal, with an optional port.
        end = entry.find("]")
        if end == -1:
            return None, None
        host = entry[1:end]
        remainder = entry[end + 1 :]
        if remainder == "":
            port = None
        elif remainder.startswith(":"):
            port = _parse_no_proxy_port(remainder[1:])
            if port is None:
                return None, None
        else:
            return None, None
        if not is_ipv6_hostname(host):
            return None, None
        return host, port

    if entry.count(":") >= 2:
        # Unbracketed IPv6 literal. If a trailing port was given it is
        # ambiguous to parse, so only accept the entry when the whole
        # string is a valid IPv6 address on its own.
        if is_ipv6_hostname(entry):
            return entry, None
        return None, None

    host, separator, port_text = entry.rpartition(":")
    if not separator:
        return entry, None

    port = _parse_no_proxy_port(port_text)
    if port is None:
        return None, None
    return host, port


def _parse_no_proxy_port(port_text: str) -> int | None:
    if not port_text or not port_text.isdigit():
        return None
    port = int(port_text)
    if not 0 <= port <= 65535:
        return None
    return port


def to_bytes(value: str | bytes, encoding: str = "utf-8") -> bytes:
    return value.encode(encoding) if isinstance(value, str) else value


def to_str(value: str | bytes, encoding: str = "utf-8") -> str:
    return value if isinstance(value, str) else value.decode(encoding)


def to_bytes_or_str(value: str, match_type_of: typing.AnyStr) -> typing.AnyStr:
    return value if isinstance(match_type_of, str) else value.encode()


def unquote(value: str) -> str:
    return value[1:-1] if value[0] == value[-1] == '"' else value


def peek_filelike_length(stream: typing.Any) -> int | None:
    """
    Given a file-like stream object, return its length in number of bytes
    without reading it into memory.
    """
    try:
        # Is it an actual file?
        fd = stream.fileno()
        # Yup, seems to be an actual file.
        length = os.fstat(fd).st_size
    except (AttributeError, OSError):
        # No... Maybe it's something that supports random access, like `io.BytesIO`?
        try:
            # Assuming so, go to end of stream to figure out its length,
            # then put it back in place.
            offset = stream.tell()
            length = stream.seek(0, os.SEEK_END)
            stream.seek(offset)
        except (AttributeError, OSError):
            # Not even that? Sorry, we're doomed...
            return None

    return length


class URLPattern:
    """
    A utility class currently used for making lookups against proxy keys...

    # Wildcard matching...
    >>> pattern = URLPattern("all://")
    >>> pattern.matches(httpx.URL("http://example.com"))
    True

    # Witch scheme matching...
    >>> pattern = URLPattern("https://")
    >>> pattern.matches(httpx.URL("https://example.com"))
    True
    >>> pattern.matches(httpx.URL("http://example.com"))
    False

    # With domain matching...
    >>> pattern = URLPattern("https://example.com")
    >>> pattern.matches(httpx.URL("https://example.com"))
    True
    >>> pattern.matches(httpx.URL("http://example.com"))
    False
    >>> pattern.matches(httpx.URL("https://other.com"))
    False

    # Wildcard scheme, with domain matching...
    >>> pattern = URLPattern("all://example.com")
    >>> pattern.matches(httpx.URL("https://example.com"))
    True
    >>> pattern.matches(httpx.URL("http://example.com"))
    True
    >>> pattern.matches(httpx.URL("https://other.com"))
    False

    # With port matching...
    >>> pattern = URLPattern("https://example.com:1234")
    >>> pattern.matches(httpx.URL("https://example.com:1234"))
    True
    >>> pattern.matches(httpx.URL("https://example.com"))
    False
    """

    def __init__(self, pattern: str) -> None:
        from ._urls import URL

        if pattern and ":" not in pattern:
            raise ValueError(
                f"Proxy keys should use proper URL forms rather "
                f"than plain scheme strings. "
                f'Instead of "{pattern}", use "{pattern}://"'
            )

        url = URL(pattern)
        self.pattern = pattern
        self.scheme = "" if url.scheme == "all" else url.scheme
        self.host = "" if url.host == "*" else url.host
        self.port = url.port
        # A NO_PROXY entry in CIDR notation (e.g. "all:///192.168.0.0/16" or
        # "all:///2001:db8::/32") keeps its network prefix in the URL path.
        self.network: (
            typing.Union[ipaddress.IPv4Network, ipaddress.IPv6Network] | None
        ) = _parse_ip_network(url.path)
        if not url.host or url.host == "*":
            self.host_regex: typing.Pattern[str] | None = None
        elif url.host.startswith("*."):
            # *.example.com should match "www.example.com", but not "example.com"
            domain = re.escape(url.host[2:])
            self.host_regex = re.compile(f"^.+\\.{domain}$")
        elif url.host.startswith("*"):
            # *example.com should match "www.example.com" and "example.com"
            domain = re.escape(url.host[1:])
            self.host_regex = re.compile(f"^(.+\\.)?{domain}$")
        else:
            # example.com should match "example.com" but not "www.example.com"
            domain = re.escape(url.host)
            self.host_regex = re.compile(f"^{domain}$")

    def matches(self, other: URL) -> bool:
        if self.scheme and self.scheme != other.scheme:
            return False
        if self.network is not None:
            # Patterns describing an IP network match addresses inside that
            # network only. Hostname-based matching does not apply.
            other_address = _parse_ip_address(other.host)
            if other_address is None or other_address not in self.network:
                return False
        elif (
            self.host
            and self.host_regex is not None
            and not self.host_regex.match(other.host)
        ):
            return False
        if self.port is not None and self.port != other.port:
            return False
        return True

    @property
    def priority(self) -> tuple[int, int, int]:
        """
        The priority allows URLPattern instances to be sortable, so that
        we can match from most specific to least specific.
        """
        # URLs with a port should take priority over URLs without a port.
        port_priority = 0 if self.port is not None else 1
        # Longer hostnames should match first. IP networks get more specific
        # as their prefix length grows.
        if self.network is not None:
            host_priority = -self.network.prefixlen
        else:
            host_priority = -len(self.host)
        # Longer schemes should match first.
        scheme_priority = -len(self.scheme)
        return (port_priority, host_priority, scheme_priority)

    def __hash__(self) -> int:
        return hash(self.pattern)

    def __lt__(self, other: URLPattern) -> bool:
        return self.priority < other.priority

    def __eq__(self, other: typing.Any) -> bool:
        return isinstance(other, URLPattern) and self.pattern == other.pattern


def is_ipv4_hostname(hostname: str) -> bool:
    try:
        ipaddress.IPv4Address(hostname.split("/")[0])
    except Exception:
        return False
    return True


def is_ipv6_hostname(hostname: str) -> bool:
    try:
        ipaddress.IPv6Address(hostname.split("/")[0])
    except Exception:
        return False
    return True


def is_ipv4_network(value: str) -> bool:
    if "/" not in value:
        return False
    try:
        ipaddress.IPv4Network(value, strict=False)
    except Exception:
        return False
    return True


def is_ipv6_network(value: str) -> bool:
    if "/" not in value:
        return False
    try:
        ipaddress.IPv6Network(value, strict=False)
    except Exception:
        return False
    return True


def _parse_ip_address(
    value: str,
) -> typing.Union[ipaddress.IPv4Address, ipaddress.IPv6Address] | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _parse_ip_network(
    path: str,
) -> typing.Union[ipaddress.IPv4Network, ipaddress.IPv6Network] | None:
    # The network prefix of a CIDR NO_PROXY entry ends up in the URL path,
    # with a leading "/" (e.g. "/192.168.0.0/16" for
    # "all:///192.168.0.0/16").
    if not path.startswith("/") or "/" not in path[1:]:
        return None
    value = path[1:]
    try:
        return ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None
