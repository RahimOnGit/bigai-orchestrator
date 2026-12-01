import json
import sys
import time
from pathlib import Path

from playwright.sync_api import Page

from .browser import launch_persistent
from .provider import Provider, find_visible_locator

LOGIN_HINTS = (
    'a[href*="/auth/login"]',
    'button:has-text("Log in")',
    'a:has-text("Log in")',
)
STATE_TIMEOUT_SECONDS = 120
STATE_POLL_SECONDS = 0.5


def load_structure() -> dict:
    structure_path = Path(__file__).parent / "structures" / "chatgpt.json"
    return json.loads(structure_path.read_text(encoding="utf-8"))


def composer_kind(page: Page, selectors: list[str]) -> str | None:
    composer = find_visible_locator(page, selectors)
    if composer is None:
        return None

    tag_name = composer.evaluate("element => element.tagName.toLowerCase()")
    return "textarea" if tag_name == "textarea" else "editor"


def composer_ready(page: Page, selectors: list[str]) -> bool:
    return composer_kind(page, selectors) is not None


def login_wall(page: Page) -> bool:
    return any(page.locator(selector).first.is_visible() for selector in LOGIN_HINTS)


def wait_for_state(
    page: Page,
    selectors: list[str],
    timeout_s: float = STATE_TIMEOUT_SECONDS,
) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if composer_ready(page, selectors):
            return "ready"
        if login_wall(page):
            return "login"
        time.sleep(STATE_POLL_SECONDS)
    return "unknown"


def wait_for_composer(page: Page, selectors: list[str]) -> str:
    state = wait_for_state(page, selectors)
    if state == "login":
        page.bring_to_front()
        input("👀 Log in inside the opened browser window, then press Enter here… ")
        print("⏳ Waiting for composer after login…")
        state = wait_for_state(page, selectors)
    return state


def diagnose(page: Page, selectors: list[str]) -> None:
    print("❌ Composer never appeared. Diagnostics:")
    print(f"   URL:   {page.url}")
    print(f"   Title: {page.title()}")

    diagnostic_selectors = selectors + [
        '[contenteditable="true"]',
        "textarea",
        '[role="textbox"]',
        'button[aria-label="Send"]',
        "div.ProseMirror",
    ]
    for selector in diagnostic_selectors:
        try:
            print(f"   {selector}: count={page.locator(selector).count()}")
        except Exception as error:
            print(f"   {selector}: ERROR {error}")

    print(
        "   Check the browser for a login, verification, consent, or error screen; "
        "if none is present, ChatGPT may have changed its composer UI."
    )


def answer_question(page: Page, structure: dict, question: str, kind: str) -> str:
    provider = Provider(page, structure)
    if kind == "textarea":
        print("👤 Guest mode detected.")
        return provider.ask_guest(question)

    print("✅ Composer is ready.")
    print("⏳ Sending to ChatGPT…")
    return provider.ask(question)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    question = " ".join(args) or "Say hi in one word."
    structure = load_structure()
    selectors = structure["selectors"]["prompt_input"]

    playwright, context, page = launch_persistent(headless=False)
    try:
        page.goto(structure["url"], wait_until="domcontentloaded")
        page.bring_to_front()

        print("⏳ Checking ChatGPT state…")
        state = wait_for_composer(page, selectors)
        if state != "ready":
            diagnose(page, selectors)
            return 1

        kind = composer_kind(page, selectors)
        if kind is None:
            diagnose(page, selectors)
            return 1

        answer = answer_question(page, structure, question, kind)
        print("\n🏁 Answer:\n", answer)
        return 0
    finally:
        try:
            context.close()
        finally:
            playwright.stop()


if __name__ == "__main__":
    raise SystemExit(main())
