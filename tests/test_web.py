import asyncio
import hashlib
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from tools.web import fetch as web


URL = "https://source.invalid/start"
PUBLIC_IP = "11.12.13.14"


def dns_records(*addresses: str) -> list[tuple]:
    return [
        (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
        for ip in addresses
    ]


class WebTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.root / "download.bin"
        self.enterContext(patch("security.get_allowed_dirs", return_value=[self.root]))
        self.enterContext(patch(
            "security.is_path_read_only",
            side_effect=lambda path: path.is_relative_to(self.root / "readonly"),
        ))
        self.dns = self.enterContext(patch("socket.getaddrinfo", return_value=dns_records(PUBLIC_IP)))
        self.connect = self.enterContext(patch("asyncio.open_connection", new_callable=AsyncMock))
        self.connect.side_effect = AssertionError("Unexpected HTTP connection.")

    def respond(self, *responses: bytes) -> list[Mock]:
        streams = []
        writers = []
        for response in responses:
            reader = asyncio.StreamReader()
            reader.feed_data(response)
            reader.feed_eof()
            writer = Mock()
            writer.drain = AsyncMock()
            streams.append((reader, writer))
            writers.append(writer)
        self.connect.side_effect = streams
        return writers

    async def test_api_transport_sends_json_once_without_following_redirects(self) -> None:
        writer, = self.respond(b"HTTP/1.1 307 Temporary Redirect\r\nLocation: /other\r\n\r\n")
        body = b'{"title":"Paper"}'
        async with web._get(URL, method="PATCH", body=body, headers={"Content-Type": "application/json"}) as result:
            self.assertEqual(result[0], 307)
        request = b"".join(call.args[0] for call in writer.write.call_args_list)
        self.assertTrue(request.startswith(b"PATCH /start HTTP/1.1\r\n"))
        self.assertIn(b"content-length: " + str(len(body)).encode() + b"\r\n", request.lower())
        self.assertEqual(request.split(b"\r\n\r\n", 1)[1], body)
        self.connect.assert_awaited_once()
        writer.close.assert_called_once()

    async def test_invalid_urls_are_denied_before_dns(self) -> None:
        for url in (
            "file:///test", "ftp://source.invalid/", "gopher://source.invalid/",
            "data:text/plain,ok", "https://user:pass@source.invalid/",
            "https://user@source.invalid/", "http://localhost", "http://a.localhost",
            "http://host.local.", "https://127.0.0.1", "http://10.0.0.1",
            "http://172.16.0.1", "http://192.168.1.1", "http://169.254.169.254",
            "http://0.0.0.0", "http://224.0.0.1", "http://[::]", "http://[::1]",
            "http://[::ffff:127.0.0.1]", "http://[::ffff:11.12.13.14]",
            "http://[fe80::1]", "http://[fc00::1]", "http://[ff02::1]",
        ):
            with self.subTest(url=url):
                with self.assertRaises((ValueError, PermissionError)):
                    await web.fetch_url(url)
                with self.assertRaises((ValueError, PermissionError)):
                    await web.download_file(url, str(self.target))
        self.dns.assert_not_called()
        self.connect.assert_not_awaited()

    async def test_mixed_dns_results_block_preview_and_get(self) -> None:
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"):
            with self.subTest(address=address):
                self.dns.return_value = dns_records(PUBLIC_IP, address)
                with self.assertRaises(PermissionError):
                    await web.fetch_url(URL)
                with self.assertRaises(PermissionError):
                    await web.download_file(URL, str(self.target))
                with self.assertRaises(PermissionError):
                    await web.download_file(URL, str(self.target), confirm=True)
        self.connect.assert_not_awaited()
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_connection_pins_validated_ip_and_redirect_rechecks_dns(self) -> None:
        self.dns.side_effect = [dns_records(PUBLIC_IP), dns_records("10.0.0.1")]
        writer, = self.respond(b"HTTP/1.1 302 Found\r\nLocation: /next\r\n\r\n")
        with self.assertRaises(PermissionError):
            await web.fetch_url(URL)
        self.assertEqual(self.dns.call_count, 2)
        self.connect.assert_awaited_once()
        self.assertEqual(self.connect.await_args.args, (PUBLIC_IP, 443))
        self.assertEqual(self.connect.await_args.kwargs["server_hostname"], "source.invalid")
        request = b"".join(call.args[0] for call in writer.write.call_args_list)
        self.assertTrue(request.startswith(b"GET /start HTTP/1.1\r\n"))
        self.assertIn(b"host: source.invalid\r\n", request.lower())
        self.assertNotIn(b"authorization:", request.lower())
        self.assertNotIn(b"cookie:", request.lower())
        writer.close.assert_called_once()

    async def test_redirect_cannot_reach_local_destination_or_change_scheme(self) -> None:
        for location in ("http://127.0.0.1/", "//192.168.1.1/", "file:///blocked"):
            with self.subTest(location=location):
                writer, = self.respond(
                    f"HTTP/1.1 307 Redirect\r\nLocation: {location}\r\n\r\n".encode(),
                )
                with self.assertRaises((PermissionError, ValueError)):
                    await web.download_file(URL, str(self.target), confirm=True)
                writer.close.assert_called_once()
                self.assertEqual(list(self.root.iterdir()), [])

    async def test_redirect_limit(self) -> None:
        writers = self.respond(*[b"HTTP/1.1 301 Redirect\r\nLocation: /again\r\n\r\n"] * 6)
        with self.assertRaisesRegex(ValueError, "redirect"):
            await web.fetch_url(URL)
        self.assertEqual(self.connect.await_count, 6)
        for writer in writers:
            writer.close.assert_called_once()

    async def test_html_extraction_truncation_and_redirect_metadata(self) -> None:
        self.respond(
            b"HTTP/1.1 302 Found\r\nLocation: /article\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
            b"<style>hidden</style><h1> Hello </h1><script>hidden()</script>"
            b"<noscript>hidden</noscript><p> one\n  two &amp; three </p>",
        )
        result = await web.fetch_url(URL, max_chars=15)
        self.assertEqual(result["url"], URL)
        self.assertEqual(result["final_url"], "https://source.invalid/article")
        self.assertEqual(result["redirects"], [result["final_url"]])
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(result["content_type"], "text/html")
        self.assertEqual(result["content"], "Hello one two &")
        self.assertTrue(result["truncated"])

    async def test_binary_metadata_and_text_limits(self) -> None:
        self.respond(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\nContent-Length: 4\r\n\r\n%PDF",
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5242881\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n[1,2,3]",
        )
        result = await web.fetch_url(URL)
        self.assertIsNone(result["content"])
        self.assertEqual(result["content_type"], "application/pdf")
        self.assertEqual(result["content_length"], 4)
        self.assertIn("download_file", result["message"])
        with self.assertRaises(ValueError):
            await web.fetch_url(URL)
        result = await web.fetch_url(URL, max_chars=4)
        self.assertEqual(result["content"], "[1,2")
        self.assertTrue(result["truncated"])

    async def test_hard_caps(self) -> None:
        with self.assertRaises(ValueError):
            await web.fetch_url(URL, timeout_seconds=61)
        with self.assertRaises(ValueError):
            await web.fetch_url(URL, max_chars=50001)
        with self.assertRaises(ValueError):
            await web.download_file(URL, str(self.target), max_bytes=50 * 1024 * 1024 + 1)
        with self.assertRaises(ValueError):
            await web.download_file(URL, str(self.target), timeout_seconds=61)
        self.dns.assert_not_called()

    async def test_invalid_destination_and_existing_file_are_protected(self) -> None:
        for name in ("readonly/file.bin", "credentials.json", ".git/config", ".env"):
            with self.subTest(name=name), self.assertRaises(PermissionError):
                await web.download_file(URL, str(self.root / name))
        self.target.write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            await web.download_file(URL, str(self.target), confirm=True)
        self.assertEqual(self.target.read_bytes(), b"old")
        self.connect.assert_not_awaited()

    async def test_timeout_after_first_chunk_removes_partial_download(self) -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\nabc")
        writer = Mock()
        writer.drain = AsyncMock()
        self.connect.side_effect = [(reader, writer)]
        with self.assertRaises(TimeoutError):
            await web.download_file(URL, str(self.target), confirm=True, timeout_seconds=1)
        writer.close.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_preview_then_confirm_streamed_download_and_digest(self) -> None:
        preview = await web.download_file(URL, str(self.target))
        self.assertFalse(preview["confirmed"])
        self.assertFalse(preview["downloaded"])
        self.assertEqual(preview["dest_path"], str(self.target))
        self.assertEqual(preview["max_bytes"], 20 * 1024 * 1024)
        self.assertFalse(preview["overwrite"])
        self.dns.assert_called_once()
        self.connect.assert_not_awaited()
        self.assertEqual(list(self.root.iterdir()), [])

        self.respond(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\n\x00z\r\n0\r\n\r\n",
        )
        data = b"abc\x00z"
        result = await web.download_file(URL, str(self.target), confirm=True, max_bytes=len(data))
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["downloaded"])
        self.assertEqual(result["size_bytes"], len(data))
        self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(list(self.root.iterdir()), [self.target])

    async def test_oversize_or_interrupted_transfer_cleans_up_and_preserves_destination(self) -> None:
        self.target.write_bytes(b"original")
        for body, error in (
            (b"3\r\nabc\r\n3\r\ndef\r\n0\r\n\r\n", ValueError),
            (b"3\r\nabc\r\n", web.h11.RemoteProtocolError),
        ):
            with self.subTest(body=body):
                writer, = self.respond(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body,
                )
                with self.assertRaises(error):
                    await web.download_file(
                        URL, str(self.target), confirm=True, overwrite=True, max_bytes=5,
                    )
                writer.close.assert_called_once()
                self.assertEqual(self.target.read_bytes(), b"original")
                self.assertEqual(list(self.root.iterdir()), [self.target])


if __name__ == "__main__":
    unittest.main()
