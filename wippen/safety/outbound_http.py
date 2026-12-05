"""Parse one HTTP/1 proxy request and fix its upstream authority."""

from dataclasses import dataclass
from hmac import compare_digest
import re
from urllib.parse import urlsplit

from .outbound_policy import Destination, numeric_address

_TOKEN = re.compile(rb"[!#$%&'*+\-.^_\x60|~0-9A-Za-z]+")
_PORT = re.compile(r"[0-9]{1,5}")
_HOP_HEADERS = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"proxy-connection", b"te", b"trailer", b"transfer-encoding", b"upgrade",
}


class InvalidRequest(ValueError):
    """An ambiguous or unsupported proxy request."""


class ProxyAuthorizationRequired(InvalidRequest):
    """A client must supply the credential for this invocation."""


def _authority(value: str, *, default: int | None) -> Destination:
    if not value.isascii() or any(character in value for character in "@/%?#\\"):
        raise InvalidRequest
    if value.startswith("["):
        host, end, remainder = value[1:].partition("]")
        if not end or (remainder and not remainder.startswith(":")) or ":" not in host:
            raise InvalidRequest
        numeric_address(host)
        port = remainder[1:] if remainder else None
    else:
        host, separator, suffix = value.partition(":")
        if not separator:
            port = None
        else:
            port = suffix
    if port is None:
        if default is None:
            raise InvalidRequest
        return Destination(host, default)
    if not _PORT.fullmatch(port):
        raise InvalidRequest
    return Destination(host, int(port))


@dataclass(frozen=True)
class ProxyRequest:
    destination: Destination
    forward: bytes | None
    content_length: int


def parse_request(head: bytes, authorization: bytes | None = None) -> ProxyRequest:
    lines = head[:-4].split(b"\r\n")
    method, target, version = lines[0].split(b" ")
    if not _TOKEN.fullmatch(method) or version not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise InvalidRequest
    if not target or any(octet < 33 or octet > 126 for octet in target) or b"\\" in target:
        raise InvalidRequest
    target = target.decode("ascii")
    is_tunnel = method == b"CONNECT"
    if is_tunnel:
        destination = _authority(target, default=None)
    else:
        url = urlsplit(target)
        if url.scheme != "http" or "#" in target or not url.netloc:
            raise InvalidRequest
        destination = _authority(url.netloc, default=80)
        origin = (url.path or "/") + (f"?{url.query}" if "?" in target else "")
        if origin.startswith("//"):
            raise InvalidRequest
    headers: list[tuple[bytes, bytes]] = []
    for line in lines[1:]:
        name, separator, value = line.partition(b":")
        if not separator or not _TOKEN.fullmatch(name):
            raise InvalidRequest
        if any((byte < 32 and byte != 9) or byte == 127 for byte in value):
            raise InvalidRequest
        headers.append((name.lower(), value.strip(b" \t")))
    if authorization is not None:
        credentials = [value for name, value in headers if name == b"proxy-authorization"]
        if len(credentials) != 1 or not compare_digest(credentials[0], authorization):
            raise ProxyAuthorizationRequired
    host = [value for name, value in headers if name == b"host"]
    default = destination.port if is_tunnel else 80
    if len(host) != 1 or _authority(host[0].decode("ascii"), default=default) != destination:
        raise InvalidRequest
    if any(name in (b"transfer-encoding", b"upgrade", b"expect") for name, _ in headers):
        raise InvalidRequest
    sizes = [value for name, value in headers if name == b"content-length"]
    if len(sizes) > 1 or (sizes and not re.fullmatch(rb"[0-9]{1,19}", sizes[0])):
        raise InvalidRequest
    size = int(sizes[0]) if sizes else 0
    if is_tunnel:
        if size:
            raise InvalidRequest
        return ProxyRequest(destination, None, 0)

    remove = _HOP_HEADERS | {
        item.strip().lower() for name, value in headers if name == b"connection" for item in value.split(b",")
    }
    if remove.intersection((b"host", b"content-length")):
        raise InvalidRequest
    host_text = f"[{destination.host}]" if ":" in destination.host else destination.host
    if destination.port != 80:
        host_text = f"{host_text}:{destination.port}"
    forward = [method + b" " + origin.encode("ascii") + b" HTTP/1.1",
               b"Host: " + host_text.encode("ascii"), b"Connection: close"]
    forward.extend(name + b": " + value for name, value in headers if name not in remove and name != b"host")
    return ProxyRequest(destination, b"\r\n".join(forward) + b"\r\n\r\n", size)
