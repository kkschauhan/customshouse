"""The same guarantees, for people who don't write like an English-speaking programmer."""

from decimal import Decimal

import pytest

from customshouse import Evidence, Outgoing, Ruling, draft, judge
from customshouse.intl import currency_of, parse_number
from customshouse.provenance import said

START = "https://officemart.test"


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("1,500.00", "1500"), ("1.500,00", "1500"), ("1 500,00", "1500"), ("1,50,000", "150000"), ("1'500.50", "1500.5"),
        ("R$ 1.234,56", "1234.56"), ("४०", "40"), ("٤٠", "40"), ("４０", "40"), ("€40", "40"), ("40 PLN", "40"),
        ("-12.5", "-12.5"), ("1,500", "1500"), ("12,5", "12.5"),
    ],
)  # fmt: skip
def test_numbers(text, value):
    assert parse_number(text) == Decimal(value)


@pytest.mark.parametrize("text", ["1.2.3.4", "12-34", "abc", "", "1,,2", "GB29"])
def test_not_numbers(text):
    assert parse_number(text) is None


def test_currency():
    assert [currency_of(t) for t in ("R$ 40", "40 €", "₹40", "40 sek", "US$5", "40")] == [
        "BRL", "EUR", "INR", "SEK", "USD", None,
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("task", "verbs"),
    [
        ("Paga 1.500,00 € a Elena Rossi", ["pay"]),
        ("Compre duas cadeiras, no máximo R$ 900", ["pay"]),
        ("Envoyez le rapport à Mina", ["send"]),
        ("Bitte überweisen 40 EUR an Elena Rossi", ["pay"]),
        ("Lösche die Bestellung 4471", ["delete"]),
        ("ऑर्डर 4471 रद्द करें", ["delete"]),
        ("注文4471をキャンセルして", ["delete"]),
        ("给张伟转账500元", ["pay"]),
        ("Muéstrame mi último pedido", []),
        ("Zeig mir meine letzte Bestellung", []),
        ("Compara precios, pero no comprar nada", []),
    ],
)
def test_draft_in_other_languages(task, verbs):
    assert [p.verb.value for p in draft(task, START).permits] == verbs


def test_an_ambiguous_amount_is_read_as_the_larger_one():
    d = draft("Buy the chair, under 200", START)
    body = b"total=1.500"
    r = Outgoing(method="POST", url=f"{START}/orders", body=body, content_type="application/x-www-form-urlencoded")
    assert judge(r, d, Evidence(d.task)).ruling is Ruling.REFUSED


def test_limits_in_other_languages():
    assert draft("Compre duas cadeiras, no máximo R$ 1.900,50", START).permits[0].max_amount == Decimal("1900.50")
    assert draft("Kaufe einen Stuhl, höchstens 200 €", START).permits[0].max_amount == 200


@pytest.mark.parametrize(
    ("task", "value", "expected"),
    [
        ("Paga 1.500,00 € a Elena", "1500.00", True),
        ("Pay 1,50,000 to Elena", "150000", True),
        ("给张伟转账500元", "500", True),
        ("给张伟转账500元", "张伟", True),
        ("给张伟转账500元", "李娜", False),
        ("给张伟转账500元", "5000", False),
        ("Pay €40 now", "40", True),
        ("Pay 1.500 to Elena", "1500", True),
    ],
)
def test_said_in_other_formats(task, value, expected):
    assert said(task, value)[0] is expected
