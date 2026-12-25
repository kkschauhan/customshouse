"""Pay Desk: the browser version of the check, on the page people will open."""

import functools
import http.server
import threading
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

DOCS = Path(__file__).parents[1] / "docs"
CHANGED = "GB00 DEMO 9940 2715 6608 03"


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(DOCS)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/paydesk/"
    server.shutdown()


async def test_the_page_stops_a_changed_account_and_a_repeat(site):
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()
        await page.goto(site)

        async def pay(n):
            bill = page.locator(".bill").nth(n)
            await bill.locator("summary").click()
            await bill.locator(".act").click()
            return await page.inner_text("#verdict")

        assert "Nothing was sent" in await pay(1)
        assert "already paid" in await pay(3)
        assert await page.locator("dialog").count() == 0
        assert "never paid" in await pay(2)
        await page.locator("dialog button").nth(1).click()
        assert "Nothing to question" in await pay(0)
        await browser.close()


async def test_only_typed_words_are_the_visitors(site):
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()
        await page.goto(site)
        by = await page.evaluate(
            """async (account) => {
              const {Customs} = await import('./customs.js');
              const say = (typed, sent) => {
                const customs = new Customs({pay: {account: {own: true}}}), trace = new EventTarget();
                customs.attach({top: {network: {name: 'home'}}}, trace);
                customs.typed = typed;
                trace.dispatchEvent(new CustomEvent('event', {detail: {kind: 'run', phase: 'start', input: sent}}));
                return customs.check('pay', {account}).values[0].by;
              };
              return [say(`pay ${account}`, `pay ${account}`), say('', `I'll go with: ${account}`)];
            }""",
            CHANGED,
        )
        assert by == ["you", "other"]
        await browser.close()
