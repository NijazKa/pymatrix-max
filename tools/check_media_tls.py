"""Offline verified HTTPS regressions with a synthetic CA and local TLS server."""
from __future__ import annotations

import asyncio
import hashlib
import socket
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
from aiohttp import web
from pymax.types.domain.attachments.file import FileAttachment, FileRequest
from pymax.types.domain.message import Message
from mautrix_max import media_tls
from mautrix_max.max_client import MaxClientWrapper

FIXTURES = Path(__file__).with_name("tls_fixtures")
PDF = b"%PDF-1.7\nSynthetic test document\n%%EOF\n"


class CertificateChecks(unittest.TestCase):
    def tearDown(self):
        media_tls._file_cdn_context.cache_clear()

    def test_published_root_is_pinned_and_verification_is_enabled(self):
        media_tls._file_cdn_context.cache_clear()
        context = media_tls.ssl_for_media_url("https://fd2.oneme.ru/file")
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        fingerprints = {hashlib.sha256(cert).hexdigest() for cert in context.get_ca_certs(binary_form=True)}
        self.assertIn(media_tls._ROOT_SHA256, fingerprints)

    def test_only_exact_file_cdn_hosts_get_additional_trust(self):
        for url in ("https://a.oneme.ru/audio", "https://matrix.example.test/",
                    "https://fd2.oneme.ru.evil.test/", "https://evilfd2.oneme.ru/",
                    "https://fd2.oneme.ru@evil.test/", "https://oneme.ru/",
                    "https://example.test/?host=fd2.oneme.ru", "http://fd2.oneme.ru/file"):
            self.assertIs(media_tls.ssl_for_media_url(url), True, url)

    def test_tampered_bundled_root_is_rejected(self):
        media_tls._file_cdn_context.cache_clear()
        with patch.object(media_tls, "_ROOT_SHA256", "0" * 64):
            with self.assertRaisesRegex(ValueError, "checksum"):
                media_tls.ssl_for_media_url("https://fd2.oneme.ru/file")


class LocalResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{"hostname": host, "host": "127.0.0.1", "port": port,
                 "family": socket.AF_INET, "proto": 0, "flags": 0}]

    async def close(self):
        pass


class DownloadChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.wrapper = MaxClientWrapper("+70000000000", self.directory.name, AsyncMock())
        self.addAsyncCleanup(self.wrapper.stop)
        self.wrapper._ready.set()
        self.wrapper._task = asyncio.create_task(asyncio.Event().wait())
        self.wrapper.client._app = SimpleNamespace(connection=SimpleNamespace(is_open=True),
                                                   config=SimpleNamespace(proxy=None))
        app = web.Application()
        app.router.add_get("/file", self.file)
        app.router.add_get("/redirect", self.redirect)
        app.router.add_get("/external", self.external)
        app.router.add_get("/downgrade", self.downgrade)
        app.router.add_get("/loop", self.loop)
        app.router.add_get("/bad-redirect", self.bad_redirect)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.addAsyncCleanup(self.runner.cleanup)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(FIXTURES / "server.pem", FIXTURES / "server.key")
        site = web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=server_context)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"https://fd2.oneme.ru:{self.port}"
        test_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        test_context.load_verify_locations(cafile=FIXTURES / "ca.pem")
        context_patch = patch.object(media_tls, "_file_cdn_context", return_value=test_context)
        context_patch.start()
        self.addCleanup(context_patch.stop)
        session_class = aiohttp.ClientSession

        def make_session(**kwargs):
            return session_class(connector=aiohttp.TCPConnector(resolver=LocalResolver()), **kwargs)

        session_patch = patch("mautrix_max.max_client.aiohttp.ClientSession", side_effect=make_session)
        session_patch.start()
        self.addCleanup(session_patch.stop)

    async def file(self, request):
        return web.Response(body=PDF, content_type="application/pdf")

    async def redirect(self, request):
        raise web.HTTPFound("/file?signed=test%2Bvalue")

    async def external(self, request):
        # This host has a matching SAN but its test CA is not in normal trust.
        raise web.HTTPFound(f"https://localhost:{self.port}/file")

    async def downgrade(self, request):
        raise web.HTTPFound(f"http://fd2.oneme.ru:{self.port}/file")

    async def loop(self, request):
        raise web.HTTPFound("/loop")

    async def bad_redirect(self, request):
        return web.Response(status=302)

    async def download(self, path="/file", max_size=1024):
        return await self.wrapper._download_url(self.url + path, filename="document.pdf",
            fallback_mime="application/octet-stream", max_size=max_size)

    async def test_real_verified_https_download_keeps_bytes_name_and_mime(self):
        self.assertEqual(await self.download(), (PDF, "document.pdf", "application/pdf"))

    async def test_full_file_attachment_uses_verified_download(self):
        attachment = FileAttachment.model_validate({"_type": "FILE", "fileId": 123,
            "name": "forwarded.pdf", "size": len(PDF), "token": "test-only-token"})
        message = Message.model_validate({"id": 100, "chatId": 42, "time": 1,
                                          "type": "MESSAGE", "attaches": [attachment]})
        self.wrapper.client.get_file_by_id = AsyncMock(return_value=FileRequest(
            unsafe=False, url=self.url + "/file"))
        result = await self.wrapper.download_attachment(message, attachment, max_size=1024)
        self.assertEqual((result.data, result.filename, result.mime_type, result.kind),
                         (PDF, "forwarded.pdf", "application/pdf", "file"))

    async def test_same_host_relative_redirect_stays_verified(self):
        self.assertEqual((await self.download("/redirect"))[0], PDF)

    async def test_redirect_to_other_host_does_not_inherit_extra_ca(self):
        with self.assertRaises(aiohttp.ClientConnectorCertificateError):
            await self.download("/external")

    async def test_wrong_hostname_is_still_rejected(self):
        self.url = self.url.replace("fd2", "fd3")
        with self.assertRaises(aiohttp.ClientConnectorCertificateError):
            await self.download()

    async def test_other_oneme_host_does_not_get_extra_ca(self):
        self.url = self.url.replace("fd2.oneme.ru", "a.oneme.ru")
        with self.assertRaises(aiohttp.ClientConnectorCertificateError):
            await self.download()

    async def test_size_limit_still_applies(self):
        with self.assertRaisesRegex(ValueError, "слишком большое"):
            await self.download(max_size=4)

    async def test_https_downgrade_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "downgraded"):
            await self.download("/downgrade")

    async def test_redirect_loop_is_bounded(self):
        with self.assertRaisesRegex(ValueError, "Too many"):
            await self.download("/loop")

    async def test_missing_redirect_location_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "missing Location"):
            await self.download("/bad-redirect")


if __name__ == "__main__":
    unittest.main(verbosity=2)
