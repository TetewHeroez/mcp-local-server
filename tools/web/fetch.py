import asyncio
import hashlib
import ipaddress
import socket
import ssl
from contextlib import asynccontextmanager
from email.message import Message
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import h11
from fastmcp import FastMCP

from tools.shared.safe_io import atomic_output, check_output, checked_path

_FETCH_LIMIT = 5 * 1024 * 1024
_REDIRECTS = {301, 302, 303, 307, 308}
_TEXT_CHARSETS = {
    "utf-8", "utf8", "utf-16", "utf-16le", "utf-16be", "iso-8859-1", "windows-1252", "ascii",
}


class _VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hidden: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _limit(value: int, maximum: int, name: str) -> None:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}.")


def _public_address(address: str) -> str:
    ip = ipaddress.ip_address(address)
    if (
        not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        or ip.is_loopback or ip.is_link_local or ip.is_private
        or isinstance(ip, ipaddress.IPv6Address) and (
            ip.ipv4_mapped or ip.scope_id or ip.is_site_local or ip.sixtofour or ip.teredo
        )
    ):
        raise PermissionError("Only public unicast IP addresses are allowed.")
    return str(ip)


async def _resolve(url: str) -> tuple[str, int, list[str]]:
    if len(url) > 8192 or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("Invalid URL.")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise ValueError("Only HTTP(S) URLs without credentials are allowed.")
    host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    if (
        not host or "%" in host or host.endswith((".localhost", ".local"))
        or host in {"localhost", "local"}
    ):
        raise PermissionError("Local and scoped hostnames are denied.")
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    if not port:
        raise ValueError("Invalid port.")
    try:
        _public_address(host)
    except ValueError:
        pass  # DNS name, including legacy numeric spellings handled by getaddrinfo.
    records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(_public_address(record[4][0]) for record in records))
    if not addresses:
        raise ValueError("Host has no public addresses.")
    return host, port, addresses


async def _events(reader: asyncio.StreamReader, connection: h11.Connection):
    while True:
        event = connection.next_event()
        if event is h11.NEED_DATA:
            connection.receive_data(await reader.read(65536))
        elif isinstance(event, h11.InformationalResponse):
            if event.status_code == 101:
                raise ValueError("Protocol upgrades are denied.")
        elif isinstance(event, h11.EndOfMessage):
            return
        elif isinstance(event, (h11.Response, h11.Data)):
            yield event
        else:
            raise ValueError("Unexpected HTTP response.")


@asynccontextmanager
async def _get(
    url: str, *, accept: str | None = None, method: str = "GET",
    body: bytes = b"", headers: dict[str, str] | None = None,
):
    host, port, addresses = await _resolve(url)
    parts = urlsplit(url)
    tls = parts.scheme == "https"
    authority = f"[{host}]" if ":" in host else host
    if parts.port is not None:
        authority += f":{port}"
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        path += "?" + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    # Connect only to a validated numeric address. Keep the original name for TLS and Host.
    tls_context = await asyncio.to_thread(ssl.create_default_context) if tls else None
    for address in addresses:
        try:
            reader, writer = await asyncio.open_connection(
                address, port, ssl=tls_context,
                server_hostname=host if tls else None,
            )
            break
        except OSError:
            if address == addresses[-1]:
                raise
    try:
        connection = h11.Connection(h11.CLIENT, max_incomplete_event_size=65536)
        request_headers = [
            ("Host", authority), ("User-Agent", "MCP-Citation/1.0" if accept else "HTTP-Client/1.0"),
            ("Accept-Encoding", "identity"), ("Connection", "close"),
        ]
        if accept:
            request_headers.append(("Accept", accept))
        if headers:
            request_headers.extend(headers.items())
        if body:
            request_headers.append(("Content-Length", str(len(body))))
        request = h11.Request(method=method, target=path, headers=request_headers)
        writer.write(connection.send(request))
        if body:
            writer.write(connection.send(h11.Data(data=body)))
        writer.write(connection.send(h11.EndOfMessage()))
        await writer.drain()
        events = _events(reader, connection)
        response = await anext(events)
        if not isinstance(response, h11.Response):
            raise ValueError("Missing HTTP response headers.")
        response_headers = Message()
        for key, value in response.headers:
            response_headers[key.decode("ascii")] = value.decode("latin-1")
        yield response.status_code, response_headers, events
    finally:
        writer.close()


@asynccontextmanager
async def _response(url: str, *, accept: str | None = None):
    current = url
    redirects = []
    for hop in range(6):
        async with _get(current, accept=accept) as (status, headers, events):
            if status in _REDIRECTS:
                if hop == 5 or not headers.get("location"):
                    raise ValueError("Too many redirects or missing Location.")
                current = urljoin(current, headers["location"])
                redirects.append(current)
                continue
            length = headers.get("content-length")
            metadata = {
                "url": url,
                "final_url": current,
                "status_code": status,
                "content_type": headers.get_content_type() if "content-type" in headers else "application/octet-stream",
                "content_length": int(length) if length is not None else None,
                "redirects": redirects,
            }
            yield metadata, headers, events
            return


async def _chunks(events, length: int | None, limit: int):
    if length is not None and length > limit:
        raise ValueError("Response exceeds the byte limit.")
    size = 0
    async for event in events:
        size += len(event.data)
        if size > limit:
            raise ValueError("Response exceeds the byte limit.")
        yield event.data


async def fetch_metadata(url: str, accept: str) -> bytes:
    """Read a bounded API response using the same DNS and redirect checks as fetch_url."""
    async with _response(url, accept=accept) as (metadata, headers, events):
        if metadata["status_code"] != 200:
            raise ValueError(f"Citation service returned HTTP {metadata['status_code']}.")
        if headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("Unsupported citation response encoding.")
        body = bytearray()
        async for chunk in _chunks(events, metadata["content_length"], _FETCH_LIMIT):
            body.extend(chunk)
        return bytes(body)


async def fetch_url(
    url: str,
    extract_text: bool = True,
    max_chars: int = 20000,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    _limit(max_chars, 50000, "max_chars")
    _limit(timeout_seconds, 60, "timeout_seconds")
    async with asyncio.timeout(timeout_seconds):
        async with _response(url) as (metadata, headers, events):
            mime = metadata["content_type"]
            textual = mime.startswith("text/") or mime.endswith(("+json", "+xml")) or mime in {
                "application/json", "application/xml", "application/markdown",
            }
            if not textual or headers.get("content-encoding", "identity").lower() != "identity":
                return {
                    **metadata, "truncated": False, "content": None,
                    "message": "Use download_file for binary or encoded content.",
                }
            body = bytearray()
            async for chunk in _chunks(events, metadata["content_length"], _FETCH_LIMIT):
                body.extend(chunk)
    charset = headers.get_content_charset() or "utf-8"
    # A remote charset must not select an arbitrary Python transformation codec.
    if charset not in _TEXT_CHARSETS:
        charset = "utf-8"
    try:
        text = body.decode(charset, errors="replace")
    except (LookupError, UnicodeError):
        text = body.decode("utf-8", errors="replace")
    if extract_text and mime == "text/html":
        parser = _VisibleText()
        parser.feed(text)
        parser.close()
        text = " ".join(" ".join(parser.parts).split())
    return {**metadata, "content": text[:max_chars], "truncated": len(text) > max_chars}


async def download_file(
    url: str,
    dest_path: str,
    confirm: bool = False,
    overwrite: bool = False,
    max_bytes: int = 20971520,
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    _limit(max_bytes, 50 * 1024 * 1024, "max_bytes")
    _limit(timeout_seconds, 60, "timeout_seconds")
    if not isinstance(confirm, bool) or not isinstance(overwrite, bool):
        raise ValueError("confirm and overwrite must be booleans.")
    target = checked_path(dest_path, writable=True)
    check_output(target, overwrite)
    preview = {
        "confirmed": confirm, "downloaded": False, "url": url,
        "dest_path": str(target), "overwrite": overwrite, "max_bytes": max_bytes,
    }
    async with asyncio.timeout(timeout_seconds):
        if not confirm:
            await _resolve(url)
            return preview
        async with _response(url) as (metadata, _, events):
            if not 200 <= metadata["status_code"] < 300:
                raise ValueError(f"Download failed with HTTP status {metadata['status_code']}.")
            digest = hashlib.sha256()
            size = 0
            with atomic_output(target, overwrite) as temp:
                with temp.open("wb") as output:
                    async for chunk in _chunks(events, metadata["content_length"], max_bytes):
                        size += len(chunk)
                        output.write(chunk)
                        digest.update(chunk)
    return {
        **preview, **metadata, "downloaded": True, "size_bytes": size, "sha256": digest.hexdigest(),
    }


def register_web_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_EXTERNAL, WRITE_DESTRUCTIVE_EXTERNAL

    mcp.tool(
        description="Read bounded text or metadata from a public HTTP(S) URL via GET",
        annotations=READ_ONLY_EXTERNAL,
    )(fetch_url)
    mcp.tool(
        description="Preview or confirm a bounded public HTTP(S) download with SHA-256",
        annotations=WRITE_DESTRUCTIVE_EXTERNAL,
    )(download_file)
