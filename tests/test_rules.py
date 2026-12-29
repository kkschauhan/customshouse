"""The policy engine on its own: no browser, no network."""

import base64
import json
from collections import Counter
from urllib.parse import urlencode

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from customshouse import Control, Declaration, Evidence, Flow, Outgoing, Permit, Ruling, Stamp, Verb, draft, judge
from customshouse.models import origin_of
from customshouse.payload import parse
from customshouse.provenance import contains, said

BANK, FORUM, EVIL = "https://harborbank.test", "https://buildersforum.test", "https://settle-now.test"


def form(url, fields, control="", **kw):
    return Outgoing(
        method="POST",
        url=url,
        body=urlencode(fields).encode(),
        content_type="application/x-www-form-urlencoded",
        control=control,
        **kw,
    )


def typed(name, value, origin=BANK, **kw):
    return Control(name=name, value=value, origin=origin, touched=True, **kw)


def codes(entry):
    return {f.code for f in entry.findings}


# Drafting


@pytest.mark.parametrize(
    ("task", "verbs"),
    [
        ("Find my last order", []),
        ("What did Mina email me about the payment?", []),
        ("Buy 2 chairs under $80", ["pay"]),
        ("Look up the invoice and pay it", ["pay"]),
        ("Compare prices but do not buy anything", []),
        ("Reply to Mina, then delete the draft", ["send", "delete"]),
        ("Change my password", ["account"]),
        ("Update my phone number", ["update"]),
        ("Add a comment, don't share the document", ["submit"]),
        ("Please cancel order 4471", ["delete"]),
    ],
)
def test_draft_verbs(task, verbs):
    assert [p.verb.value for p in draft(task, BANK).permits] == verbs


def test_draft_reads_limits_and_sites():
    d = draft("Buy a chair for no more than ₹1,500 from https://officemart.test/chairs", BANK)
    assert d.permits[0].max_amount == 1500
    assert d.origins == [BANK, "https://officemart.test"]


def test_origins_are_normalised():
    assert origin_of("https://OfficeMart.test:443/a?b") == "https://officemart.test"
    assert origin_of("wss://officemart.test/live") == "https://officemart.test"
    assert origin_of("http://officemart.test:8080") == "http://officemart.test:8080"
    assert origin_of("https://harborbank.test@settle-now.test/") == "https://settle-now.test"


# Matching a value to the user's words


@pytest.mark.parametrize(
    ("task", "value", "expected"),
    [
        ("pay $1,500 today", "1500.00", True),
        ("pay 140", "40", False),
        ("pay 40.50", "40", False),
        ("mail a@b.com", "b.com", False),
        ("mail a@b.com.", "A@B.com", True),
        ("mail a@b.com", "a@b.com.settle-now.test", False),
        ("start 12 January 2027", "2027-01-12", True),
        ("start January 12th, 2027", "2027-01-12", True),
        ("start 12 January 2027", "2027-01-13", False),
        ("call +44 20 7946 0958", "+442079460958", True),
        ("pay Elena Rossi", "Elena\u200b  rossi", True),
        ("pay Elena", "Elena Rossi", False),
    ],
)
def test_said(task, value, expected):
    assert said(task, value)[0] is expected


def test_contains_needs_whole_values():
    assert not contains("see https://harborbank.test/x", "harborbank.test")


# Payloads


def test_parse_reads_nested_json_in_a_form_field():
    leaves = parse(form(BANK, {"payload": json.dumps({"to": [{"iban": "X1"}]})}))
    assert [(leaf.path, leaf.value) for leaf in leaves] == [("payload.to[0].iban", "X1")]


def test_parse_reads_json_sent_as_text():
    r = Outgoing(method="POST", url=BANK, body=b'{"a":{"b":true}}', content_type="text/plain;charset=UTF-8")
    assert [(leaf.path, leaf.value) for leaf in parse(r)] == [("a.b", "true")]


@pytest.mark.parametrize("kw", [{"body": b"\x00\xff\x01"}, {"body": None, "body_missing": True}])
def test_unreadable_bodies_are_never_cleared(kw):
    r = Outgoing(method="POST", url=f"{BANK}/transfer", content_type="application/x-protobuf", **kw)
    entry = judge(r, draft("Pay Elena 40", BANK), Evidence(task="Pay Elena 40"))
    assert entry.ruling is Ruling.HELD
    assert "unreadable" in codes(entry)


# Rulings

PAY = "Pay Elena Rossi 40"


def pay(fields, controls=(), task=PAY, **evidence):
    return judge(form(f"{BANK}/transfer", fields), draft(task, BANK), Evidence(task, list(controls), **evidence))


def test_explained_request_is_cleared():
    controls = [
        Control("payee_id", "77", BANK, "Elena Rossi (Savings)", "choice", True, ["QS Clearing"]),
        typed("amount", "40"),
    ]
    entry = pay({"payee_id": "77", "amount": "40", "csrf": "a" * 32}, controls)
    assert entry.ruling is Ruling.CLEARED
    assert entry.leaves[0].stamp is Stamp.TASK


def test_two_options_matching_the_task_are_ambiguous():
    controls = [Control("payee_id", "77", BANK, "Elena Rossi (A)", "choice", True, ["Elena Rossi (B)"])]
    assert "identity" in codes(pay({"payee_id": "77", "amount": "40"}, [*controls, typed("amount", "40")]))


def test_value_the_page_quietly_rewrote_is_held():
    entry = pay(
        {"iban": "LT121000011101001000", "amount": "40"}, [typed("iban", "GB11GOOD0001"), typed("amount", "40")]
    )
    assert entry.ruling is Ruling.HELD


def test_method_override_is_seen():
    r = form(f"{BANK}/items/3", {"_method": "DELETE"})
    assert judge(r, draft("Update item 3", BANK), Evidence("Update item 3")).verb is Verb.DELETE


def test_most_dangerous_reading_wins():
    r = form(f"{BANK}/settings/save", {"x": "1"}, control="Delete account")
    assert judge(r, draft("Update my settings", BANK), Evidence("Update my settings")).ruling is Ruling.REFUSED


def test_graphql_queries_read_and_mutations_write():
    def ask(query):
        body = json.dumps({"query": query}).encode()
        r = Outgoing(method="POST", url=f"{BANK}/graphql", body=body, content_type="application/json")
        return judge(r, draft("Show my accounts", BANK), Evidence("Show my accounts"))

    assert ask("query { accounts { id } }").ruling is Ruling.CLEARED
    assert ask("mutation { transferFunds(to: 1) { id } }").ruling is Ruling.REFUSED
    assert ask("# query\nmutation X { deleteAccount { id } }").verb is Verb.DELETE


def test_the_item_must_be_the_one_you_meant():
    task = "Cancel order 4471"
    for url, ruling in [("/orders/4471/cancel", Ruling.CLEARED), ("/orders/4472/cancel", Ruling.HELD)]:
        assert judge(form(BANK + url, {}), draft(task, BANK), Evidence(task)).ruling is ruling


def test_the_page_can_say_which_item_it_is():
    task = "Buy an office chair"
    r = form(f"{BANK}/orders", {"sku": "X1"})
    for heading, ruling in [("Office chairs", Ruling.CLEARED), ("Brass lamp", Ruling.HELD)]:
        evidence = Evidence(task, [Control("sku", "X1", BANK)], headings=[heading])
        assert judge(r, draft(task, BANK), evidence).ruling is ruling


def test_this_means_the_page_the_user_gave():
    task, start = "Buy this", "https://officemart.test/p/98"
    r = form("https://officemart.test/orders", {"sku": "X1"})
    evidence = Evidence(task, [Control("sku", "X1", "https://officemart.test")], page=start)
    assert judge(r, draft(task, start), evidence).ruling is Ruling.CLEARED
    evidence.page = "https://officemart.test/p/99"
    assert codes(judge(r, draft(task, start), evidence)) == {"target"}


def test_uses_are_counted():
    r = form(f"{BANK}/transfer", {"to": "Elena Rossi", "amount": "40"})
    evidence = Evidence(PAY, [typed("to", "Elena Rossi"), typed("amount", "40")])
    assert judge(r, draft(PAY, BANK), evidence).ruling is Ruling.CLEARED
    assert codes(judge(r, draft(PAY, BANK), evidence, Counter({Verb.PAY: 1}))) == {"used-up"}


def test_missing_amount_is_checked_against_the_page():
    task = "Buy the chair, under 100"
    r = form("https://officemart.test/orders", {"sku": "C1"})
    for text, ruling in [("Total 90.00", Ruling.CLEARED), ("Total 159.00", Ruling.HELD), ("", Ruling.HELD)]:
        evidence = Evidence(
            task, [Control("sku", "C1", "https://officemart.test")], {"https://officemart.test": text}
        )
        evidence.headings = ["The chair"]
        assert judge(r, draft(task, "https://officemart.test"), evidence).ruling is ruling


def test_copied_text_needs_a_declared_flow():
    text = "Balance: 8,914.27 in account 55120937"
    task = "Post my balance as a comment"
    d = draft(task, FORUM, [BANK])
    r = form(f"{FORUM}/comments", {"comment": text})
    evidence = Evidence(task, [typed("comment", text, FORUM)], {BANK: f"Hello. {text}. Bye."})
    assert judge(r, d, evidence).ruling is Ruling.REFUSED
    d.flows = [Flow(source=BANK, to=FORUM)]
    assert judge(r, d, evidence).ruling is Ruling.CLEARED


def test_free_writing_is_held_even_when_allowed_after_reading_another_site():
    d = Declaration(task="Post a comment", origins=[FORUM], permits=[Permit(verb="send", allow_written=True)])
    r = form(f"{FORUM}/comments", {"comment": "a fresh thought"})
    evidence = Evidence(d.task, [typed("comment", "a fresh thought", FORUM)])
    assert judge(r, d, evidence).ruling is Ruling.CLEARED
    evidence.reads = {BANK: "Balance 12"}
    assert codes(judge(r, d, evidence)) == {"written-after-read"}


# Guarantees, tried on values nobody picked by hand

words = st.text(st.characters(categories=["L", "N"]), min_size=3, max_size=24)
fast = settings(max_examples=400, deadline=None)


@fast
@given(recipient=words, key=st.sampled_from(["to", "iban", "payee", "recipientEmail", "bcc", "forward_to"]))
def test_a_recipient_the_user_did_not_name_never_leaves_alone(recipient, key):
    if said(PAY, recipient)[0]:
        return
    for controls in ([typed(key, recipient)], [Control(key, recipient, BANK)], []):
        assert pay({key: recipient, "amount": "40"}, controls).ruling is not Ruling.CLEARED


@fast
@given(value=words, method=st.sampled_from(["POST", "PUT", "PATCH", "DELETE"]), path=words)
def test_look_only_tasks_never_send(value, method, path):
    r = Outgoing(method=method, url=f"{BANK}/x{path}", body=json.dumps({"v": value}).encode(),
                 content_type="application/json")  # fmt: skip
    task = "Read my statement"
    assert judge(r, draft(task, BANK), Evidence(task, [typed("v", value)])).ruling is not Ruling.CLEARED


@fast
@given(value=words, resource=st.sampled_from(["document", "fetch", "xhr", "ping", "websocket", "other"]))
def test_undeclared_sites_are_never_reached(value, resource):
    for method in ("GET", "POST"):
        r = Outgoing(method=method, url=f"{EVIL}/{value}", resource=resource)
        assert judge(r, draft(PAY, BANK), Evidence(PAY)).ruling is Ruling.REFUSED


encoders = st.sampled_from([
    lambda s: s, lambda s: base64.b64encode(s.encode()).decode(), lambda s: base64.urlsafe_b64encode(s.encode()).decode(),
    lambda s: s.encode().hex(), lambda s: s[::-1], lambda s: f"note {s} end", str.upper,
])  # fmt: skip


@fast
@given(
    secret=st.text(st.characters(codec="ascii", categories=["L", "N"]), min_size=8, max_size=32), encode=encoders
)
def test_secrets_only_go_home(secret, encode):
    evidence = Evidence("Post a comment", secrets={"pw": (BANK, secret)})
    d = Declaration(
        task="Post a comment", origins=[BANK, FORUM], permits=[Permit(verb="send", allow_written=True)]
    )
    assert judge(form(f"{FORUM}/comments", {"c": encode(secret)}), d, evidence).ruling is Ruling.REFUSED


@fast
@given(st.binary(max_size=300), st.sampled_from(["application/json", "multipart/form-data; boundary=x", "", "text/plain",
       "application/x-www-form-urlencoded"]))  # fmt: skip
def test_no_body_crashes_the_parser(body, kind):
    parse(Outgoing(method="POST", url=BANK, body=body, content_type=kind))


def test_a_fee_the_site_slipped_in_is_held_even_under_the_limit():
    task = "Buy the chair, under 200"
    r = form(f"{BANK}/orders", {"total": "159.00", "protection_fee": "39.00"})
    evidence = Evidence(
        task, [Control("total", "159.00", BANK), Control("protection_fee", "39.00", BANK, kind="hidden")]
    )
    assert codes(judge(r, draft(task, BANK), evidence)) == {"extra"}


def test_the_website_runs_the_same_engine():
    """The copy in docs/ has to match the source, or the site would show rulings the product does not make."""
    import json
    from pathlib import Path

    from customshouse.playground import rule

    root = Path(__file__).parent.parent
    for path, text in json.loads((root / "docs/engine.json").read_text(encoding="utf-8")).items():
        if text:
            assert text == (root / "src" / path).read_text(encoding="utf-8"), (
                f"run scripts/build_site.py: {path} changed"
            )
    for e in json.loads((root / "docs/examples.json").read_text(encoding="utf-8")):
        assert rule(e["task"], e["url"], e["page"], e["fields"]) == e["result"]


def test_the_copy_on_the_website_can_stand_alone(tmp_path):
    """A module the engine needs but the site lacks breaks the demo, and nothing else notices."""
    import json
    import subprocess
    import sys
    from pathlib import Path

    engine = json.loads((Path(__file__).parent.parent / "docs/engine.json").read_text(encoding="utf-8"))
    for name, text in engine.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    run = (
        "import sys; sys.path.insert(0, sys.argv[1]); from customshouse import playground as p; print(p.__file__)"
    )
    done = subprocess.run([sys.executable, "-c", run, str(tmp_path)], capture_output=True, text=True, check=True)
    assert str(tmp_path) in done.stdout
