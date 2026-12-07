"""Optional TLS handshakes only: no MAX login, HTTP requests or user files."""
import socket
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mautrix_max.media_tls import ssl_for_media_url

failed = False
for host in ("fd2.oneme.ru", "a.oneme.ru"):
    context = ssl_for_media_url("https://" + host + "/")
    if context is True:
        context = ssl.create_default_context()
    try:
        with socket.create_connection((host, 443), timeout=15) as raw:
            with context.wrap_socket(raw, server_hostname=host) as connection:
                cert = connection.getpeercert()
                print("TLS verified:", host, "issuer=", cert.get("issuer"), "notAfter=", cert.get("notAfter"))
    except Exception as exc:
        failed = True
        print("TLS failed:", host, type(exc).__name__, str(exc))
raise SystemExit(1 if failed else 0)
