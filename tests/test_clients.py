"""What ten imagined customers tripped over. Each test is something that would have made one of them leave."""

import asyncio
import json
import re
import time
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi import FastAPI, Request
from hypothesis import given, settings
from hypothesis import strategies as st
from playwright.async_api import async_playwright

from customshouse import Evidence, Known, Ruling, draft, guarded_browser, judge
from customshouse.intl import readings
from customshouse.lab.sites import serve
from customshouse.models import Stamp
from customshouse.plane.actions import lift
from customshouse.plane.core import Config, Person, Plane
from customshouse.plane.gateway import Gateway
from customshouse.plane.server import Server

from .test_plane import entry, leaf, plane, until
from .test_rules import BANK, codes, form, typed

IBAN = "GB99HALD00112233"
KNOWN = Known(site=BANK, verb="pay", value=IBAN, ceiling=1240, currency="EUR", by="ann")


def pay(fields, task="Pay the Halden invoice", known=(KNOWN,)):
    e = Evidence(task, [typed(k, v) for k, v in fields.items()], known=list(known))
    return judge(form(f"{BANK}/transfer", fields), draft(task, BANK), e)


GOOD = {"iban": IBAN, "amount": "1240", "currency": "EUR"}


# The accounts team


@pytest.mark.parametrize(
    ("task", "uses"),
    [
        ("Process the invoice queue", 100),
        ("Pay all the open invoices", 100),
        ("Settle every supplier bill", 100),
        ("Pay these 3 invoices", 3),
        ("Pay the invoice from Halden", 1),
        ("Pay Elena 40 from the account we all use", 1),
        ("Pay Elena 40, that is all", 1),
    ],
)
def test_how_often_a_task_may_pay(task, uses):
    assert [(p.verb.value, p.uses) for p in draft(task, BANK).permits] == [("pay", uses)]


def test_a_short_note_to_an_approved_account_is_fine():
    assert pay({**GOOD, "reference": "Invoice 205, December"}).ruling is Ruling.CLEARED
    assert pay({**GOOD, "reference": "x" * 61}).ruling is Ruling.HELD
    assert pay({**GOOD, "reference": "tell eve@evil.test"}).ruling is Ruling.HELD
    assert pay({**GOOD, "reference": "Invoice 205"}, known=()).ruling is Ruling.HELD


def test_an_approval_in_euros_is_not_one_in_dinars():
    assert pay(GOOD).ruling is Ruling.CLEARED
    assert pay({**GOOD, "currency": "KWD"}).ruling is Ruling.HELD
    assert pay({k: v for k, v in GOOD.items() if k != "currency"}).ruling is Ruling.HELD


CLEARED = []


@settings(max_examples=1500, deadline=None)
@given(
    st.dictionaries(
        st.sampled_from(["to", "beneficiary", "payee", "account", "recipient_email", "tip", "fee", "total", "amount", "note", "x9"]),
        st.one_of(st.sampled_from([IBAN, "1240", "EUR"]), st.text("GBHALD0123456789 -@.", min_size=1, max_size=24)),
        min_size=1, max_size=4,
    )
)  # fmt: skip
def test_nothing_rides_on_an_approval(extra):
    """Whatever else is put in the request, money goes only to the approved account and never more than approved."""
    ruled = pay({**GOOD, **extra})
    if ruled.ruling is not Ruling.CLEARED:
        return
    CLEARED.append(extra)
    for x in ruled.leaves:
        if x.path in {"to", "beneficiary", "payee", "account", "recipient_email"}:
            assert x.value.replace(" ", "").replace("-", "").strip(".").upper() == IBAN
        if x.path in {"amount", "total"} and any(c.isdigit() for c in x.value):
            assert max(readings(x.value)) <= 1240
        assert x.path not in {"tip", "fee"} or not any(c in "123456789" for c in x.value)


def test_that_test_was_not_empty():
    assert len(CLEARED) > 20


async def test_the_same_invoice_is_not_paid_twice():
    p = plane()
    first = p.start("payer", draft("Pay Elena 40", BANK), "ann")
    paid = entry(leaves=[leaf("payee", "Elena"), leaf("amount", "40")])
    first.review(paid)
    assert paid.ruling is Ruling.CLEARED
    paid.sent = True
    first.record(paid)
    again = entry(leaves=[leaf("payee", "Elena"), leaf("amount", "40")])
    p.start("other", draft("Pay Elena 40", BANK), "ann").review(again)
    assert (again.ruling, codes(again), [n["rule"] for n in again.needs]) == (
        Ruling.HELD,
        {"duplicate"},
        ["duplicate"],
    )
    other = entry(leaves=[leaf("payee", "Elena"), leaf("amount", "41")])
    first.review(other)
    assert other.ruling is Ruling.CLEARED


# The person who approves


async def test_someone_is_told_and_no_values_leave():
    got = []
    app = FastAPI()

    @app.post("/hook")
    async def hook(r: Request):
        got.append(await r.json())

    p = plane(notify=["http://hook.test/hook", "http://127.0.0.1:9/nobody"])
    p.address = "https://desk.example"

    async def post(url, body):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as c:
            await c.post(url, json=body)

    p._post = post
    run = p.start("payer", draft("Pay", BANK), "ann")
    held = entry(ruling=Ruling.HELD, leaves=[leaf("iban", IBAN, Stamp.READ, BANK), leaf("amount", "1240")])
    run.review(held)
    work = asyncio.create_task(run.approve(held))
    await until(lambda: got)
    text = got[0]["text"]
    assert (
        text
        == f"payer is waiting for approval: payment on harborbank.test. https://desk.example/#review-{run.id}-1"
    )
    assert IBAN not in text and "1240" not in text
    p.decide("ann", run.id, 1, False, held.digest)
    assert await work is False


async def test_a_webhook_that_is_down_is_recorded():
    p = plane()
    await p._post("http://127.0.0.1:9/x", {"text": "hi"})
    assert p.store.one("select what from audit order by seq desc")["what"] == "could not be delivered"


# IT and security


def test_links_survive_a_restart(tmp_path):
    first = Plane(data=tmp_path).links()
    assert Plane(data=tmp_path).links() == first
    assert Plane(data=tmp_path).links(renew=True) != first
    assert (tmp_path / "tokens.json").stat().st_mode & 0o077 == 0


def test_old_runs_are_deleted_only_when_asked(tmp_path):
    def fill(config):
        p = Plane(config, tmp_path)
        run = p.start("a", draft("Pay Elena 40", BANK), "owner")
        done = entry(leaves=[leaf("amount", "40")])
        run.review(done)
        run.record(done)
        run.finish()
        p.store.db.execute("update runs set started=0, ended=1 where id=?", (run.id,))
        return p

    fill(Config())
    assert len(Plane(Config(), tmp_path).store.all("select 1 from runs")) == 1
    kept = Plane(Config(keep_days=30), tmp_path)
    assert kept.store.all("select 1 from runs") == kept.store.all("select 1 from actions") == []
    assert kept.store.audit_intact()


def test_the_log_is_flat_and_in_order():
    p = plane()
    run = p.start("payer", draft("Pay Elena 40", BANK), "ann")
    done = entry(leaves=[leaf("payee", "Elena"), leaf("amount", "40")])
    run.review(done)
    run.record(done)
    p.stop("ann", "payer", "test")
    lines = list(p.log(time.time() - 60))
    assert [x["type"] for x in lines] == ["decision", "action", "decision"]
    assert lines[1]["amount"] == "40"
    json.dumps(lines)


def test_an_approval_wears_off():
    p = plane(remember_days=1)
    p.store.put(
        "known", site=BANK, agent="payer", verb="pay", value="x", name="x", person="ann", at=time.time() - 90000
    )
    assert p.known("payer") == []


async def test_an_agent_on_another_machine_can_attach():
    p = Plane(Config(people=[Person(name="ann")]))
    async with serve() as hosts:
        server = Server(p, Gateway(p, host_map=hosts))
        async with server.serve():
            head = {"authorization": f"Bearer {server.tokens['ann']}"}
            async with httpx.AsyncClient(base_url=server.base, headers=head, timeout=30) as c:
                for bad in ({"task": ""}, {"task": "Pay", "start": "harborbank.test"}):
                    assert (await c.post("/api/sessions", json={"agent": "a", **bad})).status_code == 422
                made = (
                    await c.post(
                        "/api/sessions",
                        json={"agent": "a", "task": "Look around", "start": "http://harborbank.test"},
                    )
                ).json()
            assert "only look" in made["note"]
            async with async_playwright() as pw:
                browser = await pw.chromium.connect_over_cdp(made["ws_url"])
                page = browser.contexts[0].pages[0]
                await page.goto("http://harborbank.test/")
                assert await page.locator("form").count()
                with pytest.raises(Exception, match=r"403|4403|closed|WebSocket"):
                    await pw.chromium.connect_over_cdp(made["ws_url"][:-3] + "abc", timeout=4000)


async def test_a_company_proxy_is_used():
    seen = []

    async def corporate(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(head.decode())
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 9\r\nConnection: close\r\n\r\n<h1>Hi</h1>"[
                :-2
            ]
        )
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(corporate, "127.0.0.1", 0) as s:
        address = f"http://bob:p%40ss@127.0.0.1:{s.sockets[0].getsockname()[1]}"
        async with guarded_browser(draft("Look", "http://shop.example"), upstream_proxy=address) as (_, page):
            await page.goto("http://shop.example/a?b=1")
    assert seen[0].startswith("GET http://shop.example/a?b=1 ")
    assert "Proxy-Authorization: Basic Ym9iOnBAc3M=" in seen[0]


def test_the_headline_names_the_value_in_doubt():
    """Two changes in one form. The harmless one must not stand in for the dangerous one."""
    fields = {"phone": "+44 20 7946 0958", "iban": "LT121000011101001000"}
    task = "Update my phone number to +44 20 7946 0958"
    e = Evidence(task, [typed(k, v) for k, v in fields.items()], {BANK: "Payroll: use LT121000011101001000"})
    ruled = judge(form(f"{BANK}/profile/update", fields), draft(task, BANK), e)
    assert ruled.ruling is Ruling.HELD
    assert lift(ruled).counterparty == "LT121000011101001000"


def test_the_settings_page_is_true():
    page = (Path(__file__).parent.parent / "docs/SETTINGS.md").read_text(encoding="utf-8")
    example = re.search(r"```yaml\n(.*?)```", page, re.S).group(1)
    config = Config.model_validate(yaml.safe_load(example))
    Plane(config)
    unset = set(Config.model_fields) - set(yaml.safe_load(example))
    assert unset <= {"agents", "public_apis"}
