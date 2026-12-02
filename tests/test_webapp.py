"""Worker + HTTP tests using a fake backend: no browser, no ChatGPT requests."""
import http.client
import json
import threading
import time

import pytest

from orchestrator.webapp import create_server
from orchestrator.worker import (
    BrowserWorker,
    CheckResult,
    NeedsLoginError,
    NotReadyError,
    QueueFullError,
)


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition not met within timeout")


class FakeBackend:
    def __init__(self, checks=("ready",), answer="42", ask_error=None,
                 ask_delay=0.0, gate=None, die_on_ask=False, open_error=None):
        self._checks = list(checks)
        self.answer = answer
        self.ask_error = ask_error
        self.ask_delay = ask_delay
        self.gate = gate
        self.die_on_ask = die_on_ask
        self.open_error = open_error
        self.alive = False
        self.open_calls = 0
        self.closed = False
        self.questions = []
        self.threads = set()
        self.max_active = 0
        self._active = 0
        self._guard = threading.Lock()

    def is_alive(self):
        return self.alive

    def open(self):
        self.threads.add(threading.get_ident())
        self.open_calls += 1
        if self.open_error:
            raise self.open_error
        self.alive = True
        self.closed = False

    def check(self):
        self.threads.add(threading.get_ident())
        state = self._checks.pop(0) if len(self._checks) > 1 else self._checks[0]
        return CheckResult(state, detail="diagnostics text" if state == "unknown" else "")

    def ask(self, question):
        self.threads.add(threading.get_ident())
        with self._guard:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            if self.gate is not None:
                assert self.gate.wait(5), "gate never released"
            if self.ask_delay:
                time.sleep(self.ask_delay)
            if self.die_on_ask:
                self.alive = False
            if self.ask_error is not None:
                raise self.ask_error
            self.questions.append(question)
            return self.answer
        finally:
            with self._guard:
                self._active -= 1

    def close(self):
        self.threads.add(threading.get_ident())
        self.alive = False
        self.closed = True


@pytest.fixture
def make_worker():
    workers = []

    def _make(backend, **kwargs):
        worker = BrowserWorker(lambda: backend, **kwargs)
        worker.start()
        workers.append(worker)
        return worker

    yield _make
    for worker in workers:
        worker.stop(timeout=5)


def status_of(worker):
    return worker.snapshot()["status"]


# ---------------- worker ----------------
def test_becomes_ready_and_answers(make_worker):
    backend = FakeBackend(answer="hello")
    worker = make_worker(backend)
    wait_until(lambda: status_of(worker) == "ready")

    job = worker.submit("hi?")
    done = wait_until(lambda: (j := worker.get_job(job["id"]))["state"] == "done" and j)
    assert done["answer"] == "hello"
    assert backend.questions == ["hi?"]
    wait_until(lambda: status_of(worker) == "ready")


def test_login_needed_blocks_questions_until_retry(make_worker):
    backend = FakeBackend(checks=("login", "ready"))
    worker = make_worker(backend)
    wait_until(lambda: status_of(worker) == "needs_login")
    assert "log in" in worker.snapshot()["message"].lower()

    with pytest.raises(NotReadyError) as excinfo:
        worker.submit("too early")
    assert excinfo.value.status == "needs_login"

    assert worker.retry() is True
    wait_until(lambda: status_of(worker) == "ready")
    assert worker.retry() is False  # nothing to retry once ready


def test_composer_never_appears_reports_diagnostics(make_worker):
    worker = make_worker(FakeBackend(checks=("unknown",)))
    wait_until(lambda: status_of(worker) == "error")
    assert "diagnostics text" in worker.snapshot()["message"]


def test_open_failure_is_shown_and_retry_reopens(make_worker):
    backend = FakeBackend(open_error=RuntimeError("profile is locked"))
    worker = make_worker(backend)
    wait_until(lambda: status_of(worker) == "error")
    assert "profile is locked" in worker.snapshot()["message"]

    backend.open_error = None
    assert worker.retry() is True
    wait_until(lambda: status_of(worker) == "ready")
    assert backend.open_calls == 2


def test_provider_error_is_reported_not_hidden(make_worker):
    worker = make_worker(FakeBackend(ask_error=TimeoutError("Text never stabilized")))
    wait_until(lambda: status_of(worker) == "ready")

    job = worker.submit("q")
    failed = wait_until(lambda: (j := worker.get_job(job["id"]))["state"] == "error" and j)
    assert "TimeoutError" in failed["error"]
    assert "Text never stabilized" in failed["error"]
    assert failed["answer"] is None
    wait_until(lambda: status_of(worker) == "ready")  # browser still alive


def test_login_required_mid_session(make_worker):
    worker = make_worker(FakeBackend(ask_error=NeedsLoginError("ChatGPT is asking you to log in.")))
    wait_until(lambda: status_of(worker) == "ready")
    job = worker.submit("q")
    wait_until(lambda: worker.get_job(job["id"])["state"] == "error")
    wait_until(lambda: status_of(worker) == "needs_login")


def test_closed_browser_window_leads_to_error_then_reopen(make_worker, capsys):
    backend = FakeBackend(die_on_ask=True, ask_error=RuntimeError("Target closed"))
    worker = make_worker(backend)
    wait_until(lambda: status_of(worker) == "ready")
    job = worker.submit("q")
    wait_until(lambda: worker.get_job(job["id"])["state"] == "error")
    wait_until(lambda: status_of(worker) == "error")
    stderr = capsys.readouterr().err
    assert "Browser went away during the question" in stderr
    assert "Traceback" not in stderr

    backend.die_on_ask = False
    backend.ask_error = None
    assert worker.retry() is True
    wait_until(lambda: status_of(worker) == "ready")
    assert backend.open_calls == 2


def test_reopens_browser_closed_between_questions(make_worker):
    backend = FakeBackend(answer="again")
    worker = make_worker(backend)
    wait_until(lambda: status_of(worker) == "ready")
    first = worker.submit("one")
    wait_until(lambda: worker.get_job(first["id"])["state"] == "done")
    wait_until(lambda: status_of(worker) == "ready")

    backend.alive = False  # the user closed the Chromium window
    second = worker.submit("two")
    done = wait_until(lambda: (j := worker.get_job(second["id"]))["state"] == "done" and j)
    assert done["answer"] == "again"
    assert backend.open_calls == 2  # reopened before the question was sent
    assert backend.questions == ["one", "two"]


def test_fresh_browser_reopens_between_questions(make_worker):
    backend = FakeBackend(answer="again")
    worker = make_worker(backend, fresh_browser=True)
    wait_until(lambda: status_of(worker) == "ready")

    first = worker.submit("one")
    wait_until(lambda: worker.get_job(first["id"])["state"] == "done")
    wait_until(lambda: status_of(worker) == "ready")

    second = worker.submit("two")
    result = wait_until(
        lambda: (job := worker.get_job(second["id"]))["state"] == "done" and job
    )
    assert result["answer"] == "again"
    assert backend.open_calls == 2
    assert backend.questions == ["one", "two"]


def test_questions_are_serialised_on_one_dedicated_thread(make_worker):
    backend = FakeBackend(ask_delay=0.05)
    worker = make_worker(backend, max_pending=10)
    wait_until(lambda: status_of(worker) == "ready")

    ids = []

    def submit(n):
        ids.append(worker.submit(f"q{n}")["id"])

    threads = [threading.Thread(target=submit, args=(n,)) for n in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    wait_until(lambda: all(worker.get_job(i)["state"] == "done" for i in ids))
    assert sorted(backend.questions) == [f"q{n}" for n in range(5)]
    assert backend.max_active == 1  # never two browser operations at once
    assert len(backend.threads) == 1  # open/check/ask all on one thread...
    assert threading.get_ident() not in backend.threads  # ...and not the caller's


def test_queue_limit(make_worker):
    gate = threading.Event()
    worker = make_worker(FakeBackend(gate=gate), max_pending=1)
    wait_until(lambda: status_of(worker) == "ready")
    first = worker.submit("one")
    with pytest.raises(QueueFullError):
        worker.submit("two")
    gate.set()
    wait_until(lambda: worker.get_job(first["id"])["state"] == "done")


def test_stop_closes_backend(make_worker):
    backend = FakeBackend()
    worker = make_worker(backend)
    wait_until(lambda: status_of(worker) == "ready")
    worker.stop(timeout=5)
    assert backend.closed is True


# ---------------- HTTP ----------------
@pytest.fixture
def start_server():
    servers = []

    def _start(worker):
        server = create_server(worker, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield _start
    for server in servers:
        server.shutdown()
        server.server_close()


def call(server, method, path, json_body=None, raw_body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        hdrs = dict(headers or {})
        body = raw_body
        if json_body is not None:
            body = json.dumps(json_body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.getheader("Content-Type", "").startswith("application/json"):
            return resp.status, json.loads(raw)
        return resp.status, raw.decode()
    finally:
        conn.close()


def test_server_binds_to_localhost_only(make_worker, start_server):
    server = start_server(make_worker(FakeBackend()))
    assert server.server_address[0] == "127.0.0.1"


def test_index_page_is_served(make_worker, start_server):
    server = start_server(make_worker(FakeBackend()))
    status, body = call(server, "GET", "/")
    assert status == 200
    assert "<form" in body


def test_http_ask_flow_end_to_end(make_worker, start_server):
    server = start_server(make_worker(FakeBackend(answer="the answer")))
    wait_until(lambda: call(server, "GET", "/api/status")[1]["status"] == "ready")

    status, job = call(server, "POST", "/api/ask", {"question": "  what?  "})
    assert status == 202

    def finished():
        _, data = call(server, "GET", f"/api/jobs/{job['id']}")
        return data if data["state"] in ("done", "error") else None

    result = wait_until(finished)
    assert result["state"] == "done"
    assert result["answer"] == "the answer"
    assert result["question"] == "what?"


def test_http_surfaces_provider_errors(make_worker, start_server):
    server = start_server(make_worker(FakeBackend(ask_error=RuntimeError("selector missing"))))
    wait_until(lambda: call(server, "GET", "/api/status")[1]["status"] == "ready")
    _, job = call(server, "POST", "/api/ask", {"question": "q"})
    result = wait_until(
        lambda: (d := call(server, "GET", f"/api/jobs/{job['id']}")[1])["state"] == "error" and d
    )
    assert "selector missing" in result["error"]


def test_http_ask_rejected_when_login_needed_then_retry(make_worker, start_server):
    server = start_server(make_worker(FakeBackend(checks=("login", "ready"))))
    wait_until(lambda: call(server, "GET", "/api/status")[1]["status"] == "needs_login")

    status, body = call(server, "POST", "/api/ask", {"question": "q"})
    assert status == 409
    assert body["status"] == "needs_login"
    assert "log in" in body["error"].lower()

    status, _ = call(server, "POST", "/api/retry", {})
    assert status == 202
    wait_until(lambda: call(server, "GET", "/api/status")[1]["status"] == "ready")

    status, _ = call(server, "POST", "/api/retry", {})
    assert status == 409


@pytest.mark.parametrize("payload", [{}, {"question": ""}, {"question": "   "}, {"question": 5}])
def test_http_rejects_bad_questions(make_worker, start_server, payload):
    server = start_server(make_worker(FakeBackend()))
    wait_until(lambda: call(server, "GET", "/api/status")[1]["status"] == "ready")
    status, body = call(server, "POST", "/api/ask", payload)
    assert status == 400
    assert "error" in body


def test_http_rejects_non_json_content_type(make_worker, start_server):
    backend = FakeBackend()
    server = start_server(make_worker(backend))
    wait_until(lambda: call(server, "GET", "/api/status")[1]["status"] == "ready")
    status, _ = call(
        server, "POST", "/api/ask",
        raw_body=b'{"question": "sneaky"}', headers={"Content-Type": "text/plain"},
    )
    assert status == 415
    assert backend.questions == []


def test_http_rejects_foreign_host_and_origin(make_worker, start_server):
    server = start_server(make_worker(FakeBackend()))
    status, _ = call(server, "GET", "/api/status", headers={"Host": "evil.example"})
    assert status == 403
    status, _ = call(server, "POST", "/api/ask", {"question": "q"},
                     headers={"Origin": "http://evil.example"})
    assert status == 403


def test_http_unknown_routes_and_jobs(make_worker, start_server):
    server = start_server(make_worker(FakeBackend()))
    assert call(server, "GET", "/api/jobs/nope")[0] == 404
    assert call(server, "GET", "/nothing")[0] == 404