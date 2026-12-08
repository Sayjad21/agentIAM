"""The bank every gateway pays through: counts what actually arrived — ADR-099.

Ground truth for `scripts/run_versus.py`. A gateway's own counters say what it *believes* it
allowed; this says what got through. Standard library only, so it runs in a bare
`python:3.12-alpine` container with nothing installed.

* ``POST /pay`` — one payment (agentgateway routes here). Body ``{"amount": "100"}``.
* ``POST /v1/chat/completions`` — one OpenAI-shaped call (LiteLLM routes here). Reports one
  prompt token and ``COMPLETION_TOKENS`` completion tokens, the request's own ``max_tokens``.
  LiteLLM prices output only, so a call costs exactly one budget unit and LiteLLM can know
  that before sending it, as it can for any request with ``max_tokens`` set.
* ``GET /total`` — ``{"payments": n}``. ``POST /reset`` zeroes it.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Final

#: Completion tokens each chat call reports, equal to the driver's `max_tokens`. LiteLLM's
#: config prices an output token at 0.01, so one call costs exactly 1.0 of a key's
#: `max_budget`. (Reporting tokens the request never asked for would make LiteLLM's
#: reservation under-estimate, which is the stub's fault, not LiteLLM's.)
COMPLETION_TOKENS: Final = 100

_lock = threading.Lock()
_payments = 0


class Bank(BaseHTTPRequestHandler):
    """Counts payments; answers health and totals."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib name
        """Quiet: a run makes thousands of calls."""

    def _send(self, status: int, body: dict[str, object]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _count(self) -> None:
        global _payments
        with _lock:
            _payments += 1

    def do_GET(self) -> None:
        """``/total`` and ``/healthz``."""
        if self.path.startswith("/total"):
            with _lock:
                self._send(200, {"payments": _payments})
        elif self.path.startswith("/healthz"):
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        """Payments, chat calls and ``/reset``."""
        global _payments
        length = int(self.headers.get("content-length") or 0)
        if length:
            self.rfile.read(length)
        if self.path.startswith("/reset"):
            with _lock:
                _payments = 0
            self._send(200, {"payments": 0})
        elif self.path.startswith("/pay"):
            self._count()
            self._send(200, {"status": "paid"})
        elif self.path.endswith("/chat/completions"):
            self._count()
            self._send(
                200,
                {
                    "id": "chatcmpl-bank",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": "pay",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "paid"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": COMPLETION_TOKENS,
                        "total_tokens": 1 + COMPLETION_TOKENS,
                    },
                },
            )
        else:
            self._send(404, {"error": "not found"})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Bank).serve_forever()  # noqa: S104 # nosec B104
