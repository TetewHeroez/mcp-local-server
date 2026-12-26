"""Local, one-time Mendeley Authorization Code login. Run from the project environment."""

import asyncio
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

# Running this file directly places scripts/, rather than the project root, on sys.path.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.mendeley_client import MendeleyClient, MendeleyError

_TIMEOUT = 180


class _CallbackServer(HTTPServer):
    def handle_error(self, request, client_address):
        # Suppress default tracebacks for malformed or disconnected browser requests.
        pass


def _callback(uri: str) -> tuple[int, str]:
    try:
        parts = urlsplit(uri)
        if (
            parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost"}
            or parts.username is not None or not parts.port or parts.query or parts.fragment
            or not parts.path.startswith("/") or "\\" in uri
        ):
            raise ValueError
        return parts.port, parts.path
    except ValueError:
        raise MendeleyError(
            "MENDELEY_REDIRECT_URI must be an HTTP callback on 127.0.0.1 or localhost with a port and path."
        ) from None


def _wait_for_code(client: MendeleyClient) -> str:
    port, path = _callback(client.redirect_uri)
    state = secrets.token_urlsafe(32)
    code = None
    denied = False

    class Callback(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            # Default logging would include the full query with the temporary code.
            pass

        def do_GET(self):
            nonlocal code, denied
            try:
                request = urlsplit(self.path)
                if request.path != path:
                    self.send_error(404)
                    return
                values = parse_qs(request.query, max_num_fields=12)
                states = values.get("state", [])
                codes = values.get("code", [])
                if len(states) != 1 or not secrets.compare_digest(state, states[0]):
                    raise ValueError
                if "error" in values:
                    denied = True
                    self.send_error(403, "Authorization declined.")
                    return
                if len(codes) != 1:
                    raise ValueError
                code = codes[0]
            except (ValueError, TypeError):
                self.send_error(400, "Invalid OAuth callback.")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Authorization received. Close this tab and check the terminal.")

    # Always bind IPv4 loopback even if the OS resolves localhost differently.
    with _CallbackServer(("127.0.0.1", port), Callback) as server:
        if not webbrowser.open(client.authorization_url(state)):
            raise MendeleyError("Could not open the login browser. Check the default browser and retry.")
        deadline = time.monotonic() + _TIMEOUT
        while code is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MendeleyError("Mendeley login timed out. Please retry.")
            server.timeout = remaining
            server.handle_request()
            if denied:
                raise MendeleyError("Mendeley authorization declined. Please retry.")
    return code


def main() -> int:
    try:
        client = MendeleyClient()
        print("Authorize access to your Mendeley library in the browser.")
        code = _wait_for_code(client)
        asyncio.run(client.authorize(code))
    except MendeleyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, OSError, webbrowser.Error):
        print("Login interrupted. Check local callback and browser settings.", file=sys.stderr)
        return 1
    print("Mendeley authorization saved successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
