"""Authenticated, bounded access to Mendeley. OAuth secrets never enter MCP arguments."""

import asyncio
import base64
import json as jsonlib
import math
import os
import re
import tempfile
import time
from email.message import Message
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import config
from security import ensure_writable
from tools.shared.safe_io import is_link
from tools.web.fetch import _chunks, _get

_API = "https://api.mendeley.com"
_LOGIN = "Set MENDELEY_CLIENT_ID and MENDELEY_CLIENT_SECRET, then run python scripts/mendeley_auth.py."
_MEDIA = {
    kind: f"application/vnd.mendeley-{kind}.1+json"
    for kind in ("folder", "document", "annotation")
}
_REFRESH_LOCK = asyncio.Lock()
_MAX_PAGES = 10
_MAX_BODY = 16 * 1024 * 1024


class MendeleyError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _token_path() -> Path:
    """The OAuth file is private server state, never an MCP file argument."""
    try:
        path = config.mendeley_token_path()
        if (
            path.name.lower().startswith(".env") or path == config.SETTINGS_FILE
            or any(is_link(p) for p in (path, *path.parents))
        ):
            raise PermissionError
        ensure_writable(path)
    except (OSError, ValueError, RuntimeError):
        raise MendeleyError("Invalid or read-only MENDELEY_TOKEN_PATH.") from None
    return path


def _load_tokens() -> dict:
    try:
        data = jsonlib.loads(_token_path().read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(
            isinstance(data.get(field), str) and data[field].strip() for field in ("access_token", "refresh_token")
        ):
            raise ValueError
        data["expires_at"] = float(data.get("expires_at", 0))
        if not math.isfinite(data["expires_at"]):
            raise ValueError
        return data
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        raise MendeleyError(f"Mendeley authorization is missing or invalid. {_LOGIN}") from None


def _save_tokens(data: dict) -> None:
    try:
        target = _token_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=target.parent, prefix=".mendeley_token_", suffix=".json")
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                jsonlib.dump(data, stream)
            if _token_path() != target or is_link(temporary):
                raise PermissionError
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError:
        raise MendeleyError("Unable to save Mendeley authorization. Check MENDELEY_TOKEN_PATH.") from None


async def _send(method: str, url: str, headers: dict[str, str], body: bytes) -> tuple[int, Message, object]:
    """Use one pinned HTTPS hop. Never relay raw response errors or request details."""
    try:
        async with asyncio.timeout(20):
            async with _get(url, method=method, headers=headers, body=body) as (status, response, events):
                if not 200 <= status < 300:
                    return status, response, None
                length = response.get("content-length")
                data = bytearray()
                async for part in _chunks(events, int(length) if length else None, _MAX_BODY):
                    data.extend(part)
                return status, response, jsonlib.loads(data) if data else None
    except TimeoutError:
        raise MendeleyError("Mendeley request timed out.") from None
    except Exception:
        raise MendeleyError("Mendeley connection failed or returned an invalid response.") from None


def _raise_status(status: int, headers: Message) -> None:
    if status == 429:
        delay = headers.get("retry-after", "")
        wait = f" Retry after {int(delay)} seconds." if re.fullmatch(r"[0-9]{1,8}", delay) else " Retry later."
        raise MendeleyError("Mendeley rate limit exceeded (HTTP 429)." + wait, status)
    if not 200 <= status < 300:
        hint = f" {_LOGIN}" if status in (400, 401) else ""
        raise MendeleyError(f"Mendeley request failed (HTTP {status}).{hint}", status)


def _next_url(url: str, headers: Message) -> str | None:
    # Only continue the exact collection. Never send a bearer token to another origin.
    for link in headers.get_all("link", []):
        for match in re.finditer(r"<([^>]+)>\s*;([^,]*)", link):
            if re.search(r'\brel\s*=\s*"?next\b', match[2], re.I):
                target = urlsplit(urljoin(url, match[1]))
                if (
                    target.scheme != "https" or target.netloc != urlsplit(_API).netloc
                    or target.path != urlsplit(url).path or target.fragment
                ):
                    raise MendeleyError("Refused an unexpected Mendeley pagination link.")
                params = dict(parse_qsl(target.query, keep_blank_values=True))
                return _API + target.path + "?" + urlencode({**params, "limit": 500})
    return None


class MendeleyClient:
    """Short-lived client for a single MCP invocation, with shared on-disk authorization."""

    def __init__(self) -> None:
        self.client_id, self._secret = config.mendeley_credentials()
        self.redirect_uri = os.getenv("MENDELEY_REDIRECT_URI", "").strip() or "http://127.0.0.1:8585/callback"
        if not self.client_id or not self._secret:
            raise MendeleyError(_LOGIN)

    def authorization_url(self, state: str) -> str:
        return _API + "/oauth/authorize?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect_uri,
            "response_type": "code", "scope": "all", "state": state,
        })

    async def _exchange(self, grant: str, value: str) -> str:
        basic = base64.b64encode(f"{self.client_id}:{self._secret}".encode()).decode("ascii")
        form = {
            "grant_type": grant, "redirect_uri": self.redirect_uri,
            "code" if grant == "authorization_code" else "refresh_token": value,
        }
        status, headers, data = await _send("POST", _API + "/oauth/token", {
            "Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }, urlencode(form).encode("ascii"))
        _raise_status(status, headers)
        try:
            access = data["access_token"]
            refresh = data.get("refresh_token") or (value if grant == "refresh_token" else None)
            lifetime = int(data["expires_in"])
            if not all(isinstance(item, str) and item.strip() for item in (access, refresh)) or lifetime < 1:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise MendeleyError(f"Invalid Mendeley authorization response. {_LOGIN}") from None
        _save_tokens({
            "access_token": access, "refresh_token": refresh,
            "expires_at": time.time() + lifetime, "token_type": "Bearer",
        })
        return access

    async def authorize(self, code: str) -> None:
        await self._exchange("authorization_code", code)

    async def _access(self, rejected: str | None = None) -> str:
        # Refresh tokens rotate. Re-read within the lock in case another invocation refreshed first.
        async with _REFRESH_LOCK:
            tokens = _load_tokens()
            if tokens["expires_at"] - time.time() < 60 or tokens["access_token"] == rejected:
                return await self._exchange("refresh_token", tokens["refresh_token"])
            return tokens["access_token"]

    async def _request(
        self, method: str, url: str, media: str, payload: dict | None = None,
    ) -> tuple[object, Message]:
        headers = {"Accept": _MEDIA[media]}
        body = b""
        if payload is not None:
            headers["Content-Type"] = _MEDIA[media]
            body = jsonlib.dumps(payload, allow_nan=False).encode()
        access = await self._access()
        for attempt in range(2):
            headers["Authorization"] = "Bearer " + access
            status, response, data = await _send(method, url, headers, body)
            if status == 401 and not attempt:
                access = await self._access(rejected=access)
                continue
            break
        _raise_status(status, response)
        return data, response

    @staticmethod
    def _url(path: str, params: dict | None) -> str:
        if not path.startswith("/") or any(c in path for c in "?#\\") or ".." in path.split("/"):
            raise ValueError("Invalid Mendeley API path.")
        return _API + path + ("?" + urlencode(params) if params else "")

    async def request(
        self, method: str, path: str, *, params: dict | None = None,
        json: dict | None = None, media: str = "document",
    ) -> dict | None:
        data, _ = await self._request(method, self._url(path, params), media, json)
        if data is not None and not isinstance(data, dict):
            raise MendeleyError("Expected a Mendeley object.")
        return data

    async def pages(self, path: str, *, params: dict | None = None, media: str = "document") -> list[dict]:
        url = self._url(path, {**(params or {}), "limit": 500})
        rows = []
        for _ in range(_MAX_PAGES):
            page, headers = await self._request("GET", url, media)
            if path == "/catalog" and isinstance(page, dict):
                page = [page]
            if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
                raise MendeleyError("Expected a Mendeley collection.")
            rows.extend(page)
            url = _next_url(url, headers)
            if not url:
                return rows
        raise MendeleyError("Mendeley exceeded the 10-page limit. Narrow the library selection.")
