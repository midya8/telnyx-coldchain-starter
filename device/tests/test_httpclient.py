"""The byte-counting HTTPS client is the benchmark's measuring instrument, so it is tested
against a real local TLS server: modes, session resumption, and the byte counts themselves."""

import http.server
import shutil
import ssl
import subprocess
import threading

import pytest

from coldchain.httpclient import HttpClient


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive capable

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b'{"ok":', b"true}"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\n\r\n")
            return
        out = b'{"echo":%d}' % len(body)
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.send_header("x-server-time", "1764700000000")
        if self.headers.get("Connection", "").lower() == "close":
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def _serve(server):
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


@pytest.fixture(scope="module")
def tls_server(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not available")
    d = tmp_path_factory.mktemp("tls")
    cert, key = d / "cert.pem", d / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    _serve(server)
    yield f"https://localhost:{server.server_address[1]}", str(cert)
    server.shutdown()


@pytest.fixture(scope="module")
def plain_server():
    server = _serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler))
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_keepalive_reuses_one_connection_and_pays_the_handshake_once(tls_server):
    url, ca = tls_server
    c = HttpClient(url, mode="keepalive", cafile=ca)
    first = c.post("/x", b"{}", {})
    second = c.post("/x", b"{}", {})
    assert first.status == second.status == 200 and second.body == b'{"echo":2}'
    assert first.new_connection and not second.new_connection
    assert first.handshake_tx > 0 and first.handshake_rx > 1000  # server certificate chain
    assert second.tx_bytes < first.tx_bytes and second.rx_bytes < first.rx_bytes
    assert c.totals["connections"] == 1
    c.close()


def test_resume_mode_resumes_the_tls_session_and_skips_the_certificate(tls_server):
    url, ca = tls_server
    c = HttpClient(url, mode="resume", cafile=ca)
    full = c.post("/x", b"{}", {})
    resumed = c.post("/x", b"{}", {})
    assert full.new_connection and resumed.new_connection
    assert full.tls_resumed is False and resumed.tls_resumed is True
    with open(ca) as f:
        cert_der = ssl.PEM_cert_to_DER_cert(f.read())
    assert full.handshake_rx - resumed.handshake_rx >= len(cert_der)  # the certificate is not resent
    assert c.totals == {**c.totals, "requests": 2, "handshakes": 2, "resumed": 1, "connections": 2}


def test_fresh_mode_does_a_full_handshake_every_time(tls_server):
    url, ca = tls_server
    c = HttpClient(url, mode="fresh", cafile=ca)
    a, b = c.post("/x", b"{}", {}), c.post("/x", b"{}", {})
    assert a.new_connection and b.new_connection and not b.tls_resumed
    assert abs(a.handshake_rx - b.handshake_rx) < 200


def test_counts_cover_the_whole_exchange(tls_server):
    url, ca = tls_server
    c = HttpClient(url, mode="keepalive", cafile=ca)
    c.post("/x", b"{}", {})
    payload = b"x" * 5000
    r = c.post("/x", payload, {"x-a": "1"})
    assert r.tx_bytes > len(payload)  # payload + HTTP head + TLS record overhead
    assert r.headers["x-server-time"] == "1764700000000"


def test_plain_http_and_chunked_responses(plain_server):
    c = HttpClient(plain_server, mode="keepalive")
    r = c.post("/chunked", b"{}", {})
    assert r.status == 200 and r.body == b'{"ok":true}'
    assert r.tls_resumed is None and r.handshake_tx == 0


def test_rejects_an_untrusted_certificate(tls_server):
    url, _ = tls_server
    from coldchain.httpclient import TransportError

    with pytest.raises(TransportError, match="TLS handshake failed"):
        HttpClient(url, mode="fresh").post("/x", b"{}", {})
