"""SyncPulse Connector: UI reverse proxy for Cloud Run.

Cloud Run (with IAP enabled on the service) runs this. Every request IAP lets through is
forwarded unchanged to the connector's UI on the VM's internal IP, over Direct VPC egress.
Python standard library only, no state, no configuration beyond two environment variables:

  UPSTREAM   http://<VM internal IP>:8181   (required; http, host and port, nothing else)
  PORT       the port to listen on          (set by Cloud Run; default 8080)

What it does, and nothing else:
- forwards method, path + query, body and headers, and the ORIGINAL ``Host`` (the run.app
  name), so the connector's Host allowlist and Origin check see what the browser sent;
- forwards the IAP user label ``X-Goog-Authenticated-User-Email`` only when exactly one
  copy is present and it has IAP's form ``accounts.google.com:<email>``. IAP strips
  client-supplied ``x-goog-*`` headers; this is the second line. Every other ``x-goog-*``
  header (the IAP JWT, user id, ...) is dropped: the connector does not use them, and the
  label is display/audit only, never authorisation;
- forwards ``X-Forwarded-For`` as received (Google's front end appends the real client);
  the connector trusts it only from the proxy subnet (``OBSIDIO_UI_TRUSTED_PROXIES``);
- drops hop-by-hop headers both ways, streams responses (the activity export), never
  follows redirects, caps request bodies at 16 MiB;
- logs one line per request: method, path WITHOUT the query string (an OAuth callback
  carries a code there), status, duration. Never a header or a body.
"""

from __future__ import annotations

import http.client
import http.server
import logging
import os
import re
import signal
import socket
import sys
import time
from urllib.parse import urlsplit

LOG = logging.getLogger("ui-proxy")

MAX_BODY = 16 * 1024 * 1024
CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 300.0  # Cloud Run's default request timeout
CHUNK = 64 * 1024

IAP_EMAIL = "x-goog-authenticated-user-email"
_IAP_EMAIL_FORM = re.compile(r"^accounts\.google\.com:[^\s,;]{3,254}$")
HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "proxy-connection", "te", "trailer", "trailers", "transfer-encoding", "upgrade",
})


class ConfigError(ValueError):
    pass


def parse_upstream(value: str | None) -> tuple[str, int]:
    """``http://host:port`` → (host, port). Anything else is refused."""
    if not value:
        raise ConfigError("UPSTREAM is not set (http://<VM internal IP>:8181)")
    parts = urlsplit(value.strip())
    if parts.scheme != "http" or not parts.hostname:
        raise ConfigError("UPSTREAM must be http://host:port")
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        raise ConfigError("UPSTREAM must be http://host:port with nothing after it")
    return parts.hostname, parts.port or 80


def _connection_tokens(headers) -> set[str]:
    tokens: set[str] = set()
    for value in headers.get_all("connection") or []:
        tokens.update(t.strip().lower() for t in value.split(",") if t.strip())
    return tokens


def request_headers(headers) -> list[tuple[str, str]]:
    """The headers sent upstream (see the module docstring)."""
    drop = HOP_BY_HOP | _connection_tokens(headers) | {"content-length"}
    out: list[tuple[str, str]] = []
    for name, value in headers.items():
        low = name.lower()
        if low in drop or low.startswith("x-goog-"):
            continue
        out.append((name, value))
    emails = headers.get_all(IAP_EMAIL) or []
    if len(emails) == 1 and _IAP_EMAIL_FORM.match(emails[0].strip()):
        out.append(("X-Goog-Authenticated-User-Email", emails[0].strip()))
    return out


def response_headers(headers) -> list[tuple[str, str]]:
    drop = HOP_BY_HOP | _connection_tokens(headers) | {"content-length"}
    return [(n, v) for n, v in headers.items() if n.lower() not in drop]


class BodyTooLargeError(Exception):
    pass


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "obsidio-ui-proxy"
    sys_version = ""
    upstream: tuple[str, int] = ("127.0.0.1", 8181)

    # Silence the stdlib's own request line (it carries the query string).
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass

    def _read_body(self) -> bytes | None:
        if "chunked" in (self.headers.get("transfer-encoding") or "").lower():
            data = bytearray()
            while True:
                size_line = self.rfile.readline(1024)
                size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                        pass  # trailers: discarded
                    return bytes(data)
                if len(data) + size > MAX_BODY:
                    raise BodyTooLargeError
                data += self.rfile.read(size)
                self.rfile.readline(8)
        length = self.headers.get("content-length")
        if length is None:
            return None
        n = int(length)
        if n < 0:
            raise ValueError("negative Content-Length")
        if n > MAX_BODY:
            raise BodyTooLargeError
        return self.rfile.read(n)

    def _plain(self, status: int, text: str) -> None:
        body = (text + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _proxy(self) -> None:
        started = time.monotonic()
        status = 0
        path_only = self.path.split("?", 1)[0]
        try:
            status = self._forward()
        finally:
            LOG.info("%s %s %s %dms", self.command, path_only[:200], status or "-",
                     (time.monotonic() - started) * 1000)

    def _forward(self) -> int:
        if not self.path.startswith("/"):
            self.close_connection = True
            self._plain(400, "Bad request")
            return 400
        if not self.headers.get("host"):
            self.close_connection = True
            self._plain(400, "Bad request: no Host")
            return 400
        try:
            body = self._read_body()
        except BodyTooLargeError:
            self.close_connection = True
            self._plain(413, "Request body too large")
            return 413
        except ValueError:
            self.close_connection = True
            self._plain(400, "Bad request body")
            return 400

        host, port = self.upstream
        conn = http.client.HTTPConnection(host, port, timeout=CONNECT_TIMEOUT)
        try:
            conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for name, value in request_headers(self.headers):
                conn.putheader(name, value)
            if body is not None or self.command in ("POST", "PUT", "PATCH"):
                conn.putheader("Content-Length", str(len(body or b"")))
            conn.endheaders(body or None)
            if conn.sock is not None:
                conn.sock.settimeout(READ_TIMEOUT)
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            self._plain(502, "The connector is not reachable from the proxy.")
            return 502

        try:
            self.send_response(resp.status, resp.reason)
            for name, value in response_headers(resp.headers):
                self.send_header(name, value)
            no_body = self.command == "HEAD" or resp.status in (204, 304) or resp.status < 200
            length = resp.headers.get("content-length")
            if no_body:
                if length is not None:
                    self.send_header("Content-Length", length)
                self.end_headers()
            elif length is not None:
                self.send_header("Content-Length", length)
                self.end_headers()
                while chunk := resp.read1(CHUNK):
                    self.wfile.write(chunk)
            else:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                while chunk := resp.read1(CHUNK):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (OSError, http.client.HTTPException):
            self.close_connection = True  # headers may be out: just drop the connection
        finally:
            resp.close()
            conn.close()
        return resp.status

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _proxy  # noqa: N815


class ProxyServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(listen: tuple[str, int], upstream: tuple[str, int]) -> ProxyServer:
    handler = type("BoundProxyHandler", (ProxyHandler,), {"upstream": upstream})
    if ":" in listen[0]:
        ProxyServer.address_family = socket.AF_INET6
    return ProxyServer(listen, handler)


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        upstream = parse_upstream(os.environ.get("UPSTREAM"))
        port = int(os.environ.get("PORT", "8080"))
    except (ConfigError, ValueError) as exc:
        LOG.error("configuration: %s", exc)
        return 2
    def _stop(*_args) -> None:  # PID 1 ignores SIGTERM unless a handler is installed
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)
    server = make_server(("0.0.0.0", port), upstream)
    LOG.info("listening on :%d, forwarding to http://%s:%d", port, *upstream)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
