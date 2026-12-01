# src/orchestrator/browser.py
from pathlib import Path
from playwright.sync_api import sync_playwright, BrowserContext, Page, Playwright

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

def launch_persistent(
    user_data_dir: str = "./browser-data",
    headless: bool = False,
) -> tuple[Playwright, BrowserContext, Page]:
    Path(user_data_dir).mkdir(parents=True, exist_ok=True)
    pw = sync_playwright().start()
    try:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=user_data_dir,
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized",
            ],
            no_viewport=True,
            user_agent=DEFAULT_UA,
            locale="en-US",
        )
    except Exception:
        pw.stop()
        raise

    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.bring_to_front()
    return pw, ctx, page