"""Loopback-only stdlib HTTP server for the Memory API v1 (M2).

Remote binding is refused.  Bearer tokens are loaded from a local 0600 file and
the server logs only request id, method, path and status; never bodies, queries
or memory text.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import socket
import stat
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from service import ids
from service.api.app import MemoryAPI, TokenConfigError, TokenRegistry
from service.domain.service import MemoryService
from service.errors import NotFound

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_BODY_BYTES = 2 * 1024 * 1024


class MemoryRequestHandler(BaseHTTPRequestHandler):
    server_version = "MemoryService/0.1"
    protocol_version = "HTTP/1.1"

    def _reject(self, request_id: str, message: str) -> None:
        from service.errors import InvalidRequest

        failure = InvalidRequest(message, request_id=request_id)
        encoded = json.dumps(failure.body(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.close_connection = True
        self._send(
            failure.status_code,
            encoded,
            {"X-Request-Id": request_id, "Connection": "close"},
        )

    def _handle(self) -> None:
        request_id = self.headers.get("X-Request-Id") or ids.request_id()
        if self.headers.get("Transfer-Encoding"):
            self._reject(request_id, "Transfer-Encoding is not supported")
            return
        length_header = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_header)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._reject(request_id, "request body is too large or invalid Content-Length")
            return
        body = self.rfile.read(length) if length else b""
        try:
            response = self.server.api.handle(
                self.command,
                self.path,
                headers={key: value for key, value in self.headers.items()},
                body=body,
                request_id=request_id,
            )
            encoded = response.json_bytes()
            self._send(response.status_code, encoded, response.headers)
        except Exception as exc:  # transport must not leak internals
            from service.errors import DependencyUnavailable

            failure = DependencyUnavailable(
                f"request failed: {type(exc).__name__}", request_id=request_id
            )
            encoded = json.dumps(failure.body(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send(failure.status_code, encoded, {"X-Request-Id": request_id})

    def _send(self, status: int, encoded: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        for key, value in headers.items():
            if key.lower() in ("content-type", "content-length"):
                continue
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(encoded)
        path = urllib.parse.urlsplit(self.path).path
        sys.stderr.write(
            json.dumps(
                {
                    "request_id": headers.get("X-Request-Id", "req_unknown"),
                    "method": self.command,
                    "path": path,
                    "status": status,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        sys.stderr.flush()

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_DELETE(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

    def _method_not_allowed(self) -> None:
        request_id = self.headers.get("X-Request-Id") or ids.request_id()
        failure = NotFound("unknown route", request_id=request_id)
        encoded = json.dumps(failure.body(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(failure.status_code, encoded, {"X-Request-Id": request_id})

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        # Suppress the default request-line logger; _send writes a redacted line.
        return


class MemoryHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], api: MemoryAPI, service: MemoryService | None = None) -> None:
        if address[0] not in LOOPBACK_HOSTS:
            raise ValueError("MemoryHTTPServer refuses to bind a non-loopback address")
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.api = api
        self.service = service
        super().__init__(address, MemoryRequestHandler)


def _read_worker_token_file(path: pathlib.Path) -> str:
    try:
        info = path.stat()
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise TokenConfigError("worker token file permissions must be 0600")
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise TokenConfigError(f"cannot read worker token file: {exc}") from exc
    if len(token) < 16:
        raise TokenConfigError("worker token must be at least 16 characters long")
    return token


def build_server(
    home: pathlib.Path | str,
    tokens: TokenRegistry,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    engine=None,
    worker_token: str | None = None,
    write_gate_path: pathlib.Path | str | None = None,
) -> MemoryHTTPServer:
    if host not in LOOPBACK_HOSTS:
        raise ValueError("service refuses to bind a non-loopback address")
    service = MemoryService.open(home)
    try:
        api = MemoryAPI(
            service, tokens, engine=engine, worker_token=worker_token,
            write_gate_path=write_gate_path,
        )
        server = MemoryHTTPServer((host, port), api, service)
    except BaseException:
        service.close()
        raise
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the independent memory service (loopback only)")
    parser.add_argument("--home", required=True, type=pathlib.Path)
    parser.add_argument("--token-file", required=True, type=pathlib.Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8787, type=int)
    parser.add_argument("--worker-token-file", type=pathlib.Path, default=None)
    parser.add_argument("--hindsight-url", default=os.environ.get("MEMORY_HINDSIGHT_URL") or None)
    parser.add_argument("--write-gate", default=None, help="maintenance write-gate file or window directory")
    args = parser.parse_args(argv)
    try:
        tokens = TokenRegistry.from_file(args.token_file)
        worker_token = _read_worker_token_file(args.worker_token_file) if args.worker_token_file else None
        engine = None
        if args.hindsight_url:
            from adapters.hindsight.http_engine import HindsightHttpEngine
            engine = HindsightHttpEngine(args.hindsight_url)
        server = build_server(args.home, tokens, host=args.host, port=args.port,
                              engine=engine, worker_token=worker_token,
                              write_gate_path=args.write_gate)
    except (TokenConfigError, ValueError, OSError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    host, port = server.server_address[:2]
    url_host = f"[{host}]" if ":" in host else host
    print(json.dumps({"listening": f"http://{url_host}:{port}", "version": "0.1.0.dev0"}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if server.service is not None:
            server.service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
