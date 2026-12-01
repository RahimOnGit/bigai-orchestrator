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
    def _response_ids(self) -> set[str]:
        ids = self.page.locator(self.s["response"]).evaluate_all(
            "(els, attr) => els.map(e => e.getAttribute(attr)).filter(Boolean)",
            self.s["response_id_attr"],
        )
        return set(ids)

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

    def _wait_new_response(self, before: set[str]) -> str:
        deadline = time.time() + self.t["new_response"]
        while time.time() < deadline:
            for rid in self._response_ids():
                if rid not in before:
                    return rid
            time.sleep(0.4)
        raise TimeoutError("New response container never appeared")

    def _wait_done(self):
        stop = self.page.locator(self.s["stop_button"]).first
        try:
            stop.wait_for(state="visible", timeout=2_000)
        except PlaywrightTimeoutError:
            return
        stop.wait_for(state="hidden", timeout=self.t["generation"] * 1000)

    def _wait_stable_text(self, get_text, stable_s: float, timeout_s: float) -> str:
        deadline = time.time() + timeout_s
        last = None
        stable_since = None
        while time.time() < deadline:
            cur = get_text()
            if cur and cur == last:
                if stable_since is None:
                    stable_since = time.time()
                elif time.time() - stable_since >= stable_s:
                    return cur
            else:
                stable_since = None
                last = cur
            time.sleep(1.0)
        raise TimeoutError("Text never stabilized")

    # ---- public ----
    def ask(self, question: str) -> str:
        before = self._response_ids()
        self._type(question)
        self._submit()
        rid = self._wait_new_response(before)
        self._wait_done()

        loc = self.page.locator(f'[data-message-id="{rid}"]').first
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