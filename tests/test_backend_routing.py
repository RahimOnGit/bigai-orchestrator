"""PlaywrightBackend routing logic, with Playwright helpers monkeypatched out.

No browser is launched and nothing is sent to ChatGPT.
"""
import pytest

from orchestrator import backend as backend_module
from orchestrator.worker import NeedsLoginError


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
    b._page = object()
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