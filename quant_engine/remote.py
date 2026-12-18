"""Authenticated HTTPS tunnel endpoint for an already running Quant Engine."""

import argparse
from contextlib import closing
from hmac import compare_digest, digest
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from secrets import token_hex
from shutil import copyfileobj
from time import time
from urllib.parse import urlsplit

from .live_feed import MAX_ARCHIVE_BYTES


_REQUEST_HEADERS = (
    "Content-Type", "X-Quant-Engine", "X-Initial-Equity", "X-Source-Timezone",
    "X-Profile-Revision", "X-Portfolio-Revision", "X-Feed-Reference",
)
_RESPONSE_HEADERS = {
    "content-type", "content-length", "cache-control", "content-security-policy", "x-content-type-options",
}
_CHUNK = 64 * 1024
_SESSION = "__Host-quant-engine"
_SESSION_SECONDS = 7 * 24 * 60 * 60
_ACCESS_PAGE = """<!doctype html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Quant Engine</title><script src="/_access.js" defer></script></head>
<body><main><h1>Quant Engine</h1>
<p id="message" role="status">Mở lối tắt riêng để vào Quant Engine.</p>
</main></body></html>""".encode()
_ACCESS_SCRIPT = """async function openPrivateLink() {
  const key = new URLSearchParams(location.hash.slice(1)).get('access');
  if (!key) return;
  history.replaceState(null, '', location.pathname);
  const message = document.querySelector('#message');
  message.textContent = 'Đang mở Quant Engine…';
  try {
    const response = await fetch('/_access', {
      method: 'POST',
      headers: {'X-Quant-Engine': '1', 'Content-Type': 'text/plain'},
      body: key,
    });
    if (response.ok) {
      location.replace('/');
      return;
    }
  } catch {}
  message.textContent = 'Chưa mở được Quant Engine. Hãy mở lại lối tắt riêng.';
}
addEventListener('hashchange', openPrivateLink);
openPrivateLink();""".encode()


def _public_origin(value):
    url = urlsplit(value)
    if (
        url.scheme != "https" or not re.fullmatch(r"[a-z0-9.-]+", url.hostname or "")
        or url.username is not None or url.port not in (None, 443)
        or url.path not in ("", "/") or url.query or url.fragment
    ):
        raise ValueError("Enter the HTTPS origin of the tunnel, without an application path.")
    return f"https://{url.hostname}"


def remote_handler(origin, access_key, upstream_port):
    origin = _public_origin(origin)
    host = urlsplit(origin).netloc
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", access_key):
        raise ValueError("The access key file must contain a generated URL-safe key.")
    key = access_key.encode("ascii")
    upstream_origin = f"http://127.0.0.1:{upstream_port}"

    def signature(session):
        return digest(key, f"session:{origin}:{session}".encode(), "sha256").hex()

    class RemoteHandler(BaseHTTPRequestHandler):
        def send_body(self, status, body, content_type, *, cookie=None):
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; connect-src 'self'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.send_header("Content-Length", str(len(body)))
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(body)

        def fail(self, status, message):
            self.send_body(status, json.dumps({"error": message}).encode(), "application/json")

        def has_session(self):
            try:
                cookies = SimpleCookie(self.headers.get("Cookie", ""))
            except CookieError:
                return False
            if _SESSION not in cookies:
                return False
            value = cookies[_SESSION].value
            match = re.fullmatch(r"([0-9]{1,12}\.[0-9a-f]{32})\.([0-9a-f]{64})", value)
            if match is None:
                return False
            session, supplied = match.groups()
            expires = int(session.split(".", 1)[0])
            return 0 < expires - int(time()) <= _SESSION_SECONDS and compare_digest(signature(session), supplied)

        def open_session(self):
            if self.headers.get("Origin") != origin or self.headers.get("X-Quant-Engine") != "1":
                return self.fail(403, "Open the private Quant Engine shortcut.")
            if self.headers.get_all("Content-Length", []) != [str(len(key))] or "Transfer-Encoding" in self.headers:
                return self.fail(401, "Open the private Quant Engine shortcut.")
            if not compare_digest(self.rfile.read(len(key)), key):
                return self.fail(401, "Open the private Quant Engine shortcut.")
            session = f"{int(time()) + _SESSION_SECONDS}.{token_hex(16)}"
            token = f"{session}.{signature(session)}"
            cookie = f"{_SESSION}={token}; Path=/; Max-Age={_SESSION_SECONDS}; Secure; HttpOnly; SameSite=Strict"
            self.send_body(200, b"{}", "application/json", cookie=cookie)

        def request_body(self, remaining):
            while remaining:
                chunk = self.rfile.read(min(remaining, _CHUNK))
                if not chunk:
                    raise ConnectionError("Incomplete remote request")
                remaining -= len(chunk)
                yield chunk

        def forward(self):
            target = urlsplit(self.path)
            if (self.headers.get("Host", "").lower() not in (host, host + ":443")
                    or target.scheme or target.netloc or not target.path.startswith("/")):
                return self.fail(403, "Open the configured Quant Engine tunnel URL.")
            if self.command == "POST" and self.path == "/_access":
                return self.open_session()
            if self.command == "GET" and self.path == "/open":
                return self.send_body(200, _ACCESS_PAGE, "text/html; charset=utf-8")
            if self.command == "GET" and self.path == "/_access.js":
                return self.send_body(200, _ACCESS_SCRIPT, "text/javascript; charset=utf-8")
            if not self.has_session():
                if self.command == "GET" and self.path == "/":
                    return self.send_body(200, _ACCESS_PAGE, "text/html; charset=utf-8")
                return self.fail(401, "Open the private Quant Engine shortcut.")

            headers = {name: self.headers[name] for name in _REQUEST_HEADERS if name in self.headers}
            body = None
            if self.command == "POST":
                source = self.headers.get("Origin")
                if headers.get("X-Quant-Engine") != "1" or source not in (None, origin):
                    return self.fail(403, "Submit this request from the Quant Engine dashboard.")
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,9}", lengths[0]):
                    return self.fail(400, "A valid request length is required.")
                length = int(lengths[0])
                if length > MAX_ARCHIVE_BYTES:
                    return self.fail(413, "The request exceeds the upload limit.")
                headers["Content-Length"] = str(length)
                if source:
                    headers["Origin"] = upstream_origin
                body = self.request_body(length)

            with closing(HTTPConnection("127.0.0.1", upstream_port, timeout=180)) as upstream:
                try:
                    upstream.request(self.command, self.path, body, headers)
                    result = upstream.getresponse()
                except (OSError, HTTPException):
                    return self.fail(502, "Could not reach Quant Engine.")
                with result:
                    self.send_response(result.status)
                    for name, value in result.getheaders():
                        if name.lower() in _RESPONSE_HEADERS:
                            self.send_header(name, value)
                    self.end_headers()
                    copyfileobj(result, self.wfile, length=_CHUNK)

        def do_GET(self):
            self._handle()

        do_POST = do_GET

        def _handle(self):
            self.connection.settimeout(30)
            try:
                self.forward()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return

    return RemoteHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="HTTPS tunnel origin")
    parser.add_argument("--access-key-file", required=True, type=Path)
    parser.add_argument("--shortcut", type=Path, help="Write a private Windows Internet shortcut")
    parser.add_argument("--port", default=8877, type=int)
    parser.add_argument("--upstream-port", default=8765, type=int)
    args = parser.parse_args()
    try:
        origin = _public_origin(args.origin)
        access_key = args.access_key_file.read_text(encoding="utf-8").strip()
        handler = remote_handler(origin, access_key, args.upstream_port)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        if args.shortcut:
            args.shortcut.write_text(f"[InternetShortcut]\nURL={origin}/open#access={access_key}\n", encoding="ascii")
        print(f"Quant Engine remote access | {origin}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
