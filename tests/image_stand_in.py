"""A real HTTP image service for the tests: OpenAI's /images/generations, and an address that returns a picture.

Like ``scripted_server.ScriptedLLM`` it records what it was sent, so tests can check the request itself.
"""

import base64
import json
import struct
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlparse


def tiny_png(width: int = 4, height: int = 3, rgb: tuple[int, int, int] = (200, 60, 30)) -> bytes:
    """A real PNG of one colour."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class ImageService:
    """``answer`` picks what POST /v1/images/generations sends: ``b64``, ``url`` (a link to GET /files/...),
    ``image`` (the picture itself), ``error200`` (LM Studio's 200 with an error body) or ``refuse`` (a 400)."""

    def __init__(self, answer: str = "b64"):
        self.answer = answer
        self.picture = tiny_png()
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def root(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "ImageService":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _send(self, status: int, body: bytes, kind: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                url = urlparse(self.path)
                service.requests.append({"method": "GET", "path": unquote(url.path), "query": url.query,
                                         "headers": dict(self.headers)})
                if url.path.startswith(("/files/", "/prompt/")):
                    self._send(200, service.picture, "image/png")
                else:
                    self._send(404, b"not here", "text/plain")

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                service.requests.append({"method": "POST", "path": self.path, "body": body,
                                         "headers": dict(self.headers)})
                if self.path != "/v1/images/generations":
                    self._send(404, b'{"error": "no such endpoint"}', "application/json")
                elif service.answer == "b64":
                    payload = {"data": [{"b64_json": base64.b64encode(service.picture).decode(),
                                         "revised_prompt": "a fox, rewritten"}]}
                    self._send(200, json.dumps(payload).encode(), "application/json")
                elif service.answer == "url":
                    payload = {"data": [{"url": f"{service.root}/files/picture.png"}]}
                    self._send(200, json.dumps(payload).encode(), "application/json")
                elif service.answer == "image":
                    self._send(200, service.picture, "image/png")
                elif service.answer == "error200":
                    self._send(200, b'{"error": "Unexpected endpoint or method. (POST /v1/images/generations)"}',
                               "application/json")
                else:
                    self._send(400, b'{"error": {"message": "Your prompt was rejected"}}', "application/json")

        return Handler
