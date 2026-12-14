"""The Cloud Run UI reverse proxy (deploy/ui-proxy/proxy.py), on loopback only.

The proxy runs in-process in front of (a) a recording echo upstream, to pin the header
rules, and (b) the REAL connector UI under uvicorn, configured as on the VM
(``OBSIDIO_UI_PUBLIC_URL`` = the run.app URL, ``OBSIDIO_UI_TRUSTED_PROXIES`` = the proxy's
range; loopback stands in for the Direct VPC egress subnet).
"""

from __future__ import annotations

import http.client
import http.server
import importlib.util
import json
import logging
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ui_proxy", ROOT / "deploy" / "ui-proxy" /
                                               "proxy.py")
proxy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(proxy)

RUN_APP = "syncpulse-ui-123456789012.europe-west1.run.app"
EMAIL = "accounts.google.com:operator@example.com"


# --- a recording upstream -------------------------------------------------------------------


class Recorder(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[dict] = []

    def log_message(self, *a) -> None:
        pass

    def _record(self) -> None:
        n = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(n) if n else b""
        Recorder.seen.append({"method": self.command, "path": self.path,
                              "headers": [(k.lower(), v) for k, v in self.headers.items()],
                              "body": body})
        if self.path.startswith("/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b"a,b\n", b"1,2\n", b"3,4\n"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            return
        if self.path.startswith("/redirect"):
            self.send_response(303)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        out = json.dumps({"path": self.path, "body": body.decode()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Connection", "keep-alive, X-Secret-Hop")
        self.send_header("X-Secret-Hop", "drop-me")
        self.send_header("Set-Cookie", "s=1; HttpOnly")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(out)

    do_GET = do_POST = do_HEAD = _record  # noqa: N815 (stdlib handler names)


def _serve(server) -> threading.Thread:
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


@pytest.fixture
def upstream() -> Iterator[tuple[str, int]]:
    Recorder.seen = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    _serve(srv)
    yield srv.server_address[:2]
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def front(upstream) -> Iterator[int]:
    srv = proxy.make_server(("127.0.0.1", 0), upstream)
    _serve(srv)
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def raw(port: int, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(request)
        chunks = []
        while data := s.recv(65536):
            chunks.append(data)
        return b"".join(chunks)


def request(port: int, method: str, path: str, headers: list[tuple[str, str]],
            body: bytes | None = None) -> http.client.HTTPResponse:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for k, v in headers:
        conn.putheader(k, v)
    if body is not None:
        conn.putheader("Content-Length", str(len(body)))
    conn.endheaders(body)
    resp = conn.getresponse()
    resp.data = resp.read()
    conn.close()
    return resp


def sent(name: str) -> list[str]:
    return [v for k, v in Recorder.seen[-1]["headers"] if k == name]


# --- configuration --------------------------------------------------------------------------


def test_upstream_must_be_plain_http_host_port():
    assert proxy.parse_upstream("http://10.10.0.2:8181") == ("10.10.0.2", 8181)
    for bad in (None, "", "https://10.10.0.2:8181", "10.10.0.2:8181", "http://h:1/x",
                "http://h:1?q", "http://u@h:1", "ftp://h"):
        with pytest.raises(proxy.ConfigError):
            proxy.parse_upstream(bad)


def test_main_refuses_a_missing_upstream(monkeypatch):
    monkeypatch.delenv("UPSTREAM", raising=False)
    assert proxy.main() == 2


# --- header rules ---------------------------------------------------------------------------


def test_original_host_and_the_single_iap_label_are_forwarded(front):
    r = request(front, "GET", "/campaigns?x=1", [
        ("Host", RUN_APP), ("X-Goog-Authenticated-User-Email", EMAIL),
        ("X-Goog-Authenticated-User-Id", "accounts.google.com:123"),
        ("X-Goog-IAP-JWT-Assertion", "eyJ.jwt.sig"), ("X-Forwarded-For", "198.51.100.7"),
        ("Cookie", "obs_session=abc"), ("Accept", "text/html")])
    assert r.status == 200
    assert Recorder.seen[-1]["path"] == "/campaigns?x=1"
    assert sent("host") == [RUN_APP]
    assert sent("x-goog-authenticated-user-email") == [EMAIL]
    assert sent("x-goog-authenticated-user-id") == [] and sent("x-goog-iap-jwt-assertion") == []
    assert sent("x-forwarded-for") == ["198.51.100.7"]
    assert sent("cookie") == ["obs_session=abc"]


@pytest.mark.parametrize("emails", [
    [EMAIL, "accounts.google.com:attacker@example.org"],  # a client copy next to IAP's
    ["attacker@example.org"],                               # not IAP's form
    ["accounts.google.com:a b@example.org"],
    ["accounts.google.com:a@example.org, accounts.google.com:b@example.org"],
])
def test_a_suspicious_iap_label_is_dropped(front, emails):
    headers = [("Host", RUN_APP)] + [("X-Goog-Authenticated-User-Email", e) for e in emails]
    assert request(front, "GET", "/", headers).status == 200
    assert sent("x-goog-authenticated-user-email") == []


def test_hop_by_hop_headers_are_dropped_both_ways(front):
    r = request(front, "GET", "/", [("Host", RUN_APP), ("Connection", "keep-alive, X-Hop"),
                                    ("X-Hop", "1"), ("Proxy-Authorization", "Basic x"),
                                    ("TE", "trailers"), ("Upgrade", "h2c")])
    for name in ("x-hop", "proxy-authorization", "te", "upgrade", "connection"):
        assert sent(name) == [], name
    assert r.getheader("X-Secret-Hop") is None
    assert r.getheader("Set-Cookie") == "s=1; HttpOnly"  # end-to-end headers pass


def test_post_body_is_forwarded(front):
    body = b"csrf_token=t&password=p%26q"
    r = request(front, "POST", "/login", [("Host", RUN_APP),
                                          ("Content-Type", "application/x-www-form-urlencoded"),
                                          ("Origin", f"https://{RUN_APP}")], body)
    assert r.status == 200
    assert Recorder.seen[-1]["body"] == body and sent("content-length") == [str(len(body))]
    assert sent("origin") == [f"https://{RUN_APP}"]


def test_chunked_request_body_is_forwarded_with_a_length(front):
    resp = raw(front, (f"POST /x HTTP/1.1\r\nHost: {RUN_APP}\r\nTransfer-Encoding: chunked\r\n"
                       "Connection: close\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n").encode())
    assert resp.startswith(b"HTTP/1.1 200")
    assert Recorder.seen[-1]["body"] == b"abcde" and sent("content-length") == ["5"]
    assert sent("transfer-encoding") == []


def test_a_streamed_response_stays_streamed(front):
    r = request(front, "GET", "/stream", [("Host", RUN_APP)])
    assert r.status == 200 and r.data == b"a,b\n1,2\n3,4\n"
    assert r.getheader("Transfer-Encoding") == "chunked"


def test_redirects_are_passed_back_not_followed(front):
    r = request(front, "GET", "/redirect", [("Host", RUN_APP)])
    assert r.status == 303 and r.getheader("Location") == "/login"
    assert len(Recorder.seen) == 1


def test_head_has_no_body(front):
    r = request(front, "HEAD", "/", [("Host", RUN_APP)])
    assert r.status == 200 and r.data == b""


def test_missing_host_and_oversize_body_are_refused(front, monkeypatch):
    assert raw(front, b"GET / HTTP/1.1\r\nConnection: close\r\n\r\n").startswith(
        b"HTTP/1.1 400")
    monkeypatch.setattr(proxy, "MAX_BODY", 10)
    r = request(front, "POST", "/", [("Host", RUN_APP)], b"x" * 11)
    assert r.status == 413
    assert Recorder.seen == []


def test_connector_down_is_a_502(upstream):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    dead = s.getsockname()[:2]
    s.close()
    srv = proxy.make_server(("127.0.0.1", 0), dead)
    _serve(srv)
    try:
        r = request(srv.server_address[1], "GET", "/", [("Host", RUN_APP)])
        assert r.status == 502 and b"not reachable" in r.data
    finally:
        srv.shutdown()
        srv.server_close()


def test_log_line_has_no_query_string_or_headers(front, caplog):
    caplog.set_level(logging.INFO, logger="ui-proxy")
    request(front, "GET", "/oauth/google/callback?state=S&code=4/0SECRETCODE",
            [("Host", RUN_APP), ("Cookie", "obs_session=SESSIONVALUE"),
             ("X-Goog-Authenticated-User-Email", EMAIL)])
    time.sleep(0.05)  # the log line is written after the response
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == "ui-proxy")
    assert "GET /oauth/google/callback 200" in text
    for secret in ("SECRETCODE", "state=", "SESSIONVALUE", "operator@example.com"):
        assert secret not in text


# --- in front of the real connector UI ------------------------------------------------------


@pytest.fixture
def connector(tmp_path, monkeypatch) -> Iterator[int]:
    """The real connector UI app under uvicorn on loopback, configured as on the VM."""
    import asyncio

    import uvicorn

    from agent.config import load_settings
    from agent.runtime import AgentController
    from agent.ui.server import create_app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OBSIDIO_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("OBSIDIO_UI_PUBLIC_URL", f"https://{RUN_APP}")
    monkeypatch.setenv("OBSIDIO_UI_TRUSTED_PROXIES", "127.0.0.0/8")
    monkeypatch.setenv("OBSIDIO_UI_BIND", "0.0.0.0")
    for var in ("OBSIDIO_FEED_API_KEY", "OBSIDIO_UI_ALLOWED_HOSTS"):
        monkeypatch.delenv(var, raising=False)
    app = create_app(AgentController(load_settings(strict=False)))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False,
                                           proxy_headers=False, lifespan="off"))
    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])),
                              daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.02)
    yield port
    server.should_exit = True
    thread.join(5)
    sock.close()


@pytest.fixture
def front_of_connector(connector) -> Iterator[int]:
    srv = proxy.make_server(("127.0.0.1", 0), ("127.0.0.1", connector))
    _serve(srv)
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def test_connector_behind_the_proxy_sees_the_run_app_host(front_of_connector):
    r = request(front_of_connector, "GET", "/setup", [("Host", RUN_APP)])
    assert r.status == 200 and b"setup token" in r.data.lower()  # proxy mode: token needed
    # https public host: HSTS and the __Host- Secure pre-login cookie.
    assert r.getheader("Strict-Transport-Security")
    assert "__Host-" in (r.getheader("Set-Cookie") or "")
    assert "Secure" in (r.getheader("Set-Cookie") or "")
    # Any other Host is refused by the connector (the proxy does not rewrite it).
    bad = request(front_of_connector, "GET", "/setup", [("Host", "other-abc.a.run.app")])
    assert bad.status == 400


def test_healthz_through_the_proxy(front_of_connector):
    r = request(front_of_connector, "GET", "/healthz", [("Host", RUN_APP)])
    assert r.status in (200, 503) and b"status" in r.data
