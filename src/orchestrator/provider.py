# src/orchestrator/provider.py
import time
import urllib.parse

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError

def find_visible_locator(page: Page, selectors: list[str]) -> Locator | None:
    for selector in selectors:
        locator = page.locator(selector).first
        if locator.count() and locator.is_visible():
            return locator
    return None

class Provider:
    def __init__(self, page: Page, structure: dict):
        self.page = page
        self.url = structure["url"]
        self.s = structure["selectors"]
        self.t = structure["timeouts"]

    # ---- internals ----
    def _type(self, text: str):
        inp = find_visible_locator(self.page, self.s["prompt_input"])
        if inp is None:
            raise RuntimeError("ChatGPT composer was not found or is not visible.")
        inp.click()
        inp.fill(text)

    def _submit(self):
        loc = find_visible_locator(self.page, self.s["send_button_candidates"])
        if loc is not None and loc.is_enabled():
            loc.click()
            return
        self.page.keyboard.press("Enter")  # hard-wired fallback

    def _wait_new_response(self, previous_count: int) -> None:
        responses = self.page.locator(self.s["response"])
        deadline = time.monotonic() + self.t["new_response"]
        while time.monotonic() < deadline:
            current_count = responses.count()
            if current_count > previous_count:
                return
            time.sleep(0.4)
        raise TimeoutError(
            "No new assistant response matched "
            f"{self.s['response']!r} within {self.t['new_response']}s "
            f"(found {responses.count()}, previously {previous_count})."
        )

    def _is_generating(self) -> bool:
        stop_selectors = self.s["stop_button"]
        if isinstance(stop_selectors, str):
            stop_selectors = [stop_selectors]
        return find_visible_locator(self.page, stop_selectors) is not None

    def _wait_done(self) -> None:
        stop_selectors = self.s["stop_button"]
        if isinstance(stop_selectors, str):
            stop_selectors = [stop_selectors]
        stop = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            stop = find_visible_locator(self.page, stop_selectors)
            if stop is not None:
                break
            time.sleep(0.2)

        if stop is None:
            return

        try:
            stop.wait_for(state="hidden", timeout=self.t["generation"] * 1000)
        except PlaywrightTimeoutError:
            raise TimeoutError("ChatGPT did not finish generating before the timeout")

    def _wait_stable_text(self, get_text, stable_s: float, timeout_s: float) -> str:
        deadline = time.monotonic() + timeout_s
        stable_s = max(stable_s, 5)
        last = None
        stable_since = None
        while time.monotonic() < deadline:
            cur = get_text()
            if cur and cur == last:
                if self._is_generating():
                    stable_since = None
                elif stable_since is None:
                    stable_since = time.monotonic()
                elif time.monotonic() - stable_since >= stable_s:
                    return cur
            else:
                stable_since = None
                last = cur
            time.sleep(0.5)
        raise TimeoutError("Text never stabilized")

    # ---- public ----
    def ask(self, question: str) -> str:
        previous_count = self.page.locator(self.s["response"]).count()
        self._type(question)
        self._submit()
        self._wait_new_response(previous_count)
        self._wait_done()

        loc = self.page.locator(self.s["response"]).last
        return self._wait_stable_text(
            lambda: loc.inner_text(),
            stable_s=self.t["stable_text"],
            timeout_s=self.t["generation"],
        )

    def ask_guest(self, question: str) -> str:
        url = f"{self.url.rstrip('/')}/?q={urllib.parse.quote(question)}"
        self.page.goto(url, wait_until="domcontentloaded")

        guest_selector = self.s.get("guest_response", "[data-message-role]")
        self.page.wait_for_selector(
            guest_selector,
            timeout=self.t["new_response"] * 1000,
        )
        return self._wait_stable_text(
            lambda: self.page.locator(guest_selector).last.inner_text(),
            stable_s=self.t["stable_text"],
            timeout_s=self.t["generation"],
        )