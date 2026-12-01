#!/usr/bin/env python3
"""ccode_gateway.py - local OpenAI-compatible gateway in front of api.ccode.si.

Why it exists: the upstream refuses a free-plan key unless the request looks
like it came from the CCode app, and the only thing it checks is the
User-Agent. Harnesses cannot always set a header, so this sits in between and
adds it.

What it does, and nothing more:
    - accepts OpenAI Chat Completions from a local client
    - forwards it upstream with the client's own credentials replaced by yours
    - relays the stream byte by byte, never buffering a whole answer
    - keeps the upstream key off the wire toward the client

Endpoints
    POST /v1/chat/completions    OpenAI Chat Completions (stream + non-stream)
    GET  /v1/models              the free models, listed under their plain names
    GET  /healthz                liveness, no upstream call

Configuration (environment)
    CCODE_UPSTREAM_KEY   required. The sk-lg-... key from app.ccode.si/keys.
    CCODE_GATEWAY_TOKEN  optional. If set, clients must send this as
                         `Authorization: Bearer ...` or `x-api-key: ...`, so the
                         upstream key never has to be handed to a harness.
    CCODE_GATEWAY_PORT   optional. Default 8788.
    CCODE_UPSTREAM_UA    optional. Default "Bun/1.4.2". This single value is
                         what the upstream's free-plan gate looks at.

Run
    set CCODE_UPSTREAM_KEY=sk-lg-...
    python ccode_gateway.py

Then point a harness at http://127.0.0.1:8788/v1 with any model from the list.

Security: binds to 127.0.0.1 only. It is a credential holder, not a service.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = "api.ccode.si"
DEFAULT_UA = "Bun/1.4.2"
BIND = "127.0.0.1"

# Headers a client may send that we deliberately drop rather than relay.
# hop-by-hop ones would corrupt the proxied connection; the rest would
# fight with our own values.
DROP_REQUEST_HEADERS = {
    "host", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailers", "transfer-encoding",
    "upgrade", "content-length", "authorization", "x-api-key",
    "accept-encoding",
}
DROP_RESPONSE_HEADERS = {
    "connection", "keep-alive", "transfer-encoding", "content-length",
    "content-encoding",
}

CHUNK = 65536
UPSTREAM_TIMEOUT = 600

# A request body above this is refused rather than read. Nothing a harness
# sends legitimately comes close; this only stops a declared size from
# turning into an unbounded allocation.
MAX_BODY_BYTES = 64 * 1024 * 1024

# How long a client may sit idle mid-request before the connection is dropped.
# Without it a half-sent request holds its thread and its buffer forever.
CLIENT_TIMEOUT = 120

# Only these paths are proxied. Matching a prefix let anything starting with
# /v1 reach the upstream, so /v1/messages went out even though this gateway
# speaks OpenAI only.
ROUTED_PATHS = {"/v1/chat/completions", "/v1/models", "/v1/models/"}


def is_routed(path: str) -> bool:
    """True when the request path is one this gateway serves.

    The query string is dropped first: /v1/models?limit=100 is the same
    endpoint, and testing the raw path sent it upstream unrewritten.
    """
    return path.split("?", 1)[0].rstrip("/") in {p.rstrip("/") for p in ROUTED_PATHS}

# The upstream lists every model twice: once under a plain name and once with a
# "-free" suffix. On a free-plan key both are the same model at the same price,
# and both are accepted, so for requests the suffix is irrelevant. It matters
# only in the model list, where showing it twice makes a client's picker
# confusing; /v1/models below reports the free set under the plain names.
FREE_SUFFIX = "-free"


def log(msg: str) -> None:
    """One line per event, to stderr. Never includes credentials or bodies."""
    sys.stderr.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    sys.stderr.flush()


def safe_path(path: str) -> str:
    """The request path with the query string removed.

    A harness may put its key in the query, and the log line is the first thing
    a user copies when reporting a problem, so the query never goes in it.
    """
    return path.split("?", 1)[0]


def upstream_ua(raw: str | None = None) -> str:
    """The User-Agent to send upstream, never empty.

    An empty value would go out as `User-Agent:` and the upstream treats that
    exactly like a foreign client: an empty model list instead of an error.
    A misconfigured variable must not be able to close the gate, so a blank
    value falls back to the default rather than being sent.
    """
    value = (raw if raw is not None else os.environ.get("CCODE_UPSTREAM_UA", "")).strip()
    return value or DEFAULT_UA


def build_upstream_headers(client_items, length: int) -> dict:
    """Assemble the header dict sent upstream.

    Case handling is the whole point of this function. HTTP header names are
    case-insensitive, but Python's parser keeps the casing it was given, so a
    client sending `user-agent` and us adding `User-Agent` produces two headers
    with the same name, and the upstream honours the client's. Every name is
    therefore lower-cased on the way in, which makes a duplicate impossible
    because the result is a dict keyed by the lower-cased name.

    Our own headers are written last, so they always win over a client's copy.
    """
    headers: dict[str, str] = {}
    for name, value in client_items:
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        key = name.strip().lower()
        if not key or key in DROP_REQUEST_HEADERS:
            continue
        # A header name with whitespace inside is malformed and would be
        # rejected on the wire; dropping it keeps the request valid.
        if any(ch.isspace() for ch in key):
            continue
        # A value carrying CR/LF could forge a header. http.client refuses to
        # send one, which would turn this request into a 500; dropping the
        # header is the smaller surprise.
        if "\r" in value or "\n" in value:
            continue
        headers[key] = value

    key = os.environ.get("CCODE_UPSTREAM_KEY", "").strip()
    if key:
        headers["authorization"] = f"Bearer {key}"
    headers["accept-encoding"] = "identity"  # keep the stream readable
    if length:
        headers["content-length"] = str(length)
    headers["user-agent"] = upstream_ua()
    return headers


def free_only(catalog: dict) -> dict:
    """Reduce the upstream model list to the free set, under plain names.

    Entries are paired by dropping the suffix: `glm-5.3-free` is reported as
    `glm-5.3`, because that is the name a client should send. When an entry has
    no free counterpart it is dropped, which is how the paid Claude/GPT models
    disappear on a free key.
    """
    if not isinstance(catalog, dict):
        raise ValueError(f"model list is a {type(catalog).__name__}, not an object")
    entries = catalog.get("data")
    if not isinstance(entries, list):
        raise ValueError("model list has no 'data' array")
    entries = [m for m in entries if isinstance(m, dict)]
    free_ids = {str(m.get("id", ""))[: -len(FREE_SUFFIX)]
                for m in entries
                if str(m.get("id", "")).endswith(FREE_SUFFIX)}
    kept = []
    for model in entries:
        mid = str(model.get("id", ""))
        if mid.endswith(FREE_SUFFIX):
            continue
        if mid not in free_ids:
            continue
        entry = dict(model)
        entry["id"] = mid
        entry.pop("free", None)
        kept.append(entry)
    out = dict(catalog)
    out["data"] = kept
    return out


class GatewayServer(ThreadingHTTPServer):
    """Refuse to share a port.

    HTTPServer sets SO_REUSEADDR, which on Windows lets a second process bind
    an address another already owns: two windows both print "listening" and
    requests go to whichever one won, silently. Turning the option off makes
    the second start fail with a message instead.
    """

    allow_reuse_address = False


class Gateway(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ccode-gateway"
    sys_version = ""

    # A client that opens a connection and then goes quiet must not hold a
    # thread and a buffer forever. This is the idle timeout on the client
    # socket, applied by socketserver before each request is read.
    timeout = CLIENT_TIMEOUT

    # ---------- plumbing ----------

    def _client_authorised(self) -> bool | str:
        """True when the client may proceed; a string on refusal."""
        # Compared stripped on both sides: a value pasted with a trailing space
        # used to lock the gateway out while the log still said token-check=on.
        expected = (os.environ.get("CCODE_GATEWAY_TOKEN") or "").strip()
        if not expected:
            return True
        sent = self.headers.get("Authorization", "")
        if sent.lower().startswith("bearer "):
            sent = sent[7:].strip()
        else:
            sent = self.headers.get("x-api-key", "").strip()
        if not sent or sent != expected:
            return "invalid gateway token"
        return True

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_object(self, status: int, message: str, code: str) -> None:
        """Errors in the OpenAI shape, so a client's own error type is right."""
        self._send_json(status, {"error": {"message": message, "type": "gateway_error", "code": code}})

    def log_message(self, fmt: str, *args) -> None:  # silence the default logger
        pass

    def handle_one_request(self) -> None:
        """A client hanging up mid-keep-alive is normal, not an error.

        Without this, every client that closes a reused connection leaves a
        traceback in the log, which would hide a real failure among the noise.
        ConnectionAbortedError is Windows' own way of saying the same thing
        and is not a subclass of ConnectionResetError, so it is named here too.
        """
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    def _read_body(self) -> bytes | str:
        """Read the request body, honouring both framing styles.

        Returns the bytes, or a string when the body cannot be read at all and
        a complete answer should be sent instead of guessing.
        """
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            return self._read_chunked()

        raw = (self.headers.get("Content-Length") or "").strip()
        if not raw:
            return b""
        try:
            length = int(raw)
        except ValueError:
            return "Content-Length is not a number"
        if length < 0:
            return "Content-Length is negative"
        if length > MAX_BODY_BYTES:
            return f"request body is larger than {MAX_BODY_BYTES} bytes"
        if not length:
            return b""
        data = self.rfile.read(length)
        # A short read means the client promised more than it sent. Saying so
        # beats handing the upstream a truncated body that fails as bad JSON.
        if len(data) != length:
            return "request body ended before its declared length"
        return data

    def _read_chunked(self) -> bytes | str:
        """Decode a chunked body. Dropping it silently would send the upstream
        an empty request and return a plausible but wrong answer."""
        chunks = []
        total = 0
        while True:
            line = self.rfile.readline(1024)
            if not line:
                return "chunked body ended unexpectedly"
            try:
                size = int(line.split(b";")[0].strip(), 16)
            except ValueError:
                return "chunked body has a malformed size line"
            if size == 0:
                # Consume any trailers up to the blank line.
                while True:
                    trailer = self.rfile.readline(1024)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            total += size
            if total > MAX_BODY_BYTES:
                return f"request body is larger than {MAX_BODY_BYTES} bytes"
            piece = self.rfile.read(size)
            if len(piece) != size:
                return "chunked body ended early"
            chunks.append(piece)
            self.rfile.read(2)  # the CRLF that ends a chunk
        return b"".join(chunks)

    def _json_body(self, body: bytes) -> dict | str:
        """Parse the body as a JSON object, or say why it is not one."""
        if not body:
            return {}
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return f"request body is not valid JSON: {exc}"
        if not isinstance(parsed, dict):
            return f"request body must be a JSON object, not {type(parsed).__name__}"
        return parsed

    # ---------- routing ----------

    def _drain_body(self) -> str | None:
        """Discard any body a GET or HEAD carries.

        A GET with a body is unusual but legal, and a client that sends one on
        a kept-alive connection would otherwise have those bytes read as the
        next request line, producing a 501 about its own JSON.
        """
        body = self._read_body()
        return body if isinstance(body, str) else None

    def do_GET(self) -> None:
        problem = self._drain_body()
        if problem:
            self._send_error_object(400, problem, "invalid_request")
            return
        if self.path == "/healthz":
            self._send_json(200, {"ok": True, "upstream": UPSTREAM_HOST})
            return
        ok = self._client_authorised()
        if ok is not True:
            self._send_error_object(401, ok, "invalid_gateway_token")
            return
        if is_routed(self.path):
            self._proxy(method="GET", body=b"")
            return
        self._send_error_object(404, f"no route for {self.path}", "not_found")

    def do_HEAD(self) -> None:
        problem = self._drain_body()
        if problem:
            self._send_error_object(400, problem, "invalid_request")
            return
        # A liveness check over HEAD is ordinary; answer it without a body.
        if self.path.split("?", 1)[0].rstrip("/") == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_error_object(501, f"HEAD is not supported for {self.path}", "method_not_supported")

    def do_OPTIONS(self) -> None:
        self._method_not_allowed()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

    def do_TRACE(self) -> None:
        self._method_not_allowed()

    def _method_not_allowed(self) -> None:
        problem = self._drain_body()
        if problem:
            self._send_error_object(400, problem, "invalid_request")
            return
        # The base class would answer these with an HTML page, which a client
        # parsing OpenAI errors cannot read.
        self._send_error_object(405, f"{self.command} is not supported here",
                                "method_not_allowed")

    def do_POST(self) -> None:
        # The body is read before any early return. An unread body left in the
        # socket is parsed as the next request on a kept-alive connection, and
        # the client sees a 400 about its own JSON instead of its answer.
        body = self._read_body()
        if isinstance(body, str):
            self._send_error_object(400, body, "invalid_request")
            return

        ok = self._client_authorised()
        if ok is not True:
            self._send_error_object(401, ok, "invalid_gateway_token")
            return
        if not is_routed(self.path):
            self._send_error_object(404, f"no route for {self.path}", "not_found")
            return

        parsed = self._json_body(body)
        if isinstance(parsed, str):
            self._send_error_object(400, parsed, "invalid_json")
            return

        self._proxy(method="POST", body=body)

    # ---------- the proxy itself ----------

    def _upstream_headers(self, length: int) -> dict:
        return build_upstream_headers(self.headers.items(), length)

    def _proxy(self, method: str, body: bytes) -> None:
        started = time.time()
        path = self.path
        headers = self._upstream_headers(len(body))

        conn = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=UPSTREAM_TIMEOUT)
        try:
            try:
                conn.request(method, path, body=body or None, headers=headers)
                upstream = conn.getresponse()
            except (socket.timeout, OSError, http.client.HTTPException) as exc:
                log(f"{method} {safe_path(path)} upstream-unreachable {exc!r}")
                self._send_error_object(502, f"upstream request failed: {exc}", "upstream_unreachable")
                return

            status = upstream.status
            ctype = upstream.getheader("Content-Type", "")

            # The model list is the one response we rewrite rather than relay.
            if method == "GET" and path.split("?", 1)[0].rstrip("/").endswith("/models") and status == 200:
                self._relay_models(upstream, method, path, started)
                return

            # Trust the upstream's own content type over the request's wish:
            # a JSON answer was being labelled as a stream because the client
            # asked for one.
            stream_out = ctype.startswith("text/event-stream")

            if stream_out:
                self._relay_stream(upstream, status, method, path, started)
            else:
                self._relay_buffered(upstream, status, method, path, started, ctype)
        finally:
            conn.close()

    def _relay_stream(self, upstream, status: int, method: str, path: str, started: float) -> None:
        """Head off the client immediately, then copy the stream as it arrives.

        read1() returns as soon as any bytes are available instead of waiting
        for a full buffer, which is what keeps token-by-token output intact.
        """
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        for name, value in upstream.getheaders():
            lname = name.lower()
            if lname.startswith("x-ratelimit") or lname.startswith("x-ccode"):
                self.send_header(name, value)
        self.end_headers()

        sent = 0
        self.close_connection = True
        try:
            while True:
                chunk = upstream.read1(CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
                sent += len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            log(f"{method} {safe_path(path)} client-disconnected after {sent}B")
            return
        except (socket.timeout, OSError) as exc:
            log(f"{method} {safe_path(path)} stream-failed after {sent}B {exc!r}")
            return
        log(f"{method} {safe_path(path)} {status} stream {sent}B {time.time() - started:.2f}s")

    def _relay_models(self, upstream, method: str, path: str, started: float) -> None:
        try:
            catalog = json.loads(upstream.read())
            filtered = free_only(catalog)
        except (socket.timeout, OSError, http.client.HTTPException,
                json.JSONDecodeError, ValueError) as exc:
            self._send_error_object(502, f"could not read the model list: {exc}",
                                    "upstream_bad_models")
            return
        body = json.dumps(filtered).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        log(f"{method} {safe_path(path)} 200 {len(body)}B {len(filtered['data'])} free models"
            f" {time.time() - started:.2f}s")

    def _relay_buffered(self, upstream, status: int, method: str, path: str,
                        started: float, ctype: str) -> None:
        try:
            payload = upstream.read()
        except (socket.timeout, OSError, http.client.HTTPException) as exc:
            self._send_error_object(502, f"upstream read failed: {exc}", "upstream_read_failed")
            return

        self.send_response(status)
        seen: set[str] = set()
        for name, value in upstream.getheaders():
            lname = name.lower()
            # Date and Server are written by send_response already; relaying the
            # upstream's copy would put the header on the wire twice.
            if lname in DROP_RESPONSE_HEADERS or lname in seen or lname in {"date", "server"}:
                continue
            seen.add(lname)
            self.send_header(name, value)
        if "content-type" not in seen:
            self.send_header("Content-Type", ctype or "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()
        log(f"{method} {safe_path(path)} {status} {len(payload)}B {time.time() - started:.2f}s")


def main() -> int:
    # A key of spaces passed the old check and then sent no Authorization at
    # all, so the failure only showed up as an empty model list later.
    if not os.environ.get("CCODE_UPSTREAM_KEY", "").strip():
        log("CCODE_UPSTREAM_KEY is not set; refusing to start")
        return 2

    raw_port = os.environ.get("CCODE_GATEWAY_PORT", "8788").strip()
    try:
        port = int(raw_port)
    except ValueError:
        log(f"CCODE_GATEWAY_PORT is not a number: {raw_port!r}")
        return 2
    if not 1 <= port <= 65535:
        log(f"CCODE_GATEWAY_PORT must be between 1 and 65535, got {port}")
        return 2

    guarded = "on" if os.environ.get("CCODE_GATEWAY_TOKEN") else "off"

    try:
        server = GatewayServer((BIND, port), Gateway)
    except OSError as exc:
        log(f"cannot listen on {BIND}:{port}: {exc}. "
            f"Another program may already use it; set CCODE_GATEWAY_PORT to another number.")
        return 2
    server.daemon_threads = True

    # Report the header actually sent, not the raw variable: a blank value
    # falls back to the default and the log used to claim otherwise.
    log(f"listening on http://{BIND}:{port}/v1  upstream={UPSTREAM_HOST}  "
        f"ua={upstream_ua()}  token-check={guarded}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("stopped")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
