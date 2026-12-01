"""Real ChatGPT backend: the existing Playwright browser + Provider flow.

Everything here runs on the BrowserWorker thread. Nothing in this module may be
called from HTTP handler threads.

Routing deliberately mirrors cli.answer_question(): a <textarea> composer is
treated as guest mode (Provider.ask_guest), anything else uses Provider.ask.
"""
from __future__ import annotations

from .browser import launch_persistent
from .cli import composer_kind, load_structure, login_wall, wait_for_state
from .provider import Provider
from .worker import CheckResult, NeedsLoginError

CHECK_TIMEOUT_SECONDS = 60

GUEST_LOGIN_NOTE = (
    "A “Log in” button is visible, so ChatGPT may be running as a guest. "
    "Guest mode can be limited; log in in the browser window if you want your account."
)


class PlaywrightBackend:
    def __init__(self) -> None:
        self._structure = load_structure()
        self._selectors = self._structure["selectors"]["prompt_input"]
        self._pw = None
        self._ctx = None
        self._page = None

    def open(self) -> None:
        # Same profile directory as the CLI ("./browser-data", relative to the
        # current directory), so run both from the project root. The CLI and the
        # app cannot run at the same time: Chromium locks the profile.
        self._pw, self._ctx, self._page = launch_persistent(headless=False)
        try:
            self._page.goto(self._structure["url"], wait_until="domcontentloaded")
            self._page.bring_to_front()
        except Exception:
            self.close()
            raise

    def is_alive(self) -> bool:
        if self._page is None:
            return False
        try:
            return not self._page.is_closed()
        except Exception:
            return False

    def check(self) -> CheckResult:
        page = self._page
        page.bring_to_front()
        state = wait_for_state(page, self._selectors, timeout_s=CHECK_TIMEOUT_SECONDS)
        if state == "ready":
            return CheckResult("ready", note=GUEST_LOGIN_NOTE if login_wall(page) else "")
        if state == "login":
            return CheckResult("login")
        return CheckResult("unknown", detail=self._diagnostics())

    def ask(self, question: str) -> str:
        page = self._page
        kind = composer_kind(page, self._selectors)
        if kind is None:
            if login_wall(page):
                raise NeedsLoginError("ChatGPT is asking you to log in.")
            raise RuntimeError(
                "The ChatGPT composer was not found. Check the browser window for "
                "a verification, consent or error screen."
            )

        provider = Provider(page, self._structure)
        if kind == "textarea":
            answer = provider.ask_guest(question)
            if answer.strip() == question.strip():
                raise RuntimeError(
                    "The guest-mode “answer” is identical to your question, so the "
                    "guest_response selector in chatgpt.json probably matches your own "
                    "message. Point it at the assistant’s message only."
                )
            return answer
        return provider.ask(question)

    def close(self) -> None:
        ctx, pw = self._ctx, self._pw
        self._ctx = self._pw = self._page = None
        try:
            if ctx is not None:
                ctx.close()
        finally:
            if pw is not None:
                pw.stop()

    def _diagnostics(self) -> str:
        page = self._page
        try:
            title = page.title()
        except Exception as exc:
            title = f"<unavailable: {exc}>"
        return (
            f"The ChatGPT composer did not appear within {CHECK_TIMEOUT_SECONDS}s.\n"
            f"URL: {page.url}\nTitle: {title}\n"
            "Check the browser window for a login, verification, consent or error "
            "screen, then press Retry. If none is shown, ChatGPT may have changed its "
            "UI and the selectors in chatgpt.json need updating."
        )