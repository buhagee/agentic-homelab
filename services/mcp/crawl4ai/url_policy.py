"""Input policy for URLs handed to the Crawl4AI browser service."""

from ipaddress import ip_address
from urllib.parse import urlsplit


class URLPolicyError(ValueError):
    """Raised when a caller supplies a URL outside the public-web contract."""


def validate_public_http_url(url: str) -> str:
    """Return an unmodified, unambiguous public HTTP(S) URL.

    Hostname destinations are enforced by the browser network namespace so the
    same policy covers DNS rebinding, redirects, and browser subresources.
    """
    if not isinstance(url, str) or not url:
        raise URLPolicyError("URL must be a non-empty string")
    if url != url.strip() or any(ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        raise URLPolicyError("URL must not contain whitespace or control characters")
    if "\\" in url:
        raise URLPolicyError("URL must not contain backslashes")

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise URLPolicyError("URL is malformed") from exc

    if parsed.scheme.lower() not in {"http", "https"}:
        raise URLPolicyError("URL scheme must be http or https")
    if not parsed.netloc or parsed.hostname is None:
        raise URLPolicyError("URL must include a hostname")
    if parsed.username is not None or parsed.password is not None:
        raise URLPolicyError("URL must not include credentials")
    if port is not None and not 1 <= port <= 65535:
        raise URLPolicyError("URL port is invalid")

    hostname = parsed.hostname
    if "%" in hostname:
        raise URLPolicyError("URL hostname must not contain an IPv6 zone identifier")
    try:
        literal_address = ip_address(hostname.rstrip("."))
    except ValueError:
        literal_address = None
    if literal_address is not None and not literal_address.is_global:
        raise URLPolicyError("URL address must be globally routable")

    return url
