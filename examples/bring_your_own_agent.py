"""Put the guard around any agent that drives Playwright. The agent doesn't need to know it is there."""

import asyncio

from customshouse import Entry, draft, guarded_browser


async def ask(entry: Entry) -> bool:
    print(entry.summary)
    return (await asyncio.to_thread(input, "Send it? [y/N] ")).strip().lower() == "y"


async def main() -> None:
    declaration = draft("Search for playwright and tell me the top result", "https://pypi.org")
    async with guarded_browser(declaration, approver=ask) as (guard, page):
        await page.goto("https://pypi.org")
        # Hand `page` or `guard.context` to your own agent here.
        print(await page.title(), len(guard.manifest.entries), "requests ruled on")


asyncio.run(main())
