"""PlaywrightBackend routing logic, with Playwright helpers monkeypatched out.

No browser is launched and nothing is sent to ChatGPT.
"""
import pytest

from orchestrator import backend as backend_module
from orchestrator.worker import NeedsLoginError


class FakeTab:
    def __init__(self, closed=False):
        self.closed = closed
        self.visited = []
        self.fronted = False

    def is_closed(self):
        return self.closed

    def goto(self, url, **kwargs):
        self.visited.append(url)

    def bring_to_front(self):
        self.fronted = True


class FakeCtx:
    def __init__(self, pages, new_page_error=None):
        self.pages = pages
        self.new_page_error = new_page_error

    def new_page(self):
        if self.new_page_error:
            raise self.new_page_error
        tab = FakeTab()
        self.pages.append(tab)
        return tab


class FakeProvider:
    calls = []

    def __init__(self, page, structure):
        pass

    def ask(self, question):
        FakeProvider.calls.append(("ask", question))
        return "account answer"

    def ask_guest(self, question):
        FakeProvider.calls.append(("ask_guest", question))
        return FakeProvider.guest_answer


@pytest.fixture
def backend(monkeypatch):
    FakeProvider.calls = []
    FakeProvider.guest_answer = "guest answer"
    monkeypatch.setattr(backend_module, "Provider", FakeProvider)
    b = backend_module.PlaywrightBackend()  # only reads chatgpt.json
    b._page = FakeTab()
    b._ctx = FakeCtx([b._page])
    return b


def test_editor_composer_uses_ask(backend, monkeypatch):
    monkeypatch.setattr(backend_module, "composer_kind", lambda page, sel: "editor")
    assert backend.ask("q") == "account answer"
    assert FakeProvider.calls == [("ask", "q")]


def test_textarea_composer_uses_ask_guest(backend, monkeypatch):
    monkeypatch.setattr(backend_module, "composer_kind", lambda page, sel: "textarea")
    assert backend.ask("q") == "guest answer"
    assert FakeProvider.calls == [("ask_guest", "q")]


def test_guest_answer_equal_to_question_is_an_error(backend, monkeypatch):
    monkeypatch.setattr(backend_module, "composer_kind", lambda page, sel: "textarea")
    FakeProvider.guest_answer = "  what is 2+2?  "
    with pytest.raises(RuntimeError, match="guest_response"):
        backend.ask("what is 2+2?")


def test_missing_composer_with_login_wall_needs_login(backend, monkeypatch):
    monkeypatch.setattr(backend_module, "composer_kind", lambda page, sel: None)
    monkeypatch.setattr(backend_module, "login_wall", lambda page: True)
    with pytest.raises(NeedsLoginError):
        backend.ask("q")
    assert FakeProvider.calls == []


def test_missing_composer_without_login_wall_is_a_plain_error(backend, monkeypatch):
    monkeypatch.setattr(backend_module, "composer_kind", lambda page, sel: None)
    monkeypatch.setattr(backend_module, "login_wall", lambda page: False)
    with pytest.raises(RuntimeError, match="composer was not found"):
        backend.ask("q")


# ---- tab / browser recovery ----
def test_closed_tab_switches_to_another_open_tab(backend):
    dead, alive = FakeTab(closed=True), FakeTab()
    backend._page = dead
    backend._ctx = FakeCtx([dead, alive])
    assert backend.is_alive() is True
    assert backend._page is alive


def test_closed_only_tab_opens_a_new_one(backend):
    dead = FakeTab(closed=True)
    backend._page = dead
    backend._ctx = FakeCtx([dead])
    assert backend.is_alive() is True
    assert backend._page is not dead
    assert backend._page.visited == [backend._structure["url"]]


def test_dead_browser_is_reported_not_alive(backend):
    dead = FakeTab(closed=True)
    backend._page = dead
    backend._ctx = FakeCtx([dead], new_page_error=RuntimeError("browser closed"))
    assert backend.is_alive() is False
    with pytest.raises(RuntimeError, match="was closed"):
        backend.ask("q")


def test_close_reports_plain_teardown_errors_and_continues(backend, capsys):
    class DeadCtx:
        def close(self):
            raise Exception("driver connection closed")

    class Pw:
        stopped = False

        def stop(self):
            self.stopped = True
            raise Exception("driver connection closed")

    pw = Pw()
    backend._ctx, backend._pw = DeadCtx(), pw
    backend.close()
    assert pw.stopped is True
    output = capsys.readouterr().err
    assert "Closing the browser context failed" in output
    assert "Stopping Playwright failed" in output