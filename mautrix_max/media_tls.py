"""Verified TLS for MAX file CDN, with per-host trust across redirects."""
from __future__ import annotations

import asyncio
import hashlib
import re
import ssl
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlsplit

_FILE_CDN = re.compile(r"fd[0-9]+\.oneme\.ru", re.ASCII)
_ROOT_PATH = Path(__file__).with_name("certs") / "russian_trusted_root_ca_pem.crt"
_ROOT_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"
_REDIRECTS = {301, 302, 303, 307, 308}


@lru_cache(maxsize=1)
def _file_cdn_context() -> ssl.SSLContext:
    pem = _ROOT_PATH.read_text(encoding="ascii")
    if pem.count("-----BEGIN CERTIFICATE-----") != 1:
        raise ValueError("Invalid bundled MAX file CDN root certificate")
    der = ssl.PEM_cert_to_DER_cert(pem)
    if hashlib.sha256(der).hexdigest() != _ROOT_SHA256:
        raise ValueError("Bundled MAX file CDN root certificate checksum mismatch")
    context = ssl.create_default_context()
    context.load_verify_locations(cadata=pem)
    return context


def ssl_for_media_url(url: str) -> ssl.SSLContext | bool:
    parsed = urlsplit(url)
    if parsed.scheme == "https" and _FILE_CDN.fullmatch(parsed.hostname or ""):
        return _file_cdn_context()
    return True  # aiohttp's normal verified TLS; no additional CA for other hosts.


@asynccontextmanager
async def open_media_response(session, url: str, *, proxy=None):
    # aiohttp otherwise retains a request's SSLContext when following a redirect
    # to another host. Re-evaluate the CA scope for every hop instead.
    async with asyncio.timeout(900):
        for _ in range(11):
            async with session.get(
                url, proxy=proxy, ssl=ssl_for_media_url(url), allow_redirects=False,
            ) as response:
                if response.status not in _REDIRECTS:
                    yield response
                    return
                location = response.headers.get("Location")
                if not location:
                    raise ValueError("MAX media redirect is missing Location")
                target = urljoin(url, location)
                parsed = urlsplit(target)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
                    raise ValueError("Invalid MAX media redirect")
                if urlsplit(url).scheme == "https" and parsed.scheme != "https":
                    raise ValueError("MAX media redirect downgraded HTTPS")
                url = target
        raise ValueError("Too many MAX media redirects (maximum 10)")
