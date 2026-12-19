"""Authenticated HTTPS tunnel endpoint for an already running Quant Engine."""

import argparse
from base64 import b64encode
from contextlib import closing
from hmac import compare_digest
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from shutil import copyfileobj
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
_BASIC_AUTH_CHALLENGE = 'Basic realm="Quant Engine", charset="UTF-8"'


def _public_origin(value):
    url = urlsplit(value)
    if (
        url.scheme != "https" or not re.fullmatch(r"[a-z0-9.-]+", url.hostname or "")
        or url.username is not None or url.port not in (None, 443)
        or url.path not in ("", "/") or url.query or url.fragment
    ):
        raise ValueError("Enter the HTTPS origin of the tunnel, without an application path.")
    return f"https://{url.hostname}"


def remote_handler(origin, username, password, upstream_port):
    fixed_origin = _public_origin(origin) if origin is not None else None
    if not username or ":" in username or not password or re.search(r"[\x00-\x1f\x7f]", username + password):
        raise ValueError("Basic Auth requires a username and password without control characters or a colon in the username.")
    expected_credentials = b64encode(f"{username}:{password}".encode("utf-8"))
    upstream_origin = f"http://127.0.0.1:{upstream_port}"

    class RemoteHandler(BaseHTTPRequestHandler):
        def send_body(self, status, body, content_type, *, headers=()):
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; connect-src 'self'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def fail(self, status, message):
            self.send_body(status, json.dumps({"error": message}).encode(), "application/json")

        def is_authenticated(self):
            headers = self.headers.get_all("Authorization", [])
            if len(headers) != 1:
                return False
            scheme, _, credentials = headers[0].partition(" ")
            return scheme.lower() == "basic" and compare_digest(
                credentials.strip(" \t").encode("latin-1"), expected_credentials,
            )

        def request_body(self, remaining):
            while remaining:
                chunk = self.rfile.read(min(remaining, _CHUNK))
                if not chunk:
                    raise ConnectionError("Incomplete remote request")
                remaining -= len(chunk)
                yield chunk

        def forward(self):
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::443)?", hosts[0]):
                return self.fail(403, "Open the Quant Engine HTTPS tunnel URL.")
            origin = "https://" + hosts[0].lower().removesuffix(":443")
            target = urlsplit(self.path)
            if ((fixed_origin is not None and origin != fixed_origin)
                    or target.scheme or target.netloc or not target.path.startswith("/")):
                return self.fail(403, "Open the Quant Engine HTTPS tunnel URL.")
            if not self.is_authenticated():
                return self.send_body(
                    401, b'{"error": "Sign in to Quant Engine."}', "application/json",
                    headers=(("WWW-Authenticate", _BASIC_AUTH_CHALLENGE),),
                )
            if self.command == "GET" and target.path == "/open":
                # An explicit empty fragment prevents the browser from carrying the old fragment over.
                return self.send_body(302, b"", "text/plain", headers=(("Location", "/#"),))

            headers = {name: self.headers[name] for name in _REQUEST_HEADERS if name in self.headers}
            body = None
            if self.command == "POST":
                origins = self.headers.get_all("Origin", [])
                if headers.get("X-Quant-Engine") != "1" or origins not in ([], [origin]):
                    return self.fail(403, "Submit this request from the Quant Engine dashboard.")
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,9}", lengths[0]):
                    return self.fail(400, "A valid request length is required.")
                length = int(lengths[0])
                if length > MAX_ARCHIVE_BYTES:
                    return self.fail(413, "The request exceeds the upload limit.")
                headers["Content-Length"] = str(length)
                if origins:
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
    parser.add_argument("--origin", help="Restrict access to one HTTPS tunnel origin")
    parser.add_argument("--username", required=True, help="HTTP Basic Auth username")
    parser.add_argument("--password-file", required=True, type=Path, help="File containing the HTTP Basic Auth password")
    parser.add_argument("--shortcut", type=Path, help="Write a Windows Internet shortcut to the tunnel")
    parser.add_argument("--port", default=8877, type=int)
    parser.add_argument("--upstream-port", default=8765, type=int)
    args = parser.parse_args()
    if args.shortcut and args.origin is None:
        parser.error("--shortcut requires --origin to build a complete URL.")
    try:
        origin = _public_origin(args.origin) if args.origin is not None else None
        password = args.password_file.read_text(encoding="utf-8-sig").rstrip("\r\n")
        handler = remote_handler(origin, args.username, password, args.upstream_port)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        if args.shortcut:
            args.shortcut.write_text(f"[InternetShortcut]\nURL={origin}/\n", encoding="ascii")
        endpoint = origin or f"http://127.0.0.1:{server.server_port}"
        print(f"Quant Engine remote access | {endpoint}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
