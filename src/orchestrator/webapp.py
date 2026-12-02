"""Local web UI for the orchestrator.

Run from the project root:  python -m orchestrator.webapp [--port 8765]

Uses only the standard library. The server is bound to 127.0.0.1 and rejects
requests whose Host/Origin headers are not local, so other websites open in your
browser cannot drive your ChatGPT session (CSRF / DNS rebinding).
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .worker import BrowserWorker, NotReadyError, QueueFullError

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 64 * 1024
MAX_QUESTION_CHARS = 8000
INDEX_PATH = Path(__file__).parent / "static" / "index.html"


class _HttpError(Exception):
    def __init__(self, code: int, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


class AppServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], worker: BrowserWorker):
        super().__init__(address, Handler)
        self.worker = worker

    def allowed_hosts(self) -> set[str]:
        port = self.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}


class Handler(BaseHTTPRequestHandler):
    server: AppServer

    def log_message(self, format, *args):  # silence per-request logging (UI polls)
        pass

    # ---- plumbing ----
    def do_GET(self):
        self._dispatch(self._get)

    def do_POST(self):
        self._dispatch(self._post)

    def _dispatch(self, fn):
        try:
            self._guard()
            fn()
        except _HttpError as err:
            self._json(err.code, {"error": err.message, **err.extra})
        except Exception as exc:
            traceback.print_exc()
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _guard(self) -> None:
        allowed = self.server.allowed_hosts()
        if (self.headers.get("Host") or "").lower() not in allowed:
            raise _HttpError(403, "Forbidden: unexpected Host header.")
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() not in {f"http://{h}" for h in allowed}:
            raise _HttpError(403, "Forbidden: cross-origin request.")

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload) -> None:
        self._send(code, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise _HttpError(411, "Content-Length header is required.")
        if length < 0 or length > MAX_BODY_BYTES:
            raise _HttpError(413, "Request body too large.")
        try:
            data = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _HttpError(400, "Body must be valid JSON.")
        if not isinstance(data, dict):
            raise _HttpError(400, "Body must be a JSON object.")
        return data

    # ---- routes ----
    def _get(self) -> None:
        path = urlsplit(self.path).path
        worker = self.server.worker
        if path == "/":
            self._send(200, INDEX_PATH.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/status":
            self._json(200, worker.snapshot())
        elif path.startswith("/api/jobs/"):
            job = worker.get_job(path[len("/api/jobs/"):])
            if job is None:
                raise _HttpError(404, "Unknown job id.")
            self._json(200, job)
        else:
            raise _HttpError(404, "Not found.")

    def _post(self) -> None:
        # Requiring a JSON content type forces a CORS preflight for cross-site
        # requests, which this server never approves.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise _HttpError(415, "Content-Type must be application/json.")

        path = urlsplit(self.path).path
        worker = self.server.worker
        if path == "/api/ask":
            question = self._read_json().get("question")
            if not isinstance(question, str) or not question.strip():
                raise _HttpError(400, "Enter a question first.")
            question = question.strip()
            if len(question) > MAX_QUESTION_CHARS:
                raise _HttpError(400, f"Question is too long (max {MAX_QUESTION_CHARS} characters).")
            try:
                job = worker.submit(question)
            except NotReadyError as exc:
                raise _HttpError(409, str(exc), status=exc.status)
            except QueueFullError as exc:
                raise _HttpError(429, str(exc))
            self._json(202, job)
        elif path == "/api/retry":
            if not worker.retry():
                raise _HttpError(409, "Retry is only available after a login prompt or an error.")
            self._json(202, worker.snapshot())
        else:
            raise _HttpError(404, "Not found.")


def create_server(worker: BrowserWorker, port: int = DEFAULT_PORT, host: str = HOST) -> AppServer:
    return AppServer((host, port), worker)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local web UI for the ChatGPT browser orchestrator.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port on {HOST} (default {DEFAULT_PORT})")
    parser.add_argument(
        "--fresh-browser",
        action="store_true",
        help="reopen Chromium before each question after the first",
    )
    args = parser.parse_args(argv)

    from .backend import PlaywrightBackend  # imported late: pulls in Playwright

    worker = BrowserWorker(PlaywrightBackend, fresh_browser=args.fresh_browser)
    try:
        server = create_server(worker, args.port)  # bind before launching the browser
    except OSError as exc:
        print(f"Cannot listen on {HOST}:{args.port}: {exc}", file=sys.stderr)
        return 1

    worker.start()
    print(f"Orchestrator app: http://{HOST}:{server.server_address[1]}/   (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down…")
    finally:
        server.server_close()
        worker.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())