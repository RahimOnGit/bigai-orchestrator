"""Serialises ChatGPT questions onto one thread that owns the browser.

Playwright's sync API is not thread-safe: every call must come from the thread
that started it. BrowserWorker therefore creates, uses and closes the backend
on a single dedicated thread. HTTP handler threads only enqueue jobs and read
state under a lock, so they never touch Playwright objects.

This module has no Playwright import; the real browser lives in backend.py and
tests plug in a fake backend.
"""
from __future__ import annotations

import queue
import sys
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Callable, Protocol

# Worker statuses
STARTING = "starting"
NEEDS_LOGIN = "needs_login"
READY = "ready"
BUSY = "busy"
ERROR = "error"
CLOSED = "closed"

LOGIN_MESSAGE = (
    "ChatGPT is asking you to log in. Log in in the Chromium window that "
    "opened, then press Retry here."
)


@dataclass
class CheckResult:
    state: str  # "ready" | "login" | "unknown"
    detail: str = ""  # diagnostics, shown to the user when state == "unknown"
    note: str = ""  # optional hint shown next to a ready status


class NeedsLoginError(RuntimeError):
    """Raised by a backend when ChatGPT requires login mid-session."""


class NotReadyError(RuntimeError):
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


class QueueFullError(RuntimeError):
    pass


class Backend(Protocol):
    """What the worker needs from a browser. All calls happen on the worker thread."""

    def is_alive(self) -> bool: ...
    def open(self) -> None: ...
    def check(self) -> CheckResult: ...
    def ask(self, question: str) -> str: ...
    def close(self) -> None: ...


@dataclass
class Job:
    id: str
    question: str
    state: str = "queued"  # queued | running | done | error
    answer: str | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class BrowserWorker:
    def __init__(
        self,
        backend_factory: Callable[[], Backend],
        max_pending: int = 5,
        keep_jobs: int = 50,
        fresh_browser: bool = False,
    ):
        self._backend_factory = backend_factory
        self._backend: Backend | None = None
        self._max_pending = max_pending
        self._keep_jobs = keep_jobs
        self._fresh_browser = fresh_browser
        self._browser_used = False

        self._commands: queue.Queue[tuple[str, Job | None]] = queue.Queue()
        self._lock = threading.Lock()  # guards everything below
        self._status = STARTING
        self._message = "Starting…"
        self._note = ""
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._pending = 0  # queued + running questions
        self._current_job_id: str | None = None

        self._thread = threading.Thread(
            target=self._run, name="browser-worker", daemon=True
        )

    # ---- called from any thread ----
    def start(self) -> None:
        self._thread.start()
        self._commands.put(("connect", None))

    def stop(self, timeout: float = 30.0) -> None:
        self._commands.put(("stop", None))
        self._thread.join(timeout)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "status": self._status,
                "message": self._message,
                "note": self._note,
                "pending": self._pending,
                "current_job": self._current_job_id,
            }

    def get_job(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.to_dict() if job else None

    def submit(self, question: str) -> dict:
        with self._lock:
            if self._status not in (READY, BUSY):
                raise NotReadyError(self._status, self._message)
            if self._pending >= self._max_pending:
                raise QueueFullError(
                    f"{self._pending} questions are already waiting; "
                    "wait for one to finish."
                )
            job = Job(id=uuid.uuid4().hex, question=question)
            self._jobs[job.id] = job
            self._trim_jobs()
            self._pending += 1
            data = job.to_dict()
        self._commands.put(("ask", job))
        return data

    def retry(self) -> bool:
        """Re-check login / reopen the browser. Only valid after a problem."""
        with self._lock:
            if self._status not in (NEEDS_LOGIN, ERROR):
                return False
            self._status = STARTING
            self._message = "Re-checking ChatGPT…"
        self._commands.put(("connect", None))
        return True

    # ---- worker thread only ----
    def _run(self) -> None:
        try:
            while True:
                cmd, payload = self._commands.get()
                if cmd == "stop":
                    break
                try:
                    if cmd == "connect":
                        self._connect()
                    elif cmd == "ask" and payload is not None:
                        self._run_job(payload)
                except Exception as exc:  # safety net: keep the thread alive
                    traceback.print_exc()
                    if cmd == "ask" and payload is not None:
                        self._finish_job(payload, error=f"Internal error: {_describe(exc)}")
                    self._set_status(ERROR, f"Internal error: {_describe(exc)}")
        finally:
            self._shutdown_backend()
            self._set_status(CLOSED, "Stopped.")

    def _connect(self) -> None:
        self._set_status(STARTING, "Opening ChatGPT and checking login state…", note="")
        try:
            if not self._backend_alive():
                self._shutdown_backend()
                backend = self._backend_factory()
                self._backend = backend
                self._browser_used = False
                backend.open()
            assert self._backend is not None
            result = self._backend.check()
        except Exception as exc:
            traceback.print_exc()
            self._set_status(ERROR, f"Could not open ChatGPT. {_describe(exc)}")
            return

        if result.state == "ready":
            self._set_status(READY, "Ready.", note=result.note)
        elif result.state == "login":
            self._set_status(NEEDS_LOGIN, LOGIN_MESSAGE)
        else:
            self._set_status(
                ERROR,
                result.detail or "The ChatGPT composer did not appear. "
                "Check the browser window, then press Retry.",
            )

    def _run_job(self, job: Job) -> None:
        # If the browser window was closed since the last question, reopen it
        # *before* sending anything, so a question is never half-sent.
        with self._lock:
            was_ready = self._status == READY
        reopen = was_ready and (
            not self._backend_alive()
            or (self._fresh_browser and self._browser_used)
        )
        if reopen:
            self._shutdown_backend()
            self._connect()  # ends in READY, NEEDS_LOGIN or ERROR

        with self._lock:
            runnable = self._status == READY
            reason = self._message
            if runnable:
                self._status = BUSY
                self._message = "Waiting for ChatGPT’s answer…"
                self._current_job_id = job.id
                job.state = "running"
                job.started_at = time.time()
        if not runnable:
            self._finish_job(job, error=f"Not sent. {reason}")
            return

        try:
            if self._backend is None:
                raise RuntimeError("Browser backend is not open.")
            self._browser_used = True
            answer = self._backend.ask(job.question)
        except NeedsLoginError as exc:
            self._finish_job(job, error=str(exc))
            self._set_status(NEEDS_LOGIN, LOGIN_MESSAGE)
            return
        except Exception as exc:
            backend_alive = self._backend_alive()
            if backend_alive:
                traceback.print_exc()
            else:
                print(
                    f"Browser went away during the question: {_describe(exc)}",
                    file=sys.stderr,
                )
            self._finish_job(job, error=_describe(exc))
            if backend_alive:
                self._set_status(READY, "Ready.")
            else:
                self._set_status(
                    ERROR,
                    "The ChatGPT browser window is no longer available. "
                    "Press Retry to reopen it.",
                )
            return

        if not answer or not answer.strip():
            self._finish_job(job, error="ChatGPT returned an empty answer.")
        else:
            self._finish_job(job, answer=answer)
        self._set_status(READY, "Ready.")

    def _backend_alive(self) -> bool:
        if self._backend is None:
            return False
        try:
            return bool(self._backend.is_alive())
        except Exception:
            return False

    def _shutdown_backend(self) -> None:
        backend, self._backend = self._backend, None
        if backend is None:
            return
        try:
            backend.close()
        except Exception:
            traceback.print_exc()

    # ---- helpers (take the lock themselves; never call while holding it) ----
    def _set_status(self, status: str, message: str, note: str | None = None) -> None:
        with self._lock:
            self._status = status
            self._message = message
            if note is not None:
                self._note = note
            if status != BUSY:
                self._current_job_id = None

    def _finish_job(
        self, job: Job, answer: str | None = None, error: str | None = None
    ) -> None:
        with self._lock:
            if job.state in ("done", "error"):
                return
            job.answer = answer
            job.error = error
            job.state = "error" if error is not None else "done"
            job.finished_at = time.time()
            self._pending = max(0, self._pending - 1)

    def _trim_jobs(self) -> None:  # call with the lock held
        for job_id in list(self._jobs):
            if len(self._jobs) <= self._keep_jobs:
                break
            if self._jobs[job_id].state in ("done", "error"):
                del self._jobs[job_id]