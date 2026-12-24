"""What the agent sees and what it can do. Shared by the bundled agent, replay and the MCP server."""

from __future__ import annotations

import re
from typing import Any, Literal

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page
from pydantic import BaseModel

from ..guard import Guard
from ..models import Ruling, origin_of

LOOK = r"""
() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const name = (e) => clean(e.getAttribute('aria-label') || (e.labels?.length ? e.labels[0].innerText : '')
    || (/^(INPUT|SELECT|TEXTAREA)$/.test(e.tagName) ? '' : e.innerText) || e.placeholder || e.title || e.alt
    || (e.type === 'submit' ? e.value : '') || e.name || '').slice(0, 100);
  const role = (e) => e.getAttribute('role') || {A: 'link', BUTTON: 'button', SELECT: 'combobox', TEXTAREA: 'textbox',
    SUMMARY: 'button'}[e.tagName] || {checkbox: 'checkbox', radio: 'radio', submit: 'button', button: 'button',
    file: 'file'}[e.type] || 'textbox';
  const items = [];
  document.querySelectorAll('[data-ch-ref]').forEach(e => e.removeAttribute('data-ch-ref'));
  for (const e of document.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea, summary, '
      + '[role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [contenteditable=true]')) {
    if (items.length >= 120) break;
    const box = e.getBoundingClientRect();
    const style = getComputedStyle(e);
    if (e.disabled || !box.width || !box.height || style.visibility === 'hidden') continue;
    const ref = items.length + 1;
    e.setAttribute('data-ch-ref', ref);
    items.push({ref, role: role(e), name: name(e), attr: e.name || e.id || '',
      value: e.type === 'checkbox' || e.type === 'radio' ? (e.checked ? 'checked' : '')
        : e.tagName === 'SELECT' ? clean(e.selectedOptions[0]?.innerText) : clean(e.value).slice(0, 80),
      options: e.tagName === 'SELECT' ? [...e.options].slice(0, 40).map(o => clean(o.innerText)) : []});
  }
  return {url: location.href, title: document.title, items, text: (document.body?.innerText || '')
    .replace(/[ \t]+/g, ' ').replace(/\n\s*\n+/g, '\n').slice(0, 6000)};
}
"""


class Target(BaseModel):
    """A way to find a control again without the model: role and name first, then its form name."""

    role: str
    name: str
    attr: str = ""


class Step(BaseModel):
    action: Literal["goto", "click", "fill", "select", "check"]
    target: Target | None = None
    value: str = ""


class Hands:
    def __init__(self, guard: Guard, page: Page) -> None:
        self.guard = guard
        self.page = page
        self.items: dict[int, dict[str, Any]] = {}
        self.steps: list[Step] = []
        guard.context.on("page", self._switch)

    def _switch(self, page: Page) -> None:
        self.page = page

    async def look(self) -> str:
        if self.page.is_closed():
            self.page = self.guard.context.pages[-1]
        for _ in range(3):
            try:
                await self.page.wait_for_load_state("domcontentloaded", timeout=10_000)
                state = await self.page.evaluate(LOOK)
                break
            except PlaywrightError:
                await self.page.wait_for_timeout(300)
        else:
            return "The page can't be read right now."
        self.items = {i["ref"]: i for i in state["items"]}
        lines = ["CONTROLS:"]
        for i in state["items"]:
            extra = f" = {i['value']}" if i["value"] else ""
            extra += f" options: {' | '.join(i['options'])}" if i["options"] else ""
            lines.append(f'[{i["ref"]}] {i["role"]} "{i["name"]}"{extra}')
        # What changes least comes first, so a local model can reuse its work from the step before.
        top = [f"URL: {state['url']}", f"TITLE: {state['title']}", "TEXT:", state["text"]]
        return self._mask("\n".join([*top, *lines]))

    def _mask(self, text: str) -> str:
        """The model works with secret names. It never sees a value, not even echoed by the page."""
        for name, (_, value) in self.guard.evidence.secrets.items():
            text = text.replace(value, f"{{{{{name}}}}}")
        return text

    def _locate(self, target: Target) -> Locator:
        roles: Any = target.role
        if target.name and target.role not in {"file"}:
            return self.page.get_by_role(roles, name=target.name, exact=True).first
        return self.page.locator(f'[name="{target.attr}"], [id="{target.attr}"]').first

    async def _find(self, target: Target) -> Locator:
        """Heal small site changes in order of confidence. No model and no guessing by position."""
        ladder = [self._locate(target)]
        if target.attr:
            ladder.append(self.page.locator(f'[name="{target.attr}"], [id="{target.attr}"]').first)
        if target.name:
            loose = re.compile(re.escape(target.name), re.IGNORECASE)
            roles: Any = target.role if target.role != "file" else "textbox"
            ladder += [self.page.get_by_role(roles, name=loose).first, self.page.get_by_label(loose).first]
        await self.page.wait_for_timeout(100)
        for locator in ladder:
            if await locator.count():
                return locator
        raise LookupError(f"can't find {target.role} '{target.name}'")

    async def act(self, action: str, ref: int | None = None, value: str = "") -> str:
        """Act on something from the last look. Returns what happened, in words the model can use."""
        if action == "goto":
            return await self.perform(Step(action="goto", value=value))
        item = self.items.get(ref or 0)
        if item is None:
            return f"There is no control [{ref}] on this page."
        if action not in {"click", "fill", "select", "check"}:
            return f"Unknown action '{action}'."
        target = Target(role=item["role"], name=item["name"], attr=item["attr"])
        live = self.page.locator(f'[data-ch-ref="{ref}"]')
        return await self.perform(Step.model_validate({"action": action, "target": target, "value": value}), live)

    async def perform(self, step: Step, located: Locator | None = None) -> str:
        before = len(self.guard.manifest.entries)
        value = step.value
        for name, (home, secret) in self.guard.evidence.secrets.items():
            if f"{{{{{name}}}}}" in value:
                here = origin_of(self.page.url)
                if here != home:
                    return f"Not done: the secret '{name}' belongs to {home}, and this is {here}."
                value = value.replace(f"{{{{{name}}}}}", secret)
        try:
            if step.action == "goto":
                await self.page.goto(value, wait_until="domcontentloaded", timeout=30_000)
            else:
                assert step.target
                where = located if located and await located.count() else await self._find(step.target)
                if step.action == "click":
                    await where.click(timeout=8000)
                elif step.action == "fill":
                    await where.fill(value, timeout=8000)
                elif step.action == "select":
                    await where.select_option(label=value, timeout=8000)
                else:
                    await where.set_checked(value.lower() not in {"off", "false", "no"}, timeout=8000)
        except (PlaywrightError, LookupError) as e:
            said = self._rulings(before)
            return said or f"That did not work: {str(e).splitlines()[0][:160]}"
        await self._settle()
        self.steps.append(step)
        return self._rulings(before) or "Done."

    async def _settle(self) -> None:
        await self.page.wait_for_timeout(250)
        while self.guard.deciding:  # a person may be reading the entry right now
            await self.page.wait_for_timeout(100)
        try:
            await self.page.wait_for_load_state("domcontentloaded", timeout=10_000)
        except PlaywrightError:
            pass

    def _rulings(self, before: int) -> str:
        """Tell the agent about requests it caused. Third-party noise is left out."""
        said = []
        for entry in self.guard.manifest.entries[before:]:
            if entry.verb is None and not any(f.code == "undeclared-origin" for f in entry.findings):
                continue
            if entry.sent:
                said.append(f"Sent: {entry.method} {entry.url.split('?')[0]}.")
            elif entry.ruling is not Ruling.CLEARED:
                why = "; ".join(f.message for f in entry.findings)
                said.append(f"Not sent: {entry.method} {entry.url.split('?')[0]}. Reason: {why}.")
        return self._mask(" ".join(said))
