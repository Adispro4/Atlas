"""A stand-in for the server of Telegram, for tests. It runs in a thread of the test process."""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeTelegram:
    """Keeps every call. It answers 200, unless answers are lined up with ``answer()``."""

    def __init__(self, port: int = 0) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        """Path and body of every request."""
        self.updates: list[dict[str, Any]] = []
        """What ``getUpdates`` returns."""
        self.open = threading.Event()
        """While it is clear, no request is answered."""
        self.open.set()
        self._answers: deque[tuple[int, dict[str, Any]]] = deque()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - the name that http.server calls
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                fake.calls.append((self.path, json.loads(body) if body else {}))
                fake.open.wait(30)
                status, said = fake._answers.popleft() if fake._answers else (200, {"ok": True})
                if status == 200 and self.path.endswith("/getUpdates"):
                    said = {"ok": True, "result": fake.updates}
                data = json.dumps(said).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except ConnectionError:
                    pass  # the caller has given up

            do_GET = do_POST  # noqa: N815 - the same

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def answer(self, status: int, **said: Any) -> None:
        """Line up the answer to one request."""
        self._answers.append((status, said))

    @property
    def texts(self) -> list[str]:
        return [body["text"] for path, body in list(self.calls) if path.endswith("/sendMessage")]

    def wait_for(self, count: int, seconds: float = 10.0) -> list[str]:
        """The texts, once at least *count* messages have arrived."""
        end = time.monotonic() + seconds
        while len(self.texts) < count:
            assert time.monotonic() < end, f"expected {count} messages, got {self.texts}"
            time.sleep(0.01)
        return self.texts

    def close(self) -> None:
        self.open.set()
        self._server.shutdown()
        self._server.server_close()
