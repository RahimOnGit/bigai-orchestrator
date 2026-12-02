from orchestrator import cli
from orchestrator.cli import composer_ready, wait_for_state
from orchestrator import provider as provider_module
from orchestrator.provider import Provider, find_visible_locator


class FakeLocator:
    def __init__(self, visible=False, exists=True, tag_name="div"):
        self.visible = visible
        self.exists = exists
        self.tag_name = tag_name
        self.value = None

    @property
    def first(self):
        return self

    def count(self):
        return int(self.exists)

    def is_visible(self, timeout=None):
        return self.visible

    def click(self):
        pass

    def fill(self, value):
        self.value = value

    def evaluate(self, expression):
        return self.tag_name


class FakePage:
    def __init__(self, locators):
        self.locators = locators

    def locator(self, selector):
        return self.locators.get(selector, FakeLocator(exists=False))


def test_composer_detection_uses_visible_fallback_selector():
    page = FakePage({"#prompt-textarea": FakeLocator(visible=True)})

    assert composer_ready(page, ["#prompt-textarea", "div.ProseMirror"])
    assert wait_for_state(page, ["#prompt-textarea"], timeout_s=0.01) == "ready"


def test_composer_kind_distinguishes_guest_textarea():
    page = FakePage({"textarea": FakeLocator(visible=True, tag_name="textarea")})

    assert cli.composer_kind(page, ["textarea"]) == "textarea"


def test_provider_fills_visible_prompt_input():
    prompt = FakeLocator(visible=True)
    page = FakePage({"#prompt-textarea": prompt})
    provider = Provider(
        page,
        {
            "url": "https://chatgpt.com",
            "selectors": {"prompt_input": ["#prompt-textarea"]},
            "timeouts": {},
        },
    )

    provider._type("Reply with exactly: PYTHON_OK")

    assert prompt.value == "Reply with exactly: PYTHON_OK"


def test_wait_new_response_uses_live_dil_response_marker():
    response = FakeLocator(visible=True)
    page = FakePage({"[data-dil-response]": response})
    provider = Provider(
        page,
        {
            "url": "https://chatgpt.com",
            "selectors": {"response": "[data-dil-response]"},
            "timeouts": {"new_response": 1},
        },
    )

    provider._wait_new_response(previous_count=0)


def test_find_visible_locator_skips_hidden_candidate():
    hidden = FakeLocator(exists=True)
    visible = FakeLocator(visible=True)
    page = FakePage({"old-selector": hidden, "new-selector": visible})

    assert find_visible_locator(page, ["old-selector", "new-selector"]) is visible


def test_stable_text_waits_until_generation_indicator_is_hidden(monkeypatch):
    class FakeClock:
        now = 0.0

        def sleep(self, seconds):
            self.now += seconds

    clock = FakeClock()
    monkeypatch.setattr(provider_module.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(provider_module.time, "sleep", clock.sleep)

    stop = FakeLocator(visible=True)
    stop.is_visible = lambda timeout=None: clock.now < 4
    page = FakePage({"stop": stop})
    provider = Provider(
        page,
        {
            "url": "https://chatgpt.com",
            "selectors": {"stop_button": ["stop"]},
            "timeouts": {},
        },
    )

    answer = provider._wait_stable_text(
        lambda: "partial answer",
        stable_s=1,
        timeout_s=20,
    )

    assert answer == "partial answer"
    assert clock.now >= 9


def test_main_fails_and_cleans_up_when_composer_is_missing(monkeypatch):
    class FakeContext:
        closed = False

        def close(self):
            self.closed = True

    class FakePlaywright:
        stopped = False

        def stop(self):
            self.stopped = True

    class FakeBrowserPage:
        def goto(self, *args, **kwargs):
            pass

        def bring_to_front(self):
            pass

    context = FakeContext()
    playwright = FakePlaywright()
    monkeypatch.setattr(
        cli,
        "launch_persistent",
        lambda **kwargs: (playwright, context, FakeBrowserPage()),
    )
    monkeypatch.setattr(cli, "wait_for_state", lambda *args, **kwargs: "unknown")
    monkeypatch.setattr(cli, "diagnose", lambda *args, **kwargs: None)
    monkeypatch.setattr("sys.argv", ["orchestrator.cli", "test"])

    assert cli.main() == 1
    assert context.closed
    assert playwright.stopped
