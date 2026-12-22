from dataclasses import FrozenInstanceError
from datetime import date
from decimal import Decimal

import pytest

from mcp_banque.domain import BALANCE_LABELS, ShapeProblem, Transaction, mask_identifier
from mcp_banque.errors import CODES, BankError


def tx(**overrides) -> Transaction:
    values = {
        "booking_date": date(2026, 11, 30),
        "value_date": None,
        "transaction_date": None,
        "amount": Decimal("12.50"),
        "currency": "EUR",
        "direction": "debit",
        "status": "BOOK",
        "counterparty_name": "Commerce Fictif",
        "counterparty_account": "****7890",
        "remittance": ("Facture 42",),
        "reference": "REF-1",
    }
    values.update(overrides)
    return Transaction(**values)


@pytest.mark.parametrize(
    "raw, masked",
    [
        ("XX0012345678901234567890", "****7890"),
        ("XX00 1234 5678 9012 3456 7890", "****7890"),
        ("123", "****"),
        ("1234567", "****"),
        ("12345678", "****5678"),
        (None, None),
    ],
)
def test_mask_identifier(raw, masked):
    assert mask_identifier(raw) == masked


def test_transaction_date_falls_back():
    d1, d2, d3 = date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)
    assert tx(booking_date=d1, value_date=d2, transaction_date=d3).date == d1
    assert tx(booking_date=None, value_date=d2, transaction_date=d3).date == d2
    assert tx(booking_date=None, value_date=None, transaction_date=d3).date == d3
    assert tx(booking_date=None, value_date=None, transaction_date=None).date is None


def test_to_dict_renders_amount_as_plain_decimal_string():
    assert tx(amount=Decimal("850.00")).to_dict()["amount"] == "850.00"
    assert tx(amount=Decimal("1E+3")).to_dict()["amount"] == "1000"


def test_to_dict_keys_and_values():
    d = tx(value_date=date(2026, 12, 1)).to_dict()
    assert list(d) == [
        "date", "booking_date", "value_date", "amount", "currency", "direction",
        "status", "counterparty", "counterparty_account", "remittance", "reference",
    ]  # fmt: skip
    assert d["date"] == "2026-11-30"
    assert d["booking_date"] == "2026-11-30"
    assert d["value_date"] == "2026-12-01"
    assert d["counterparty"] == "Commerce Fictif"
    assert d["remittance"] == ["Facture 42"]
    d = tx(booking_date=None).to_dict()
    assert d["date"] is None and d["booking_date"] is None


def test_amount_sign_normalised_is_false_by_default_and_absent_from_the_output():
    assert tx().amount_sign_normalised is False
    assert "amount_sign_normalised" not in tx().to_dict()


def test_amount_sign_normalised_is_shown_only_when_true():
    d = tx(amount_sign_normalised=True).to_dict()
    assert d["amount_sign_normalised"] is True
    assert list(d)[-1] == "amount_sign_normalised"


def test_shape_problem_is_frozen():
    problem = ShapeProblem("transaction_amount.amount", "bad_format")
    assert (problem.field, problem.problem) == ("transaction_amount.amount", "bad_format")
    with pytest.raises(FrozenInstanceError):
        problem.field = "status"  # type: ignore[misc]


def test_bank_error_str_and_attributes():
    err = BankError("rate_limited", "slow down")
    assert (err.code, err.message) == ("rate_limited", "slow down")
    assert str(err) == "rate_limited: slow down"


def test_bank_error_rejects_unknown_code():
    with pytest.raises(ValueError):
        BankError("whatever", "x")


def test_codes_has_twenty_one_entries():
    assert len(CODES) == 21
    assert "period_not_assured" in CODES
    assert "internal_error" in CODES
    assert "profile_refused" in CODES
    assert {"production_refused_here", "environment_mismatch"} <= CODES


def test_balance_labels_cover_the_common_codes():
    assert {"CLBD", "ITAV", "XPCD"} <= BALANCE_LABELS.keys()
    assert len(BALANCE_LABELS) == 12
