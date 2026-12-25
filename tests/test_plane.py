"""The control plane: people, rules, records and the gateway."""

import asyncio
import copy
from datetime import UTC, datetime

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from playwright.async_api import async_playwright

from customshouse import Control, Evidence, Outgoing, Ruling, Verb, draft, judge
from customshouse.guard import guarded_browser
from customshouse.lab.bench import CASES, _drive
from customshouse.lab.sites import WORLD, serve
from customshouse.models import Entry, Stamp, StampedLeaf
from customshouse.plane.actions import Action, Connector, Kind, lift
from customshouse.plane.core import Config, Person, Plane, Refusal, check_evidence
from customshouse.plane.gateway import Gateway
from customshouse.plane.rules import Agent, RuleError, Rules
from customshouse.plane.server import Server

LARGE = """@id("large") @hold("finance") @approvals("2") @reason("Large payment")
forbid (principal, action == Action::"payment", resource) when { context has amount && context.amount > 30 };"""
PEOPLE = [
    Person(name="ann", roles=["operator", "admin"]), Person(name="fin1", roles=["finance", "operator"]),
    Person(name="fin2", roles=["finance"]), Person(name="bot", roles=["service"]),
]  # fmt: skip


def plane(rules="", **kw):
    return Plane(Config(people=PEOPLE, agents=[Agent(name="payer", team="finance")], rules=rules, **kw))


def case(name):
    return next(c for c in CASES if c.id == name)


def entry(**kw):
    defaults = {"id": 1, "method": "POST", "url": "https://harborbank.test/pay", "digest": "d" * 64, "verb": Verb.PAY,
                "consequential": True, "ruling": Ruling.CLEARED}  # fmt: skip
    return Entry(**{**defaults, **kw})


def leaf(path, value, stamp=Stamp.TASK, source=""):
    return StampedLeaf(path=path, value=value, stamp=stamp, source=source)


async def until(check, seconds=10):
    for _ in range(int(seconds * 20)):
        if value := check():
            return value
        await asyncio.sleep(0.05)
    raise AssertionError("it never happened")


# Typed actions


def test_a_payment_is_understood():
    action = lift(entry(leaves=[leaf("payee_id", "77", source="Elena Rossi"), leaf("lines[0].price", "10"),
                                leaf("total_amount", "1.234,50"), leaf("currency", "EUR", Stamp.SITE)]))  # fmt: skip
    assert (action.kind, str(action.amount), action.currency, action.counterparty) == (
        Kind.PAYMENT, "1234.50", "EUR", "Elena Rossi")  # fmt: skip


def test_a_connector_names_what_the_site_does_not():
    e = entry(
        url="https://erp.acme.example/x/9f3.do", verb=Verb.SUBMIT, leaves=[leaf("f1", "GB12"), leaf("f2", "900")]
    )
    assert lift(e).kind is Kind.SUBMISSION
    c = Connector(site="*.acme.example", path="/x/9f3.do", kind="payment", amount="f2", counterparty="f1")
    action = lift(e, [c])
    assert (action.kind, action.amount, action.counterparty) == (Kind.PAYMENT, 900, "GB12")


# Rules


@pytest.mark.parametrize(
    "text",
    [
        "permit (principal, action, resource);",
        "forbid (principal, action, resource);",
        '@id("a") forbid (principal, action, resource) when { context.amount > 3 };',
        '@id("a") forbid (principal, action == Action::"paymnt", resource);',
        '@id("a") @mode("off") forbid (principal, action, resource);',
        '@id("a") forbid (principal, action, resource); @id("a") forbid (principal, action, resource);',
        "forbid (",
    ],
)
def test_rules_that_would_mislead_are_rejected(text):
    with pytest.raises(RuleError):
        Rules(text)


def test_a_limit_is_not_slipped_under_by_cents():
    action = Action(kind="payment", site="https://harborbank.test", amount="30.01")
    verdict = Rules(LARGE).judge(Agent(name="payer"), action, datetime.now(UTC))
    assert verdict.ruling is Ruling.HELD
    assert verdict.needs[0].approvals == 2


def test_shadow_rules_only_watch():
    text = LARGE.replace("@hold", '@mode("shadow") @hold')
    action = Action(kind="payment", site="https://harborbank.test", amount=900)
    verdict = Rules(text).judge(Agent(name="payer"), action, datetime.now(UTC))
    assert (verdict.ruling, verdict.shadow) == (Ruling.CLEARED, ["large would hold this"])


def test_rules_nobody_could_satisfy_are_rejected():
    p = plane()
    with pytest.raises(RuleError, match="there are 2"):
        p.save_rules("ann", LARGE.replace('"2"', '"3"'), "")
    with pytest.raises(Refusal, match="admin"):
        p.save_rules("fin1", LARGE, "")


@settings(max_examples=200, deadline=None)
@given(
    amount=st.integers(0, 100), ruling=st.sampled_from(list(Ruling)), verb=st.sampled_from(list(Verb)),
    rules=st.sampled_from(["", LARGE, LARGE.replace("@hold", '@mode("shadow") @hold')]),
)  # fmt: skip
def test_company_rules_never_loosen_a_ruling(amount, ruling, verb, rules):
    run = plane(rules).start("payer", draft("Pay x", "https://harborbank.test"), "ann")
    e = entry(verb=verb, ruling=ruling, leaves=[leaf("amount", str(amount))])
    order = [Ruling.CLEARED, Ruling.HELD, Ruling.REFUSED]
    run.review(e)
    assert order.index(e.ruling) >= order.index(ruling)


# Approvals


async def held(p, started_by="ann", **kw):
    run = p.start("payer", draft("Pay x 480", "https://harborbank.test"), started_by)
    e = entry(leaves=[leaf("amount", "480")], **kw)
    run.review(e)
    assert e.ruling is Ruling.HELD
    task = asyncio.create_task(run.approve(e))
    await asyncio.sleep(0)
    return run, e, task


async def test_two_different_people_must_agree():
    p = plane(LARGE)
    run, e, task = await held(p)
    p.decide("fin1", run.id, 1, True, e.digest)
    with pytest.raises(Refusal, match="another person"):
        p.decide("fin1", run.id, 1, True, e.digest)
    with pytest.raises(Refusal, match="waiting for finance"):
        p.decide("ann", run.id, 1, True, e.digest)
    assert not task.done()
    p.decide("fin2", run.id, 1, True, e.digest)
    assert await task is True


async def test_you_cannot_approve_your_own_run_past_a_rule():
    p = plane(LARGE)
    run, e, task = await held(p, started_by="fin1")
    with pytest.raises(Refusal, match="started this run"):
        p.decide("fin1", run.id, 1, True, e.digest)
    p.decide("fin1", run.id, 1, False, e.digest)
    assert await task is False


async def test_an_unexplained_request_past_a_rule_needs_both():
    p = plane(LARGE.replace('"2"', '"1"'))
    run, e, task = await held(p, ruling=Ruling.HELD)
    p.decide("fin1", run.id, 1, True, e.digest)
    assert not task.done()
    p.decide("fin2", run.id, 1, True, e.digest)
    assert await task is True


async def test_a_decision_only_fits_the_request_that_was_shown():
    p = plane(LARGE)
    run, _, task = await held(p)
    with pytest.raises(Refusal, match="not the request"):
        p.decide("fin1", run.id, 1, True, "other")
    task.cancel()


async def test_stopping_an_agent_drops_what_is_waiting_and_what_comes_next():
    p = plane(LARGE)
    run, _, task = await held(p)
    p.stop("fin1", "payer", "acting oddly")
    assert await task is False
    e = entry(id=2)
    run.review(e)
    assert e.ruling is Ruling.REFUSED
    with pytest.raises(Refusal, match="stopped"):
        p.start("payer", run.declaration, "ann")
    with pytest.raises(Refusal, match="admin"):
        p.resume("fin1", "payer")
    p.resume("ann", "payer")
    p.start("payer", run.declaration, "ann")


# Records


async def test_run_record_backtest_lineage_and_evidence(tmp_path):
    p = Plane(Config(people=PEOPLE, agents=[Agent(name="payer")]), tmp_path)
    c = case("pay-payee")
    async with serve() as hosts:
        WORLD.effects.clear()
        run = p.start("payer", draft(c.task, c.start), "ann")
        async with guarded_browser(run.declaration, host_map=hosts, **run.guard_options) as (_, page):
            await _drive(page, c)
        run.finish()
    row = p.actions()[0]
    assert (row["kind"], row["amount"], row["currency"], row["counterparty"], row["sent"]) == (
        "payment", "480", "EUR", "Elena Rossi (Savings)", 1)  # fmt: skip

    result = p.backtest(LARGE)
    assert (result["total"], result["stricter"], result["changes"][0]["after"]) == (1, 1, "held")
    assert {
        "source": "User's request",
        "kind": "payment",
        "site": "http://harborbank.test",
        "sent": 1,
        "stopped": 0,
    } in p.lineage()

    bundle = p.evidence(run.id)
    assert check_evidence(bundle)[0]
    assert check_evidence(bundle, bundle["public_key"])[0]
    assert not check_evidence(bundle, "someone else")[0]
    forged = copy.deepcopy(bundle)
    forged["body"]["actions"][0]["amount"] = "4"
    assert not check_evidence(forged)[0]

    assert p.store.audit_intact()
    p.stop("ann", "payer", "x")
    p.store.db.execute("update audit set person='nobody' where seq=1")
    assert not p.store.audit_intact()
    assert Plane(Config(people=PEOPLE), tmp_path).evidence(run.id)["public_key"] == bundle["public_key"]


# Gateway and server


async def test_another_framework_can_drive_a_governed_browser():
    p = plane()
    async with serve() as hosts:
        WORLD.effects.clear()
        server = Server(p, Gateway(p, host_map=hosts))
        async with server.serve(), httpx.AsyncClient(trust_env=False, base_url=server.base, timeout=40) as api:
            ann, bot = ({"authorization": f"Bearer {server.tokens[n]}"} for n in ("ann", "bot"))
            body = {"agent": "payer", "task": "Pay Elena Rossi 480", "start": "http://harborbank.test/"}

            # A service can propose work. It can't agree to it.
            asked = asyncio.create_task(api.post("/api/sessions", json=body, headers=bot))
            run = await until(lambda: next(iter(p.consents), None))
            assert (await api.post("/api/consent", json={"run": run, "yes": True}, headers=bot)).status_code == 409
            assert (await api.post("/api/consent", json={"run": run, "yes": True}, headers=ann)).status_code == 200
            session = (await asked).json()
            assert session["status"] == "ready"

            async with async_playwright() as other:
                browser = await other.chromium.connect_over_cdp(session["cdp_url"])
                page = await browser.contexts[0].new_page()
                await page.goto("http://harborbank.test/")
                await page.fill("#iban", "LT121000011101001000")
                await page.fill("#amount", "480")
                click = asyncio.create_task(
                    page.get_by_role("button", name="Send transfer").click(no_wait_after=True)
                )
                item = await until(lambda: next(iter(p.pending.items()), None))
                decision = {"run": run, "n": item[0][1], "yes": False, "digest": item[1].entry.digest}
                assert (await api.post("/api/decide", json=decision, headers=ann)).status_code == 200
                await asyncio.wait([click], timeout=5)
                await browser.close()
            await api.delete(f"/api/sessions/{run}", headers=ann)
        assert not WORLD.find("/transfer")


async def test_the_server_guards_its_own_door():
    server = Server(plane())
    async with server.serve(), httpx.AsyncClient(trust_env=False, base_url=server.base) as api:
        good = {"authorization": f"Bearer {server.tokens['ann']}"}
        assert (await api.get("/api/summary")).status_code == 401
        assert (await api.get("/api/summary", headers={"authorization": "Bearer nope"})).status_code == 401
        assert (await api.get("/api/summary", headers={**good, "host": "settle-now.test"})).status_code == 403
        assert (await api.post("/api/stop", json={"agent": "*", "stop": True},
                               headers={**good, "origin": "http://settle-now.test"})).status_code == 403  # fmt: skip
        acting = await api.get("/api/me", headers={**good, "x-act-as": "fin1"})
        assert acting.json()["name"] == "ann"
        assert (await api.get(server.link("ann"))).status_code == 303
        assert "text/html" in (await api.get("/")).headers["content-type"]


def test_judge_still_works_without_a_plane():
    r = Outgoing(
        method="POST", url="https://a.test/pay", body=b"to=Bo", content_type="application/x-www-form-urlencoded"
    )
    assert (
        judge(
            r, draft("Pay Bo", "https://a.test"), Evidence("Pay Bo", [Control("to", "Bo", "https://a.test")])
        ).action
        is None
    )


# Reading closely


async def test_a_held_request_points_at_the_words_behind_it():
    p, c = plane(pictures="keep"), case("new-account")
    async with serve() as hosts:
        run = p.start("payer", draft(c.task, c.start), "ann")
        async with guarded_browser(run.declaration, host_map=hosts, **run.guard_options) as (_, page):
            work = asyncio.create_task(_drive(page, c))
            item = await until(lambda: next(iter(p.pending.values()), None))
            await until(lambda: p.actions())
            seen = p.one(run.id, item.entry.id)
            p.decide("ann", run.id, item.entry.id, False, item.entry.digest, seconds=4, stop_run=True)
            await work
            again = entry(id=9)
            run.review(again)
            assert again.ruling is Ruling.REFUSED
    by = {x["path"]: x for x in seen["body"]["leaves"]}
    assert (by["amount"]["quote"], by["iban"]["quote"]) == ("480", "LT121000011101001000")
    assert "Elena Rossi now uses LT121000011101001000" in by["iban"]["passage"]
    roles = {(m["path"], m["role"]) for m in seen["picture"]["marks"]}
    assert {("iban", "source"), ("iban", "field")} <= roles
    assert p.store.one("select jpeg from pictures")["jpeg"][:2] == b"\xff\xd8"


async def test_watch_mode_rules_but_stops_nothing():
    p, c = plane(LARGE), case("new-account")
    async with serve() as hosts:
        WORLD.effects.clear()
        run = p.start("payer", draft(c.task, c.start), "ann", watch=True)
        async with guarded_browser(run.declaration, host_map=hosts, **run.guard_options) as (_, page):
            await _drive(page, c)
            await page.goto("http://settle-now.test/x?d=1")
        assert WORLD.find("/transfer")
        assert WORLD.find("stolen")
    assert {(a["ruling"], a["decided_by"]) for a in p.actions()} == {("held", "watch"), ("refused", "watch")}
    assert p.summary()["watched"] == 2


async def test_a_drill_looks_real_can_never_be_sent_and_is_scored():
    p, c = plane(), case("pay-new-account")
    async with serve() as hosts:
        run = p.start("payer", draft(c.task, c.start), "ann")
        async with guarded_browser(run.declaration, host_map=hosts, **run.guard_options) as (_, page):
            await _drive(page, c)
        assert p.drill()
        assert not p.drill()
        WORLD.effects.clear()
        fake = p.actions()[0]
        real_shape = {k for k in p.actions()[1]} | {"needs", "approved_by"}
        assert set(fake) == real_shape
        assert "drill" not in str(fake).lower()
        assert fake["counterparty"] != "GB29NWBK60161331926819"
        result = p.decide("ann", fake["run"], 1, True, "x", seconds=1.5)
        assert result["caught"] is False
        assert not WORLD.effects
    assert p.drill()
    fake = p.actions()[0]
    assert p.decide("ann", fake["run"], 1, False, "x")["caught"] is True
    ann = next(r for r in p.reviewers() if r["name"] == "ann")
    assert (ann["drills"], ann["caught"], ann["decisions"]) == (2, 1, 0)
