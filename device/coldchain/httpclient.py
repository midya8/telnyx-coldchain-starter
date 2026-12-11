"""A small HTTP/1.1 client that measures every byte it puts on the wire.

Why not urllib or requests: the benchmark needs to know exactly how many bytes each
report costs on the cellular link, and how much of that is the TLS handshake. TLS runs
here through ssl.MemoryBIO, so every TLS record (handshake included) passes through
this module and is counted. What it cannot see (TCP/IP headers, TCP handshake, DNS) is
measured separately from the interface counters, and the carrier's view from the SIM's
billed usage; see bench/ and BENCHMARK.md.

Connection modes:
  fresh      new TCP + full TLS handshake for every request, then close
  resume     new TCP for every request, TLS session resumption (no certificate chain)
  keepalive  one connection reused across requests (reconnects if the server closed it)

bind_interface pins the socket to one network interface, so telemetry can only leave over
the cellular link even if Wi-Fi is up: Linux SO_BINDTODEVICE (needs CAP_NET_RAW; wwan0 on
the Pi), macOS/iOS IP_BOUND_IF (no privileges; pdp_ip0 is the iPhone's cellular data).
"""

from __future__ import annotations

import contextlib
import socket
import ssl
import sys
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)  # Linux
IP_BOUND_IF = getattr(socket, "IP_BOUND_IF", 25)  # Darwin <netinet/in.h>
IPV6_BOUND_IF = getattr(socket, "IPV6_BOUND_IF", 125)  # Darwin <netinet6/in6.h>
MODES = ("fresh", "resume", "keepalive")


class TransportError(Exception):
    pass


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes
    tx_bytes: int
    rx_bytes: int
    handshake_tx: int
    handshake_rx: int
    new_connection: bool
    tls_resumed: bool | None
    connect_ms: float | None
    rtt_ms: float
    total_ms: float


class _Conn:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.tx = 0
        self.rx = 0
        self.tls: ssl.SSLObject | None = None
        self._in: ssl.MemoryBIO | None = None
        self._out: ssl.MemoryBIO | None = None

    def _raw_send(self, data: bytes) -> None:
        self.sock.sendall(data)
        self.tx += len(data)

    def _raw_recv(self) -> bytes:
        data = self.sock.recv(65536)
        self.rx += len(data)
        return data

    def _flush(self) -> None:
        assert self._out is not None
        data = self._out.read()
        if data:
            self._raw_send(data)

    def start_tls(self, ctx: ssl.SSLContext, host: str, session: ssl.SSLSession | None) -> None:
        self._in, self._out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = ctx.wrap_bio(self._in, self._out, server_hostname=host, session=session)
        while True:
            try:
                self.tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                self._flush()
                data = self._raw_recv()
                if not data:
                    raise TransportError("connection closed during TLS handshake") from None
                self._in.write(data)
        self._flush()

    def send(self, data: bytes) -> None:
        if self.tls is None:
            self._raw_send(data)
            return
        self.tls.write(data)
        self._flush()

    def recv_some(self) -> bytes:
        if self.tls is None:
            return self._raw_recv()
        assert self._in is not None
        while True:
            try:
                return self.tls.read(65536)
            except ssl.SSLWantReadError:
                self._flush()
                data = self._raw_recv()
                if not data:
                    return b""
                self._in.write(data)
            except (ssl.SSLZeroReturnError, ssl.SSLEOFError):
                return b""

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.close()


def _read_response(conn: _Conn) -> tuple[int, dict[str, str], bytes, bool]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv_some()
        if not chunk:
            raise TransportError("connection closed before response headers")
        buf += chunk
        if len(buf) > 65536:
            raise TransportError("response headers too large")
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").split("\r\n")
    try:
        status = int(lines[0].split(" ", 2)[1])
    except (IndexError, ValueError):
        raise TransportError(f"bad status line: {lines[0]!r}") from None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        k, _, v = line.partition(":")
        headers[k.strip().lower()] = v.strip()

    keep_alive = headers.get("connection", "").lower() != "close"
    if "content-length" in headers:
        n = int(headers["content-length"])
        while len(rest) < n:
            chunk = conn.recv_some()
            if not chunk:
                raise TransportError("connection closed mid-body")
            rest += chunk
        body = rest[:n]
    elif headers.get("transfer-encoding", "").lower() == "chunked":
        body, rest = b"", rest
        while True:
            while b"\r\n" not in rest:
                chunk = conn.recv_some()
                if not chunk:
                    raise TransportError("connection closed mid-chunk")
                rest += chunk
            size_line, rest = rest.split(b"\r\n", 1)
            size = int(size_line.split(b";")[0], 16)
            while len(rest) < size + 2:
                chunk = conn.recv_some()
                if not chunk:
                    raise TransportError("connection closed mid-chunk")
                rest += chunk
            if size == 0:
                break
            body += rest[:size]
            rest = rest[size + 2 :]
    else:
        body = rest
        while True:
            chunk = conn.recv_some()
            if not chunk:
                break
            body += chunk
        keep_alive = False
    return status, headers, body, keep_alive


def bind_to_interface(s: socket.socket, family: int, iface: str) -> None:
    """Raises OSError when the interface is missing or binding is unsupported: fail closed."""
    if sys.platform.startswith("linux"):
        s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode())
    elif sys.platform in ("darwin", "ios"):
        index = socket.if_nametoindex(iface)
        if family == socket.AF_INET6:
            s.setsockopt(socket.IPPROTO_IPV6, IPV6_BOUND_IF, index)
        else:
            s.setsockopt(socket.IPPROTO_IP, IP_BOUND_IF, index)
    else:
        raise OSError(f"bind_interface is not supported on {sys.platform}")


class HttpClient:
    def __init__(
        self,
        base_url: str,
        *,
        mode: str = "keepalive",
        timeout: float = 20.0,
        bind_interface: str | None = None,
        cafile: str | None = None,
        dns_ttl: float = 300.0,
        user_agent: str = "coldchain/0.1",
    ) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        u = urlsplit(base_url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"bad base url: {base_url}")
        self.https = u.scheme == "https"
        self.host = u.hostname
        self.port = u.port or (443 if self.https else 80)
        self.host_header = self.host if u.port is None else f"{self.host}:{u.port}"
        self.base_path = u.path.rstrip("/")
        self.mode = mode
        self.timeout = timeout
        self.bind_interface = bind_interface
        self.dns_ttl = dns_ttl
        self.user_agent = user_agent
        self._ctx = ssl.create_default_context(cafile=cafile) if self.https else None
        self._conn: _Conn | None = None
        self._session: ssl.SSLSession | None = None
        self._addrs: list[tuple] = []
        self._addrs_at = 0.0
        self.totals = {"requests": 0, "tx_bytes": 0, "rx_bytes": 0, "handshakes": 0, "resumed": 0, "connections": 0}

    def _resolve(self) -> list[tuple]:
        # Resolve once per TTL: every DNS lookup is extra cellular traffic.
        if not self._addrs or time.monotonic() - self._addrs_at > self.dns_ttl:
            infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
            # Prefer IPv4: most IoT APNs hand out IPv4 only.
            self._addrs = sorted(infos, key=lambda i: 0 if i[0] == socket.AF_INET else 1)
            self._addrs_at = time.monotonic()
        return self._addrs

    def _open(self) -> tuple[_Conn, float]:
        t0 = time.monotonic()
        last: Exception | None = None
        for family, socktype, proto, _, addr in self._resolve():
            s = socket.socket(family, socktype, proto)
            try:
                if self.bind_interface:
                    bind_to_interface(s, family, self.bind_interface)
                s.settimeout(self.timeout)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                s.connect(addr)
            except OSError as e:
                s.close()
                last = e
                continue
            conn = _Conn(s)
            try:
                if self.https:
                    assert self._ctx is not None
                    session = self._session if self.mode == "resume" else None
                    conn.start_tls(self._ctx, self.host, session)
            except (OSError, ssl.SSLError) as e:
                conn.close()
                raise TransportError(f"TLS handshake failed: {e}") from e
            self.totals["connections"] += 1
            return conn, (time.monotonic() - t0) * 1000
        self._addrs = []  # force a fresh lookup next time
        raise TransportError(f"connect to {self.host}:{self.port} failed: {last}")

    def post(self, path: str, body: bytes, headers: dict[str, str]) -> Response:
        req_head = [
            f"POST {self.base_path}{path} HTTP/1.1",
            f"Host: {self.host_header}",
            f"User-Agent: {self.user_agent}",
            "Content-Type: application/json",
            f"Content-Length: {len(body)}",
        ]
        if self.mode != "keepalive":
            req_head.append("Connection: close")
        req_head += [f"{k}: {v}" for k, v in headers.items()]
        request = ("\r\n".join(req_head) + "\r\n\r\n").encode("latin-1") + body

        retried = False
        while True:
            t_start = time.monotonic()
            conn = self._conn if self.mode == "keepalive" else None
            reused = conn is not None
            connect_ms = None
            hs_tx = hs_rx = 0
            try:
                if conn is None:
                    conn, connect_ms = self._open()
                    hs_tx, hs_rx = conn.tx, conn.rx
                    tx0, rx0 = 0, 0
                else:
                    tx0, rx0 = conn.tx, conn.rx
                t_send = time.monotonic()
                conn.send(request)
                status, rheaders, rbody, keep = _read_response(conn)
            except (OSError, ssl.SSLError, TransportError) as e:
                if conn is not None:
                    conn.close()
                self._conn = None
                if reused and not retried:
                    # The server closed an idle keep-alive connection: retry once on a new one.
                    # Safe because the batch is idempotent (the server dedupes by seq).
                    retried = True
                    continue
                raise TransportError(str(e)) from e
            t_end = time.monotonic()

            resumed: bool | None = None
            if conn.tls is not None:
                resumed = bool(conn.tls.session_reused) if not reused else None
                if conn.tls.session is not None:
                    self._session = conn.tls.session
            if self.mode == "keepalive" and keep:
                self._conn = conn
            else:
                conn.close()
                self._conn = None

            tx, rx = conn.tx - tx0, conn.rx - rx0
            self.totals["requests"] += 1
            self.totals["tx_bytes"] += tx
            self.totals["rx_bytes"] += rx
            if not reused and self.https:
                self.totals["handshakes"] += 1
                self.totals["resumed"] += int(bool(resumed))
            return Response(
                status=status,
                headers=rheaders,
                body=rbody,
                tx_bytes=tx,
                rx_bytes=rx,
                handshake_tx=hs_tx,
                handshake_rx=hs_rx,
                new_connection=not reused,
                tls_resumed=resumed,
                connect_ms=connect_ms,
                rtt_ms=(t_end - t_send) * 1000,
                total_ms=(t_end - t_start) * 1000,
            )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
