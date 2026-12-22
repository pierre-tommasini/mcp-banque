"""The Enable Banking adapter: API responses become domain types."""

import logging
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from support.fake_api import ACCOUNT_A, ACCOUNT_B, SESSION_ID, FakeApi

from mcp_banque.domain import Account, Application, Balance, SessionState, ShapeProblem, Transaction
from mcp_banque.enablebanking.adapter import FIELDS, PROBLEMS, EnableBankingReader, TransactionList
from mcp_banque.enablebanking.client import ReadOnlyClient
from mcp_banque.errors import BankError

D1 = date(2026, 11, 1)
D30 = date(2026, 11, 30)


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def reader(api: FakeApi) -> EnableBankingReader:
    client = ReadOnlyClient(lambda: "TOKEN", transport=api.transport())
    return EnableBankingReader(client, SESSION_ID)


def _read_all(reader: EnableBankingReader, account: str = ACCOUNT_A) -> tuple[Transaction, ...]:
    return reader.transactions(account, D1, D30).transactions


def _by_remittance(reader: EnableBankingReader, line: str) -> Transaction:
    (found,) = [t for t in _read_all(reader) if line in t.remittance]
    return found


@pytest.fixture
def rent(reader) -> Transaction:
    return _by_remittance(reader, "LOYER NOVEMBRE")


@pytest.fixture
def nodate(reader) -> Transaction:
    (found,) = [t for t in _read_all(reader) if t.remittance == ()]
    return found


def _transaction_requests(api: FakeApi) -> list:
    return [r for r in api.requests if r.url.path.endswith("/transactions")]


_UNREADABLE_SENTENCE = "The aggregator returned a response that could not be read ({}: {})."
MARKER = "VALEUR-TEMOIN-7731"


def _aggregator_error(call) -> BankError:
    with pytest.raises(BankError) as error:
        call()
    assert error.value.code == "aggregator_error"
    assert error.value.__cause__ is None
    return error.value


# Application, session, accounts, balances


def test_application(reader):
    assert reader.application() == Application("SANDBOX", True)


def test_application_follows_the_fake(api, reader):
    api.environment, api.active = "PRODUCTION", False
    assert reader.application() == Application("PRODUCTION", False)


def test_session_state(reader):
    assert reader.session() == SessionState(
        "AUTHORIZED", datetime(2027, 1, 1, tzinfo=UTC), (ACCOUNT_A, ACCOUNT_B)
    )


def test_session_is_read_with_the_session_id(api, reader):
    reader.session()
    assert [r.url.path for r in api.requests] == ["/sessions/" + SESSION_ID]


def test_session_without_valid_until(api, reader):
    api.valid_until = None
    assert reader.session().valid_until is None


@pytest.mark.parametrize("value", ["2027-01-01", "2027-01-01T00:00:00", "soon"])
def test_session_valid_until_without_offset_or_unreadable(api, reader, value):
    api.valid_until = value
    error = _aggregator_error(reader.session)
    assert error.message == _UNREADABLE_SENTENCE.format("access.valid_until", "bad_format")


def test_account_is_masked(reader):
    assert reader.account(ACCOUNT_A) == Account(ACCOUNT_A, "Titulaire Fictif", "EUR", "CACC", "****7890")


def test_account_b(reader):
    assert reader.account(ACCOUNT_B) == Account(ACCOUNT_B, "Titulaire Fictif", "EUR", "SVGS", "****3210")


def test_account_with_other_identification(api, reader):
    api.accounts[ACCOUNT_A]["account_id"] = {
        "other": {"identification": "XX-OTHER-00001234", "scheme_name": "BBAN"}
    }
    assert reader.account(ACCOUNT_A).identification == "****1234"


def test_unknown_account(reader):
    with pytest.raises(BankError) as error:
        reader.account("44444444-4444-4444-8444-444444444444")
    assert error.value.code == "unknown_account"


def _details_requests(api: FakeApi) -> list:
    return [r for r in api.requests if r.url.path.endswith("/details")]


def test_account_details_are_read_once_per_reader(api, reader):
    first = reader.account(ACCOUNT_A)
    assert reader.account(ACCOUNT_A) == first
    assert len(_details_requests(api)) == 1
    reader.account(ACCOUNT_B)
    assert len(_details_requests(api)) == 2
    # A rebuilt reader starts from nothing: nothing is kept on disk or between readers.
    rebuilt = EnableBankingReader(ReadOnlyClient(lambda: "TOKEN", transport=api.transport()), SESSION_ID)
    rebuilt.account(ACCOUNT_A)
    assert len(_details_requests(api)) == 3


def test_an_account_read_that_failed_is_not_kept(api, reader):
    api.accounts[ACCOUNT_A]["currency"] = None
    _aggregator_error(lambda: reader.account(ACCOUNT_A))
    api.accounts[ACCOUNT_A]["currency"] = "EUR"
    assert reader.account(ACCOUNT_A).currency == "EUR"
    assert len(_details_requests(api)) == 2


def test_an_account_without_currency_code_keeps_what_the_aggregator_sends(api, reader):
    # The aggregator writes `XXX` when the bank gives no currency: accepted as it is.
    api.accounts[ACCOUNT_A]["currency"] = "XXX"
    assert reader.account(ACCOUNT_A).currency == "XXX"


def test_balances(reader):
    assert reader.balances(ACCOUNT_A)[0] == Balance(
        "CLBD", "closing booked", Decimal("1234.56"), "EUR", date(2026, 11, 30)
    )


def test_balance_without_reference_date(reader):
    assert reader.balances(ACCOUNT_A)[1] == Balance(
        "ITAV", "interim available", Decimal("1200.00"), "EUR", None
    )


def test_balance_with_an_uncommon_type_has_no_label(api, reader):
    api.balances[ACCOUNT_A][0]["balance_type"] = "ZZZZ"
    assert reader.balances(ACCOUNT_A)[0].label is None


# Pagination


def test_transactions_follow_every_page(api, reader):
    result = reader.transactions(ACCOUNT_A, date(2026, 11, 1), date(2026, 11, 30))
    assert isinstance(result, TransactionList)
    assert len(result.transactions) == 24 and result.complete is True
    assert len(_transaction_requests(api)) == 3


def test_same_parameters_on_every_page(api, reader):
    reader.transactions(ACCOUNT_A, D1, D30)
    params = [dict(r.url.params) for r in _transaction_requests(api)]
    assert params == [
        {"date_from": "2026-11-01", "date_to": "2026-11-30"},
        {"date_from": "2026-11-01", "date_to": "2026-11-30", "continuation_key": "page-1"},
        {"date_from": "2026-11-01", "date_to": "2026-11-30", "continuation_key": "page-2"},
    ]


def test_no_strategy_parameter_is_sent(api, reader):
    # `longest` would turn a period the bank no longer serves into an empty list.
    reader.transactions(ACCOUNT_A, D1, D30)
    assert api.requests
    assert all("strategy" not in r.url.params for r in api.requests)
    assert all("longest" not in str(r.url) for r in api.requests)


def test_every_request_is_a_get_on_the_account_path(api, reader):
    reader.transactions(ACCOUNT_A, D1, D30)
    assert {(r.method, r.url.path) for r in api.requests} == {
        ("GET", "/accounts/" + ACCOUNT_A + "/transactions")
    }


def test_page_cap_gives_incomplete(api, reader):
    result = reader.transactions(ACCOUNT_A, D1, D30, max_pages=1)
    assert result.complete is False
    assert len(result.transactions) == 10
    assert len(_transaction_requests(api)) == 1


def test_page_cap_reached_on_the_last_page_is_complete(api, reader):
    result = reader.transactions(ACCOUNT_A, D1, D30, max_pages=3)
    assert result.complete is True and len(result.transactions) == 24


def test_empty_page_with_a_key_is_followed(api, reader):
    api.leading_empty_pages = 2
    result = reader.transactions(ACCOUNT_A, D1, D30)
    assert len(result.transactions) == 24 and result.complete is True
    assert len(_transaction_requests(api)) == 5


def test_empty_answer_is_complete(api, reader):
    api.transactions[ACCOUNT_A] = []
    result = reader.transactions(ACCOUNT_A, D1, D30)
    assert result == TransactionList((), True)


def test_account_b_has_one_operation(reader):
    (savings,) = _read_all(reader, ACCOUNT_B)
    assert (savings.amount, savings.direction, savings.counterparty_name) == (
        Decimal("100.00"),
        "credit",
        "Société Exemple SARL",
    )


# Operations


def test_credit_takes_the_debtor_as_counterparty(rent):
    assert rent.counterparty_name == "Société Exemple SARL" and rent.counterparty_account == "****4321"


def test_rent_in_full(rent):
    assert rent == Transaction(
        booking_date=date(2026, 11, 5),
        value_date=None,
        transaction_date=None,
        amount=Decimal("850.00"),
        currency="EUR",
        direction="credit",
        status="booked",
        counterparty_name="Société Exemple SARL",
        counterparty_account="****4321",
        remittance=("LOYER NOVEMBRE",),
        reference="REF-0001",
    )


def test_debit_takes_the_creditor_as_counterparty(reader):
    purchase = _by_remittance(reader, "CARTE 07")
    assert purchase.direction == "debit"
    assert purchase.amount == Decimal("16.00")
    assert purchase.counterparty_name == "Commerce Exemple 07"
    assert purchase.counterparty_account is None
    assert purchase.reference == "REF-107"


def test_debit_ignores_the_debtor(api, reader):
    api.transactions[ACCOUNT_A][0]["debtor"] = {"name": "Titulaire Fictif"}
    first = reader.transactions(ACCOUNT_A, D1, D30).transactions[0]
    assert first.direction == "debit" and first.counterparty_name == "Commerce Exemple 01"


def test_status_mapping(api, reader):
    api.transactions[ACCOUNT_A][0]["status"] = "HOLD"
    statuses = [t.status for t in _read_all(reader)]
    assert statuses[0] == "HOLD"
    assert statuses.count("pending") == 1
    assert statuses.count("booked") == 22


def test_pending_operation(reader):
    pending = _by_remittance(reader, "ACOMPTE")
    assert pending.status == "pending"
    assert pending.booking_date is None and pending.value_date == date(2026, 11, 28)
    assert pending.date == date(2026, 11, 28)
    assert pending.counterparty_name == "Autre Payeur" and pending.counterparty_account is None


def test_optional_fields_absent(reader):
    refund = _by_remittance(reader, "REMBOURSEMENT DUPONT ET FILS")
    assert refund.counterparty_name is None
    assert refund.counterparty_account is None
    assert refund.reference is None


def test_reference_falls_back_to_reference_number(api, reader):
    operation = api.transactions[ACCOUNT_A][0]
    del operation["entry_reference"]
    operation["reference_number"] = "RF-FICTIF-01"
    assert reader.transactions(ACCOUNT_A, D1, D30).transactions[0].reference == "RF-FICTIF-01"


def test_counterparty_account_falls_back_to_other_identification(api, reader):
    api.transactions[ACCOUNT_A][0]["creditor_account"] = {"other": {"identification": "XX-AUTRE-5678"}}
    assert reader.transactions(ACCOUNT_A, D1, D30).transactions[0].counterparty_account == "****5678"


def test_transaction_without_any_date(nodate):
    assert nodate.date is None
    assert (nodate.amount, nodate.direction, nodate.status) == (Decimal("5.00"), "debit", "booked")


def test_transaction_date_is_read(api, reader):
    api.transactions[ACCOUNT_A][0]["transaction_date"] = "2026-10-31"
    assert reader.transactions(ACCOUNT_A, D1, D30).transactions[0].transaction_date == date(2026, 10, 31)


def test_remittance_lines_are_not_masked(api, reader):
    api.transactions[ACCOUNT_A][0]["remittance_information"] = ["VERS XX0012345678901234567890"]
    first = reader.transactions(ACCOUNT_A, D1, D30).transactions[0]
    assert first.remittance == ("VERS XX0012345678901234567890",)


@pytest.mark.parametrize("status, code", [("pending", "PDNG"), ("booked", "BOOK")])
def test_status_filter_is_sent_as_api_code(api, reader, status, code):
    result = reader.transactions(ACCOUNT_A, D1, D30, status=status)
    requests = _transaction_requests(api)
    assert requests and all(r.url.params.get("transaction_status") == code for r in requests)
    assert {t.status for t in result.transactions} == {status}


def test_no_status_filter_sends_no_parameter(api, reader):
    reader.transactions(ACCOUNT_A, D1, D30)
    assert all("transaction_status" not in r.url.params for r in api.requests)


# Unreadable operations: set aside and counted, the others come out


def _three_operations(api: FakeApi) -> list[dict]:
    """Keep three operations on account A, served on one page; return them for damaging."""
    operations = api.transactions[ACCOUNT_A][:3]
    api.transactions[ACCOUNT_A] = operations
    return operations


def _money(amount, currency="EUR") -> dict:
    return {"currency": currency, "amount": amount}


DAMAGES = [
    ({"transaction_amount": None}, "transaction_amount", "missing"),
    ({"transaction_amount": _money(MARKER)}, "transaction_amount.amount", "bad_format"),
    ({"transaction_amount": _money(12)}, "transaction_amount.amount", "wrong_type"),
    ({"credit_debit_indicator": MARKER}, "credit_debit_indicator", "unknown_value"),
    ({"status": None}, "status", "missing"),
    ({"booking_date": MARKER}, "booking_date", "bad_format"),
    ({"remittance_information": MARKER}, "remittance_information", "wrong_type"),
]
MORE_DAMAGES = [
    ({"transaction_amount": MARKER}, "transaction_amount", "wrong_type"),
    ({"transaction_amount": {"currency": "EUR"}}, "transaction_amount.amount", "missing"),
    ({"transaction_amount": _money(12.5)}, "transaction_amount.amount", "wrong_type"),
    ({"transaction_amount": _money("NaN")}, "transaction_amount.amount", "bad_format"),
    ({"transaction_amount": _money("Infinity")}, "transaction_amount.amount", "bad_format"),
    ({"transaction_amount": _money("-Infinity")}, "transaction_amount.amount", "bad_format"),
    ({"transaction_amount": _money("sNaN")}, "transaction_amount.amount", "bad_format"),
    ({"transaction_amount": {"amount": "1.00"}}, "transaction_amount.currency", "missing"),
    ({"transaction_amount": _money("1.00", [MARKER])}, "transaction_amount.currency", "wrong_type"),
    ({"credit_debit_indicator": None}, "credit_debit_indicator", "missing"),
    ({"credit_debit_indicator": 1}, "credit_debit_indicator", "wrong_type"),
    ({"status": 7}, "status", "wrong_type"),
    ({"booking_date": "01/11/2026"}, "booking_date", "bad_format"),
    ({"booking_date": "2026-02-30"}, "booking_date", "bad_format"),
    ({"booking_date": 20261101}, "booking_date", "wrong_type"),
    ({"value_date": MARKER}, "value_date", "bad_format"),
    ({"transaction_date": MARKER}, "transaction_date", "bad_format"),
    ({"remittance_information": [MARKER, 7]}, "remittance_information", "wrong_type"),
    ({"creditor": MARKER}, "creditor", "wrong_type"),
    ({"creditor": {"name": [MARKER]}}, "creditor", "wrong_type"),
    ({"creditor_account": MARKER}, "creditor_account", "wrong_type"),
    ({"creditor_account": {"iban": 7}}, "creditor_account", "wrong_type"),
    ({"creditor_account": {"other": {"identification": [MARKER]}}}, "creditor_account", "wrong_type"),
    ({"entry_reference": [MARKER]}, "entry_reference", "wrong_type"),
    ({"entry_reference": None, "reference_number": [MARKER]}, "reference_number", "wrong_type"),
]


@pytest.mark.parametrize("damage, field, problem", DAMAGES)
def test_an_unreadable_operation_is_set_aside_with_its_shape(api, reader, damage, field, problem):
    first, middle, last = _three_operations(api)
    middle.update(damage)
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert len(read.transactions) == 2
    assert read.set_aside == (ShapeProblem(field, problem),)
    assert [t.remittance for t in read.transactions] == [
        tuple(first["remittance_information"]),
        tuple(last["remittance_information"]),
    ]
    assert read.complete is True  # `complete` keeps its pagination meaning


@pytest.mark.parametrize("damage, field, problem", MORE_DAMAGES)
def test_every_operation_field_has_its_shape(api, reader, damage, field, problem):
    # Each operation of the page is a debit: its counterparty is the creditor.
    _, middle, _ = _three_operations(api)
    assert middle["credit_debit_indicator"] == "DBIT"
    middle.update(damage)
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert (len(read.transactions), read.set_aside) == (2, (ShapeProblem(field, problem),))


def test_an_item_that_is_not_an_object_is_set_aside(api, reader):
    api.fail_with = (200, {"transactions": [["not", "an", "object"]], "continuation_key": None})
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert read == TransactionList((), True, (ShapeProblem("transaction", "wrong_type"),))


def test_a_null_item_is_set_aside_as_a_missing_operation(api, reader):
    api.fail_with = (200, {"transactions": [None], "continuation_key": None})
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert read == TransactionList((), True, (ShapeProblem("transaction", "missing"),))


def test_an_unreadable_reference_number_is_reported_under_its_own_name(api, reader):
    _, middle, _ = _three_operations(api)
    del middle["entry_reference"]
    middle["reference_number"] = [MARKER]
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert read.set_aside == (ShapeProblem("reference_number", "wrong_type"),)


def test_a_negative_debit_is_made_positive_and_flagged(api, reader):
    _, middle, _ = _three_operations(api)
    middle["transaction_amount"]["amount"] = "-12.50"
    middle["credit_debit_indicator"] = "DBIT"
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert read.set_aside == ()
    (t,) = [t for t in read.transactions if t.amount_sign_normalised]
    assert (t.amount, t.direction, t.amount_sign_normalised) == (Decimal("12.50"), "debit", True)
    assert t.to_dict()["amount"] == "12.50" and t.to_dict()["amount_sign_normalised"] is True
    assert sum(t.amount_sign_normalised for t in read.transactions) == 1


def test_a_negative_credit_is_set_aside(api, reader):
    _, middle, _ = _three_operations(api)
    middle["transaction_amount"]["amount"] = "-12.50"
    middle["credit_debit_indicator"] = "CRDT"
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert len(read.transactions) == 2
    assert read.set_aside == (ShapeProblem("transaction_amount.amount", "contradictory_sign"),)


def test_a_credit_of_negative_zero_is_kept_as_zero(api, reader):
    _, middle, _ = _three_operations(api)
    middle["transaction_amount"]["amount"] = "-0.00"
    middle["credit_debit_indicator"] = "CRDT"
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert (len(read.transactions), read.set_aside) == (3, ())
    (t,) = [t for t in read.transactions if t.direction == "credit" and t.amount == 0]
    assert (t.to_dict()["amount"], t.amount_sign_normalised) == ("0.00", False)
    assert "amount_sign_normalised" not in t.to_dict()


def test_a_long_negative_debit_is_made_positive_exactly(api, reader):
    digits = "12345678901234567890123456789.01"  # 31 significant digits, beyond the decimal context
    _, middle, _ = _three_operations(api)
    middle["transaction_amount"]["amount"] = "-" + digits
    middle["credit_debit_indicator"] = "DBIT"
    read = reader.transactions(ACCOUNT_A, D1, D30)
    (t,) = [t for t in read.transactions if t.amount_sign_normalised]
    assert t.amount == Decimal(digits) and t.to_dict()["amount"] == digits


def test_a_positive_amount_is_not_flagged(reader):
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert not any(t.amount_sign_normalised for t in read.transactions)


def test_a_page_of_unreadable_operations_gives_no_transaction_and_their_count(api, reader):
    for operation in _three_operations(api):
        operation["status"] = None
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert (len(read.transactions), len(read.set_aside)) == (0, 3)
    assert read.set_aside == (ShapeProblem("status", "missing"),) * 3


def test_operations_set_aside_on_several_pages_are_all_counted(api, reader):
    api.transactions[ACCOUNT_A][0]["status"] = None
    api.transactions[ACCOUNT_A][15]["booking_date"] = MARKER
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert len(read.transactions) == 22 and read.complete is True
    assert read.set_aside == (ShapeProblem("status", "missing"), ShapeProblem("booking_date", "bad_format"))


def test_each_operation_set_aside_writes_one_log_line(api, reader, caplog):
    caplog.set_level(logging.DEBUG)
    first, middle, _ = _three_operations(api)
    first["status"] = None
    middle["transaction_amount"]["amount"] = MARKER
    reader.transactions(ACCOUNT_A, D1, D30)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("set aside: ")]
    assert lines == ["set aside: status missing", "set aside: transaction_amount.amount bad_format"]


def test_every_shape_uses_the_fixed_vocabulary():
    assert PROBLEMS == ("missing", "wrong_type", "bad_format", "unknown_value", "contradictory_sign")
    for _, field, problem in DAMAGES + MORE_DAMAGES:
        assert problem in PROBLEMS and field in FIELDS


# Unreadable responses above the operation: the whole call fails, with its shape


@pytest.mark.parametrize(
    "body, field, problem",
    [
        ({"continuation_key": None}, "transactions", "missing"),
        ({"transactions": "none", "continuation_key": None}, "transactions", "wrong_type"),
        ({"transactions": [], "continuation_key": 7}, "continuation_key", "wrong_type"),
    ],
)
def test_malformed_transactions_page_gives_aggregator_error(api, reader, body, field, problem):
    api.fail_with = (200, body)
    error = _aggregator_error(lambda: reader.transactions(ACCOUNT_A, D1, D30))
    assert error.message == _UNREADABLE_SENTENCE.format(field, problem)


def test_a_list_that_is_not_a_list_fails_the_whole_call(api, reader):
    api.fail_with = (200, {"transactions": {"items": [MARKER]}, "continuation_key": None})
    with pytest.raises(BankError) as raised:
        reader.transactions(ACCOUNT_A, D1, D30)
    error = raised.value
    assert (error.code, "(transactions: wrong_type)" in error.message) == ("aggregator_error", True)


@pytest.mark.parametrize(
    "call, field",
    [
        (lambda r: r.application(), "environment"),
        (lambda r: r.session(), "status"),
        (lambda r: r.account(ACCOUNT_A), "currency"),
        (lambda r: r.balances(ACCOUNT_A), "balances"),
    ],
    ids=["application", "session", "account", "balances"],
)
def test_malformed_shape_gives_aggregator_error(api, reader, call, field):
    api.fail_with = (200, {"unexpected": True})
    error = _aggregator_error(lambda: call(reader))
    assert error.message == _UNREADABLE_SENTENCE.format(field, "missing")


def test_a_whole_call_that_fails_writes_its_shape_to_the_log(api, reader, caplog):
    caplog.set_level(logging.DEBUG)
    api.fail_with = (200, {"transactions": MARKER, "continuation_key": None})
    _aggregator_error(lambda: reader.transactions(ACCOUNT_A, D1, D30))
    assert "unreadable response: transactions wrong_type" in caplog.text


ABOVE_THE_OPERATION = [
    ("application", {"environment": 7}, "environment", "wrong_type"),
    ("application", {"active": None}, "active", "missing"),
    ("application", {"active": "true"}, "active", "wrong_type"),
    ("session", {"status": None}, "status", "missing"),
    ("session", {"access": MARKER}, "access", "wrong_type"),
    ("session", {"access": [MARKER]}, "access", "wrong_type"),
    ("session", {"access": {"valid_until": 7}}, "access.valid_until", "wrong_type"),
    ("session", {"accounts": MARKER}, "accounts", "wrong_type"),
    ("session", {"accounts": [7]}, "accounts", "wrong_type"),
    ("account", {"currency": None}, "currency", "missing"),
    ("account", {"currency": 978}, "currency", "wrong_type"),
    ("account", {"name": [MARKER]}, "name", "wrong_type"),
    ("account", {"cash_account_type": {"code": MARKER}}, "cash_account_type", "wrong_type"),
    ("account", {"account_id": MARKER}, "account_id", "wrong_type"),
    ("account", {"account_id": {"iban": [MARKER]}}, "account_id", "wrong_type"),
    ("balances", {"balances": MARKER}, "balances", "wrong_type"),
    ("balances", {"balances": [MARKER]}, "balances", "wrong_type"),
    ("balance", {"balance_type": None}, "balance_type", "missing"),
    ("balance", {"balance_amount": None}, "balance_amount", "missing"),
    ("balance", {"balance_amount": MARKER}, "balance_amount", "wrong_type"),
    ("balance", {"balance_amount": _money(MARKER)}, "balance_amount.amount", "bad_format"),
    ("balance", {"balance_amount": _money(1)}, "balance_amount.amount", "wrong_type"),
    ("balance", {"balance_amount": {"amount": "1.00"}}, "balance_amount.currency", "missing"),
    ("balance", {"reference_date": MARKER}, "reference_date", "bad_format"),
]


def _damage_above(api: FakeApi, where: str, damage: dict):
    """Damage the response named by `where`; return the call that reads it."""
    if where == "application":
        api.fail_with = (200, {**api._application(), **damage})
        return lambda r: r.application()
    if where == "session":
        api.fail_with = (200, {**api._session(), **damage})
        return lambda r: r.session()
    if where == "account":
        api.accounts[ACCOUNT_A].update(damage)
        return lambda r: r.account(ACCOUNT_A)
    if where == "balances":
        api.fail_with = (200, damage)
        return lambda r: r.balances(ACCOUNT_A)
    api.balances[ACCOUNT_A][0].update(damage)
    return lambda r: r.balances(ACCOUNT_A)


@pytest.mark.parametrize("where, damage, field, problem", ABOVE_THE_OPERATION)
def test_an_unreadable_response_above_the_operation_fails_with_its_shape(
    api, reader, where, damage, field, problem
):
    call = _damage_above(api, where, damage)
    error = _aggregator_error(lambda: call(reader))
    assert error.message == _UNREADABLE_SENTENCE.format(field, problem)
    assert field in FIELDS and problem in PROBLEMS


def test_negative_balance_keeps_its_sign(api, reader):
    api.balances[ACCOUNT_A][0]["balance_amount"]["amount"] = "-12.34"
    assert reader.balances(ACCOUNT_A)[0].amount == Decimal("-12.34")


def test_unknown_status_word_is_refused_before_any_request(api, reader):
    with pytest.raises(BankError) as error:
        reader.transactions(ACCOUNT_A, D1, D30, status="other")
    assert error.value.code == "invalid_request"
    assert api.requests == []


def test_malformed_balance_gives_aggregator_error(api, reader):
    del api.balances[ACCOUNT_A][0]["balance_type"]
    error = _aggregator_error(lambda: reader.balances(ACCOUNT_A))
    assert error.message == _UNREADABLE_SENTENCE.format("balance_type", "missing")


# No value read in a response reaches an output, an error or a log line


def _everything_read(reader: EnableBankingReader, call) -> str:
    try:
        return repr(call(reader))
    except BankError as error:
        return f"{error.code}: {error.message} {error!r}"


@pytest.mark.parametrize("damage", [damage for damage, _, _ in DAMAGES + MORE_DAMAGES])
def test_no_marker_reaches_an_output_an_error_or_a_log(api, reader, caplog, damage):
    caplog.set_level(logging.DEBUG)
    _, middle, _ = _three_operations(api)
    middle.update(damage)
    # A damaged balance and a damaged account, each carrying the marker, on account B.
    api.balances[ACCOUNT_B][0]["balance_amount"]["amount"] = MARKER
    api.accounts[ACCOUNT_B]["name"] = {"text": MARKER}
    texts = [
        _everything_read(reader, lambda r: r.transactions(ACCOUNT_A, D1, D30)),
        _everything_read(reader, lambda r: r.balances(ACCOUNT_B)),
        _everything_read(reader, lambda r: r.account(ACCOUNT_B)),
    ]
    assert "set aside: " in caplog.text  # the log was captured
    assert texts[1].startswith("aggregator_error: ") and texts[2].startswith("aggregator_error: ")
    for text in [*texts, caplog.text]:
        assert MARKER not in text


@pytest.mark.parametrize("where, damage, field, problem", ABOVE_THE_OPERATION)
def test_no_marker_from_a_response_above_the_operation(api, reader, caplog, where, damage, field, problem):
    caplog.set_level(logging.DEBUG)
    call = _damage_above(api, where, damage)
    text = _everything_read(reader, call)
    assert text.startswith("aggregator_error: ")
    assert f"unreadable response: {field} {problem}" in caplog.text
    assert MARKER not in text and MARKER not in caplog.text


def test_api_error_passes_through(api, reader):
    api.fail_with = (401, {"error": "EXPIRED_SESSION", "code": 401, "message": "x", "detail": None})
    with pytest.raises(BankError) as error:
        reader.transactions(ACCOUNT_A, D1, D30)
    assert error.value.code == "session_expired"


def test_both_references_are_kept(api, reader):
    api.transactions[ACCOUNT_A][0]["entry_reference"] = "E1"
    api.transactions[ACCOUNT_A][0]["reference_number"] = "RF-FICTIF-01"
    t = reader.transactions(ACCOUNT_A, D1, D30).transactions[0]
    assert (t.reference, t.reference_number) == ("E1", "RF-FICTIF-01")
    assert t.to_dict()["reference_number"] == "RF-FICTIF-01"


def test_a_second_reference_served_as_a_number_is_read_as_text(api, reader):
    api.transactions[ACCOUNT_A][0].update(entry_reference="E1", reference_number=12345)
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert read.set_aside == () and read.transactions[0].reference == "E1"
    assert read.transactions[0].reference_number == "12345"


def test_a_second_reference_that_cannot_be_read_makes_the_read_incomplete(api, reader):
    """It is a searched field: dropped without a word, it would allow a wrong "not found"."""
    api.transactions[ACCOUNT_A][0].update(entry_reference="E1", reference_number=["RF18"])
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert [shape.field for shape in read.set_aside] == ["reference_number"]


def test_a_cycle_of_pages_stops_at_the_first_repeat(api, reader, monkeypatch):
    calls = []

    def page(uid, params):
        calls.append(1)
        n = len(calls) % 2
        return {"transactions": [api.transactions[ACCOUNT_A][n]], "continuation_key": "AB"[n]}

    monkeypatch.setattr(api, "_page", page)
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert read.complete is False and len(calls) == 3 and len(read.transactions) == 2


def test_a_constant_key_with_new_pages_is_followed_to_the_end(api, reader, monkeypatch):
    pages = [[op] for op in api.transactions[ACCOUNT_A][:3]]

    def page(uid, params):
        items = pages.pop(0)
        return {"transactions": items, "continuation_key": "same" if pages else None}

    monkeypatch.setattr(api, "_page", page)
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert read.complete is True and len(read.transactions) == 3


def test_a_repeated_continuation_key_stops_the_read(api, reader, monkeypatch):
    """The same key again would read the same page until the cap, on the bank's daily quota."""
    monkeypatch.setattr(api, "_page", lambda uid, params: {"transactions": [], "continuation_key": "same"})
    read = reader.transactions(ACCOUNT_A, D1, D30)
    assert read.complete is False
    assert len([r for r in api.requests if r.url.path.endswith("/transactions")]) == 2
