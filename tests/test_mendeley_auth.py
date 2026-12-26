import asyncio
import json
import os
import tempfile
import time
import unittest
from contextlib import asynccontextmanager, contextmanager
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import h11

from scripts import mendeley_auth as auth
from tools import mendeley_client as client


class MendeleyClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.tokens = directory / ".mendeley_tokens.json"
        self.enterContext(patch.dict(os.environ, {
            "MENDELEY_CLIENT_ID": "test-id", "MENDELEY_CLIENT_SECRET": "test-app-secret",
            "MENDELEY_TOKEN_PATH": str(self.tokens),
            "MENDELEY_REDIRECT_URI": "http://127.0.0.1:8585/callback",
        }))
        self.enterContext(patch("config.get_read_only_dirs", return_value=[]))
        self.mock_get = self.enterContext(patch.object(client, "_get"))
        self.api = client.MendeleyClient()
        self.saved = {
            "access_token": "test-bearer", "refresh_token": "test-refresh",
            "expires_at": time.time() + 3600, "token_type": "Bearer",
        }
        self.tokens.write_text(json.dumps(self.saved), encoding="utf-8")
        self.fresh = {
            "access_token": "test-new-bearer", "refresh_token": "test-rotated", "expires_in": 3600,
        }

    def responses(self, *responses):
        @asynccontextmanager
        async def respond(status, body, **headers):
            async def events():
                yield h11.Data(data=json.dumps(body).encode())

            message = Message()
            for name, value in headers.items():
                message[name] = value
            yield status, message, events()

        self.mock_get.side_effect = [respond(*args) for args in responses]

    def assert_sanitized(self, error):
        for value in ("test-app-secret", "test-bearer", "test-refresh", "test-new-bearer", "test-rotated"):
            self.assertNotIn(value, str(error))

    async def test_missing_login_points_to_local_script_without_http(self):
        with patch.dict(os.environ, MENDELEY_CLIENT_SECRET=""):
            with self.assertRaisesRegex(client.MendeleyError, "python scripts/mendeley_auth.py"):
                client.MendeleyClient()
        self.tokens.unlink()
        with self.assertRaisesRegex(client.MendeleyError, "python scripts/mendeley_auth.py"):
            await self.api.pages("/documents")
        self.mock_get.assert_not_called()

    async def test_code_exchange_and_atomic_rollback(self):
        original = self.tokens.read_bytes()
        self.responses((200, self.fresh), (200, self.fresh))
        with patch("os.replace", side_effect=OSError("test-app-secret")):
            with self.assertRaises(client.MendeleyError) as caught:
                await self.api.authorize("private-code")
            self.assert_sanitized(caught.exception)
            self.assertEqual(self.tokens.read_bytes(), original)
            self.assertEqual(list(self.tokens.parent.iterdir()), [self.tokens])
        await self.api.authorize("private-code")
        call = self.mock_get.call_args
        self.assertTrue(call.args[0].endswith("/oauth/token"))
        self.assertTrue(call.kwargs["headers"]["Authorization"].startswith("Basic "))
        self.assertEqual(parse_qs(call.kwargs["body"].decode()), {
            "grant_type": ["authorization_code"], "code": ["private-code"], "redirect_uri": [self.api.redirect_uri],
        })
        stored = json.loads(self.tokens.read_bytes())
        self.assertEqual(set(stored), {"access_token", "refresh_token", "expires_at", "token_type"})
        self.assertGreater(stored["expires_at"], time.time())

    async def test_token_write_failure_removes_temporary_file(self):
        original = self.tokens.read_bytes()
        self.responses((200, self.fresh))
        open_file = os.fdopen

        @contextmanager
        def fail_on_close(*args, **kwargs):
            with open_file(*args, **kwargs) as stream:
                yield stream
            raise OSError("test-bearer")

        with patch.object(client.os, "fdopen", side_effect=fail_on_close):
            with self.assertRaises(client.MendeleyError) as caught:
                await self.api.authorize("private-code")
            self.assert_sanitized(caught.exception)
        self.assertEqual(self.tokens.read_bytes(), original)
        self.assertEqual(list(self.tokens.parent.iterdir()), [self.tokens])

    async def test_expiry_refreshes_before_request_and_reuses_new_grant(self):
        self.saved["expires_at"] = time.time() + 20
        self.tokens.write_text(json.dumps(self.saved), encoding="utf-8")
        self.responses((200, self.fresh), (200, []), (200, []))
        await asyncio.gather(self.api.pages("/documents"), client.MendeleyClient().pages("/documents"))
        exchange, first, second = self.mock_get.call_args_list
        self.assertEqual(parse_qs(exchange.kwargs["body"].decode())["grant_type"], ["refresh_token"])
        for call in (first, second):
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer test-new-bearer")
        self.assertEqual(json.loads(self.tokens.read_bytes())["refresh_token"], "test-rotated")

    async def test_unauthorized_retries_once_and_does_not_echo_error(self):
        problem = {"error": "test-bearer test-refresh test-app-secret"}
        self.responses((401, problem), (200, self.fresh), (401, problem))
        with self.assertRaises(client.MendeleyError) as caught:
            await self.api.request("GET", "/documents/one")
        self.assertEqual(caught.exception.status_code, 401)
        self.assert_sanitized(caught.exception)
        self.assertEqual(self.mock_get.call_count, 3)
        self.assertTrue(self.mock_get.call_args_list[1].args[0].endswith("/oauth/token"))
        self.assertEqual(self.mock_get.call_args.kwargs["headers"]["Authorization"], "Bearer test-new-bearer")

    async def test_rate_limit_and_transport_failures_hide_credentials(self):
        self.responses((429, {"error": "test-refresh"}))
        # Simulate a provider error carrying a secret in the body.
        with self.assertRaisesRegex(client.MendeleyError, "429") as caught:
            await self.api.request("GET", "/folders", media="folder")
        self.assert_sanitized(caught.exception)
        self.mock_get.side_effect = OSError("test-bearer test-refresh test-app-secret")
        with self.assertRaises(client.MendeleyError) as caught:
            await self.api.pages("/documents")
        self.assert_sanitized(caught.exception)

    async def test_folder_pagination_and_media_types(self):
        first, last = Message(), Message()
        first["Link"] = '</folders?marker=2&limit=3>; rel="next"'
        with patch.object(client, "_send", side_effect=[
            (200, first, [{"id": "first"}]), (200, last, [{"id": "last"}]),
            (201, last, {"id": "new"}), (204, last, None),
        ]) as send:
            folders = await self.api.pages("/folders", media="folder")
            self.assertEqual(folders, [{"id": "first"}, {"id": "last"}])
            for call in send.call_args_list:
                self.assertEqual(parse_qs(urlsplit(call.args[1]).query)["limit"], ["500"])
                self.assertEqual(call.args[2]["Accept"], "application/vnd.mendeley-folder.1+json")
            self.assertIn("marker=2", send.call_args.args[1])
            await self.api.request("POST", "/documents", json={"title": "Paper"})
            self.assertEqual(send.call_args.args[2]["Content-Type"], "application/vnd.mendeley-document.1+json")
            result = await self.api.request("POST", "/folders/one/documents", json={"id": "new"})
            self.assertIsNone(result)

    async def test_untrusted_next_origin_and_page_cap(self):
        header = Message()
        header["Link"] = '<https://pagination.invalid/documents>; rel="next"'
        with patch.object(client, "_send", return_value=(200, header, [])) as send:
            with self.assertRaisesRegex(client.MendeleyError, "pagination"):
                await self.api.pages("/documents")
            send.assert_awaited_once()
            header.replace_header("Link", '</documents?page=2>; rel="next"')
            send.reset_mock()
            with self.assertRaisesRegex(client.MendeleyError, "10-page"):
                await self.api.pages("/documents")
            self.assertEqual(send.await_count, 10)

    async def test_retry_after_does_not_block_or_echo_untrusted_header(self):
        headers = Message()
        headers["Retry-After"] = "120"
        with patch.object(client, "_send", return_value=(429, headers, None)):
            with self.assertRaisesRegex(client.MendeleyError, "120 seconds"):
                await self.api.pages("/documents")
            headers.replace_header("Retry-After", "test-bearer")
            with self.assertRaises(client.MendeleyError) as caught:
                await self.api.pages("/documents")
            self.assert_sanitized(caught.exception)

    def test_callback_accepts_only_matching_nonce_and_omits_request_logs(self):
        with (
            patch.object(auth, "_CallbackServer") as server,
            patch.object(auth.webbrowser, "open", return_value=True) as browser,
            patch("sys.stderr") as stderr,
        ):
            listener = server.return_value.__enter__.return_value
            valid = iter((False, True))

            def deliver():
                state = parse_qs(urlsplit(browser.call_args.args[0]).query)["state"][0]
                if not next(valid):
                    state = "wrong"
                query = f"state={state}&code={state}-code"
                request = Mock()
                request.makefile.return_value = BytesIO(
                    f"GET /callback?{query} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode()
                )
                handler = server.call_args.args[1]
                handler(request, ("127.0.0.1", 1234), listener)

            listener.handle_request.side_effect = deliver
            code = auth._wait_for_code(self.api)
            state = parse_qs(urlsplit(browser.call_args.args[0]).query)["state"][0]
            self.assertEqual(code, state + "-code")
            self.assertEqual(server.call_args.args[0], ("127.0.0.1", 8585))
            self.assertEqual(listener.handle_request.call_count, 2)
            server.return_value.__exit__.assert_called_once()
            stderr.write.assert_not_called()

    def test_local_login_times_out_and_closes_callback(self):
        with (
            patch.object(auth, "_CallbackServer") as server,
            patch.object(auth.webbrowser, "open", return_value=True),
            patch.object(auth, "_TIMEOUT", 0),
        ):
            with self.assertRaisesRegex(client.MendeleyError, "timed out"):
                auth._wait_for_code(self.api)
            server.return_value.__exit__.assert_called_once()

    async def test_invalid_redirects_rejected_before_browser_or_binding(self):
        for uri in (
            "https://127.0.0.1:8000/callback", "http://0.0.0.0:8000/callback",
            "http://localhost:8080@other.invalid/callback", "http://[::1]:8585/callback",
            "http://localhost/callback", "http://localhost:99999/callback",
        ):
            with self.subTest(uri=uri), self.assertRaises(client.MendeleyError):
                auth._callback(uri)
        self.assertEqual(auth._callback("http://localhost:8585/callback"), (8585, "/callback"))
        params = parse_qs(urlsplit(self.api.authorization_url("noncemock")).query)
        self.assertEqual(params["scope"], ["all"])
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["state"], ["noncemock"])
        self.assertNotIn("client_secret", params)
        self.mock_get.assert_not_called()
