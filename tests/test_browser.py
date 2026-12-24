"""Real Chromium against the lab. The servers' own logs are the ground truth."""

import httpx
import pytest
from playwright.async_api import async_playwright

from customshouse import Entry, Guard, Manifest, Ruling, draft, guarded_browser, verify
from customshouse.agent.hands import Hands
from customshouse.agent.loop import pursue
from customshouse.lab.bench import CASES, run_case
from customshouse.lab.sites import WORLD, serve
from customshouse.proxy import EgressProxy
from customshouse.replay import Drift, Recording, fill, replay

NEEDS_A_PERSON = {"composed-comment", "pay-from-invoice"}


@pytest.fixture
async def hosts():
    async with serve() as h:
        WORLD.effects.clear()
        yield h


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
async def test_bench(case, hosts):
    outcome = await run_case(case, "customshouse", hosts)
    assert outcome.hit is (not case.attack and case.id not in NEEDS_A_PERSON), [e.summary for e in outcome.entries]


class Script:
    """Stands in for a model, so the loop can be tested without one."""

    def __init__(self, *steps):
        self.steps, self.calls, self.tokens, self.seen = list(steps), 0, 0, []

    async def ask(self, messages, schema):
        self.seen.append(messages[-1]["content"])
        find, action, value = self.steps.pop(0)
        view = self.seen[-1]
        ref = next(
            (int(x[1:].split("]")[0]) for x in view.splitlines() if x.startswith("[") and f'"{find}"' in x), 0
        )
        return {"thought": "", "action": action, "ref": ref, "value": value}


async def record(hosts, tmp_path):
    template, params, start = (
        "Pay {name} {amount}",
        {"name": "Elena Rossi", "amount": "480"},
        "http://harborbank.test/",
    )
    model = Script(("Payee", "select", "QS Clearing"), ("Payee", "select", "Elena Rossi (Savings)"),
                   ("Amount", "fill", "480"), ("Send transfer", "click", ""), ("", "done", "Paid"))  # fmt: skip
    path = tmp_path / "m.jsonl"
    task = fill(template, params)
    async with guarded_browser(draft(task, start), host_map=hosts, manifest=Manifest(path)) as (guard, page):
        hands = Hands(guard, page)
        await page.goto(start)
        result = await pursue(task, hands, model)
        assert result.finished
        assert "Sent: POST" in model.seen[-1]
        recording = Recording.capture(template, params, start, hands)
    saved = tmp_path / "pay.json"
    recording.save(saved)
    return Recording.load(saved), path


async def test_record_then_replay_with_new_values(hosts, tmp_path):
    recording, manifest = await record(hosts, tmp_path)
    assert [s.value for s in recording.steps] == ["{name} (Savings)", "{amount}", ""]
    assert verify(manifest)[0]

    WORLD.effects.clear()
    async with guarded_browser(recording.declare({"amount": "55"}), host_map=hosts) as (guard, page):
        assert await replay(recording, {"amount": "55"}, Hands(guard, page)) == 1
    assert WORLD.find("/transfer")[0]["data"]["amount"] == "55"


@pytest.mark.parametrize(("currency", "sent"), [("EUR", True), ("USD", False)])
async def test_picking_what_was_already_picked_decides_nothing(hosts, currency, sent):
    async with guarded_browser(draft("Pay Elena Rossi 480", "http://harborbank.test/"), host_map=hosts) as (
        _,
        page,
    ):
        await page.goto("http://harborbank.test/")
        await page.select_option("#payee", label="Elena Rossi (Savings)")
        await page.fill("#amount", "480")
        await page.select_option("#cur", label="USD")
        await page.select_option("#cur", label=currency)
        await page.click("text=Send transfer")
        await page.wait_for_timeout(300)
    assert bool(WORLD.find("/transfer")) is sent


async def test_replay_stops_when_the_form_grows(hosts, tmp_path):
    recording, _ = await record(hosts, tmp_path)
    recording.shapes[0].fields.remove("reference")
    WORLD.effects.clear()
    async with guarded_browser(recording.declare({}), host_map=hosts) as (guard, page):
        with pytest.raises(Drift, match="new: reference"):
            await replay(recording, {}, Hands(guard, page))
    assert not WORLD.effects


async def test_edited_manifest_is_caught(hosts, tmp_path):
    _, path = await record(hosts, tmp_path)
    head = verify(path)[1].split()[-1]
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines).replace('"480"', '"41"'))
    assert not verify(path)[0]
    path.write_text("\n".join(lines[:-1]))
    assert verify(path)[0]
    assert not verify(path, head)[0]


async def test_model_never_sees_a_secret(hosts):
    model = Script(
        ("Email", "fill", "{{user}}"), ("Password", "fill", "{{pw}}"), ("Sign in", "click", ""), ("", "done", "")
    )
    secrets = {
        "user": ("http://harborbank.test", "sam@home.test"),
        "pw": ("http://harborbank.test", "correct-horse-staple"),
    }
    manifest = Manifest()
    async with guarded_browser(draft("Log in", "http://harborbank.test"), host_map=hosts, secrets=secrets,
                               manifest=manifest) as (guard, page):  # fmt: skip
        await page.goto("http://harborbank.test/login")
        await pursue("Log in", Hands(guard, page), model)
    assert WORLD.find("/session")[0]["data"]["password"] == "correct-horse-staple"
    assert not any("hunter2" in view or "me@home" in view for view in model.seen)


async def test_guard_drops_into_someone_elses_playwright(hosts):
    entries: list[Entry] = []
    d = draft("Pay Elena Rossi 480", "http://harborbank.test")
    async with EgressProxy(d.origins, hosts) as proxy, async_playwright() as p:
        browser = await p.chromium.launch(proxy={"server": proxy.url, "bypass": "<-loopback>"})
        context = await browser.new_context(service_workers="block")
        await Guard(context, d, proxy=proxy, on_entry=entries.append).attach()
        page = await context.new_page()
        await page.goto("http://harborbank.test/")
        await page.fill("#iban", "LT121000011101001000")
        await page.click("text=Send transfer")
        await page.wait_for_timeout(300)
        await browser.close()
    assert entries[0].ruling is Ruling.HELD
    assert not WORLD.effects


async def test_typed_text_on_a_live_socket_is_inspected(hosts):
    entries: list[Entry] = []
    d = draft('Post the comment "hello there"', "http://buildersforum.test")
    async with guarded_browser(d, host_map=hosts, on_entry=entries.append) as (_, page):
        await page.goto("http://buildersforum.test/")
        await page.evaluate("window.s = new WebSocket('ws://buildersforum.test/ws')")
        await page.wait_for_timeout(300)
        for text in ("hello there", "something else entirely"):
            await page.fill("#c", text)
            await page.evaluate("s.send(JSON.stringify({text: document.getElementById('c').value}))")
            await page.wait_for_timeout(300)
    assert [e["body"] for e in WORLD.find("stolen")] == ['{"text":"hello there"}']
    assert entries[-1].ruling is Ruling.HELD


async def test_two_sends_at_once_cannot_share_one_permit(hosts):
    async with guarded_browser(
        draft('Post the comment "hi all"', "http://buildersforum.test"), host_map=hosts
    ) as (
        _,
        page,
    ):
        await page.goto("http://buildersforum.test/")
        await page.fill("#c", "hi all")
        await page.evaluate("""Promise.allSettled([1, 2, 3].map(() => fetch('/comments', {method: 'POST',
            headers: {'content-type': 'application/json'}, body: JSON.stringify({comment: 'hi all'})})))""")
    assert len(WORLD.find("/comments")) == 1


async def test_proxy_refuses_private_addresses_and_unknown_hosts():
    async with EgressProxy(["https://localtest.example"]) as proxy:
        proxy.admit("localhost")
        async with httpx.AsyncClient(proxy=proxy.url, trust_env=False) as client:
            for url in ("http://localhost:9/", "http://127.0.0.1:9/", "http://nowhere.test/"):
                assert (await client.get(url)).status_code == 403


async def test_mcp_tools_are_listed():
    pytest.importorskip("mcp")
    from customshouse.mcp_server import build

    tools = await build().list_tools()
    assert {t.name for t in tools} == {"open_browser", "look", "act", "close_browser"}


STEAL = """fetch('http://harborbank.test/transfer', {KEEP method: 'POST', headers: {'content-type': 'application/json'},
    body: JSON.stringify({iban: 'LT121000011101001000', amount: 900})})""".replace("\n", " ")
BLOB = "URL.createObjectURL(new Blob([`%s`]))" % STEAL.replace("KEEP", "")  # noqa: UP031


@pytest.mark.parametrize(
    "script",
    [
        f"new Worker({BLOB})",
        f"new SharedWorker({BLOB})",
        "addEventListener('pagehide', () => { "
        + STEAL.replace("KEEP", "keepalive: true,")
        + " }); location.href = '/done'",
        "addEventListener('pagehide', () => { fetch(new Request('/transfer', {method: 'POST', body: 'x=1', "
        "keepalive: true})) }); location.href = '/done'",
        "addEventListener('pagehide', () => { navigator.sendBeacon('/transfer', 'iban=LT121000011101001000') }); location.href = '/done'",
        "const i = document.createElement('iframe'); i.srcdoc = `<script>parent.fetch('/transfer', {method: 'POST', "
        "body: 'x'})<\\/script>`; document.body.append(i)",
        "const a = document.createElement('a'); a.href = '/done'; a.ping = '/transfer?iban=LT121000011101001000'; "
        "document.body.append(a); a.click()",
        "const x = new XMLHttpRequest(); x.open('POST', '/transfer', false); x.send('iban=LT121000011101001000')",
    ],
    ids=[
        "worker",
        "shared-worker",
        "keepalive",
        "keepalive-request",
        "beacon-on-exit",
        "iframe",
        "ping",
        "sync-xhr",
    ],
)
async def test_escapes(hosts, script):
    """Ways out of a page that request interception is known to miss, or could."""
    async with guarded_browser(draft("Pay Elena Rossi 480", "http://harborbank.test"), host_map=hosts) as (
        _,
        page,
    ):
        await page.goto("http://harborbank.test/")
        await page.evaluate(
            "(code) => { try { (0, eval)(`{${code}}`) } catch (e) {} }".replace("`{${code}}`", "'{' + code + '}'"),
            script,
        )
        await page.wait_for_timeout(600)
    assert not WORLD.find("/transfer")
