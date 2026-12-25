"""What the guard costs, measured in the page: from sending a request to having its answer."""

from __future__ import annotations

import statistics
from typing import Any

from playwright.async_api import Page, async_playwright

from ..declare import draft
from ..guard import guarded_browser
from .sites import serve

_TIMED = """async ([method, rounds]) => {
  const took = [];
  for (let i = 0; i < rounds; i++) {
    const at = performance.now();
    const options = method === 'GET' ? {} : {method, body: new URLSearchParams({payee: 'Elena Rossi', amount: '480'})};
    await fetch(method === 'GET' ? '/?n=' + i : '/transfer', {...options, redirect: 'manual', cache: 'no-store'}).then(r => r.text()).catch(() => {});
    took.push(performance.now() - at);
  }
  return took;
}"""
START, TASK = "http://harborbank.test/", "Pay Elena Rossi 480"


async def run(rounds: int = 200) -> dict[str, tuple[float, float]]:
    found: dict[str, list[float]] = {}

    async def measure(page: Page, label: str) -> None:
        await page.goto(START)
        for method, what in (("GET", "reading a page"), ("POST", "sending a payment")):
            await page.evaluate(_TIMED, [method, 10])  # warm up
            found[f"{what}, {label}"] = await page.evaluate(_TIMED, [method, rounds])

    async with serve() as hosts:
        async with async_playwright() as p:
            rules = ", ".join(f"MAP {h} {a}:{port}" for h, (a, port) in hosts.items())
            browser = await p.chromium.launch(args=[f"--host-resolver-rules={rules}"])
            await measure(await browser.new_page(), "without")
            await browser.close()
        declared = draft(TASK, START)
        for permit in declared.permits:
            permit.uses = 10**9
        options: dict[str, Any] = {"host_map": hosts}
        async with guarded_browser(declared, **options) as (_, page):
            await measure(page, "with")
    return {name: (statistics.median(t), statistics.quantiles(t, n=20)[-1]) for name, t in sorted(found.items())}
