"""The service: argument checks, sandbox guard, coverage and the tools' output shapes."""

import copy
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from support.fake_api import ACCOUNT_A, ACCOUNT_B, OLD_PURCHASE, SESSION_ID, FakeApi

from mcp_banque import service as service_module
from mcp_banque.config import REOPEN_SESSION, StoredSession
from mcp_banque.domain import Account, Application, Balance, SessionState
from mcp_banque.enablebanking.adapter import EnableBankingReader
from mcp_banque.enablebanking.client import ReadOnlyClient
from mcp_banque.errors import BankError
from mcp_banque.service import BankService

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
ASSURED_FROM = "2026-09-03"  # NOW minus 90 days
NONE_SET_ASIDE = {"count": 0, "shapes": []}
ASSURED_NOVEMBER = {
    "complete": True,
    "assured": True,
    "date_from": "2026-11-01",
    "date_to": "2026-11-30",
    "earliest_seen": "2026-11-01",
    "latest_seen": "2026-11-28",
    "assured_from": ASSURED_FROM,
    "set_aside": NONE_SET_ASIDE,
}
TOKEN = "TOKEN-MARKER"
UNKNOWN_ACCOUNT = "44444444-4444-4444-8444-444444444444"
NOT_SANDBOX = (
    "The aggregator application is not a sandbox application; "
    "without a profile this program works on the sandbox only."
)

API_CALLS: list[Callable[[BankService], Any]] = [
    lambda s: s.list_accounts(),
    lambda s: s.get_balances(ACCOUNT_A),
    lambda s: s.list_transactions(ACCOUNT_A, "2026-11-01", "2026-11-30"),
    lambda s: s.find_expected_transfer("2026-11-01", "2026-11-30", amount="850.00"),
]


def _stored(valid_until: datetime) -> StoredSession:
    return StoredSession(
        session_id=SESSION_ID,
        valid_until=valid_until,
        aspsp_name="Banque Exemple",
        aspsp_country="XX",
        created=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
    )


def _service(
    api: FakeApi,
    max_pages: int = 50,
    valid_until: datetime = datetime(2027, 1, 1, tzinfo=UTC),
    **profile: Any,
) -> BankService:
    def factory() -> tuple[EnableBankingReader, StoredSession]:
        client = ReadOnlyClient(lambda: TOKEN, transport=api.transport())
        return EnableBankingReader(client, SESSION_ID), _stored(valid_until)

    return BankService(factory, clock=lambda: NOW, max_pages=max_pages, **profile)


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def service(api: FakeApi) -> BankService:
    return _service(api)


def _paths(api: FakeApi) -> list[str]:
    return [r.url.path for r in api.requests]


def _assert_no_secret(error: BankError) -> None:
    for secret in (SESSION_ID, TOKEN):
        assert secret not in str(error)


# --- list_accounts, get_balances -------------------------------------------------------


def test_list_accounts(service: BankService, api: FakeApi) -> None:
    out = service.list_accounts()
    assert out["session"] == {
        "status": "AUTHORIZED",
        "valid_until": "2027-01-01T00:00:00+00:00",
        "days_left": 29,
    }
    assert out["accounts"][0] == {
        "account": ACCOUNT_A,
        "name": "Titulaire Fictif",
        "currency": "EUR",
        "type": "CACC",
        "identification": "****7890",
    }
    assert [a["account"] for a in out["accounts"]] == [ACCOUNT_A, ACCOUNT_B]
    assert _paths(api) == [
        "/application",
        f"/sessions/{SESSION_ID}",
        f"/accounts/{ACCOUNT_A}/details",
        f"/accounts/{ACCOUNT_B}/details",
    ]


def test_session_not_authorized_at_the_api_is_expired(service: BankService, api: FakeApi) -> None:
    api.session_status = "EXPIRED"
    with pytest.raises(BankError) as error:
        service.list_accounts()
    assert error.value.code == "session_expired"
    assert error.value.message == (
        f"The bank session has expired or is no longer authorized; {REOPEN_SESSION}. "
        "The server never opens a session itself."
    )
    _assert_no_secret(error.value)


def test_get_balances(service: BankService) -> None:
    out = service.get_balances(ACCOUNT_A)
    assert out == {
        "account": ACCOUNT_A,
        "balances": [
            {
                "type": "CLBD",
                "label": "closing booked",
                "amount": "1234.56",
                "currency": "EUR",
                "reference_date": "2026-11-30",
            },
            {
                "type": "ITAV",
                "label": "interim available",
                "amount": "1200.00",
                "currency": "EUR",
                "reference_date": None,
            },
        ],
    }


# --- order of checks, sandbox guard ----------------------------------------------------


def test_production_application_is_refused(service: BankService, api: FakeApi) -> None:
    api.environment = "PRODUCTION"
    for call in API_CALLS:
        with pytest.raises(BankError) as error:
            call(service)
        assert error.value.code == "not_sandbox"
        assert error.value.message == NOT_SANDBOX
        assert "PRODUCTION" not in error.value.message  # no text copied from the API
        _assert_no_secret(error.value)
    assert {r.url.path for r in api.requests} == {"/application"}


def test_a_production_profile_serves_a_production_application(api: FakeApi) -> None:
    api.environment = "PRODUCTION"
    service = _service(api, environment="production", from_profile=True)
    assert [a["account"] for a in service.list_accounts()["accounts"]] == [ACCOUNT_A, ACCOUNT_B]
    assert _paths(api)[0] == "/application"


def test_a_production_profile_refuses_a_sandbox_application(api: FakeApi) -> None:
    service = _service(api, environment="production", from_profile=True)
    for call in API_CALLS:
        with pytest.raises(BankError) as error:
            call(service)
        assert error.value.code == "environment_mismatch"
        assert error.value.message == (
            "The profile declares production, but the aggregator application is not a production application."
        )
        _assert_no_secret(error.value)
    assert {r.url.path for r in api.requests} == {"/application"}


def test_a_sandbox_profile_refuses_a_production_application(api: FakeApi) -> None:
    api.environment = "PRODUCTION"
    service = _service(api, environment="sandbox", from_profile=True)
    with pytest.raises(BankError) as error:
        service.list_accounts()
    assert error.value.code == "environment_mismatch"
    assert _paths(api) == ["/application"]


def test_without_a_profile_the_expected_environment_opens_nothing(api: FakeApi) -> None:
    api.environment = "PRODUCTION"
    service = _service(api, environment="production", from_profile=False)
    with pytest.raises(BankError) as error:
        service.list_accounts()
    assert (error.value.code, error.value.message) == ("not_sandbox", NOT_SANDBOX)


def test_the_environment_guard_runs_once_per_reader_under_a_profile(api: FakeApi) -> None:
    api.environment = "PRODUCTION"
    service = _service(api, environment="production", from_profile=True)
    service.list_accounts()
    service.get_balances(ACCOUNT_A)
    assert _paths(api).count("/application") == 1


def test_inactive_application_is_refused(service: BankService, api: FakeApi) -> None:
    api.active = False
    for call in API_CALLS:
        with pytest.raises(BankError) as error:
            call(service)
        assert error.value.code == "application_inactive"
    assert {r.url.path for r in api.requests} == {"/application"}


def test_sandbox_guard_runs_once_per_process(service: BankService, api: FakeApi) -> None:
    service.list_accounts()
    service.get_balances(ACCOUNT_A)
    assert _paths(api).count("/application") == 1


def test_failed_guard_is_checked_again(service: BankService, api: FakeApi) -> None:
    api.environment = "PRODUCTION"
    for _ in range(2):
        with pytest.raises(BankError):
            service.list_accounts()
    assert _paths(api).count("/application") == 2
    api.environment = "SANDBOX"
    service.list_accounts()
    service.list_accounts()
    assert _paths(api).count("/application") == 3


def _midnight_clock() -> Callable[[], datetime]:
    """A clock whose first reading is a second before midnight; every later one, the next day."""
    readings = [datetime(2026, 12, 2, 23, 59, 59, tzinfo=UTC)]

    def clock() -> datetime:
        reading = readings[-1]
        readings.append(datetime(2026, 12, 3, 0, 0, 1, tzinfo=UTC))
        return reading

    return clock


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.list_transactions(ACCOUNT_A, "2026-11-01", "2026-11-30"),
        lambda s: s.find_expected_transfer("2026-11-01", "2026-11-30", amount="850.00"),
    ],
    ids=["list_transactions", "find_expected_transfer"],
)
def test_today_is_read_once_per_call(api: FakeApi, call) -> None:
    def factory() -> tuple[EnableBankingReader, StoredSession]:
        client = ReadOnlyClient(lambda: TOKEN, transport=api.transport())
        return EnableBankingReader(client, SESSION_ID), _stored(datetime(2027, 1, 1, tzinfo=UTC))

    service = BankService(factory, clock=_midnight_clock())
    # The day of the period's check is the day of the coverage: 2026-12-02 minus 90 days.
    assert call(service)["coverage"]["assured_from"] == ASSURED_FROM


def test_stored_session_past_its_end_makes_no_request(api: FakeApi) -> None:
    service = _service(api, valid_until=datetime(2026, 12, 1, tzinfo=UTC))
    for call in API_CALLS:
        with pytest.raises(BankError) as error:
            call(service)
        assert error.value.code == "session_expired"
        assert REOPEN_SESSION in error.value.message
        _assert_no_secret(error.value)
    assert api.requests == []


def test_reader_is_built_once_and_a_failed_factory_is_tried_again(api: FakeApi) -> None:
    built: list[EnableBankingReader] = []
    attempts = 0

    def factory() -> tuple[EnableBankingReader, StoredSession]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise BankError("session_missing", "No session file.")
        reader = EnableBankingReader(ReadOnlyClient(lambda: TOKEN, transport=api.transport()), SESSION_ID)
        built.append(reader)
        return reader, _stored(datetime(2027, 1, 1, tzinfo=UTC))

    service = BankService(factory, clock=lambda: NOW)
    with pytest.raises(BankError) as error:
        service.list_accounts()
    assert error.value.code == "session_missing"
    assert api.requests == []
    service.list_accounts()
    service.get_balances(ACCOUNT_A)
    assert attempts == 2 and len(built) == 1


def test_invalid_arguments_do_not_build_the_reader(api: FakeApi) -> None:
    def factory() -> tuple[EnableBankingReader, StoredSession]:
        raise AssertionError("the reader must not be built")

    service = BankService(factory, clock=lambda: NOW)
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-11-01", amount="-50")
    assert error.value.code == "invalid_request"


# --- accounts --------------------------------------------------------------------------


def test_account_outside_the_session(service: BankService, api: FakeApi) -> None:
    with pytest.raises(BankError) as error:
        service.get_balances(UNKNOWN_ACCOUNT)
    assert error.value.code == "unknown_account"
    assert f"/accounts/{UNKNOWN_ACCOUNT}/balances" not in _paths(api)

    api.requests.clear()
    for call in (
        lambda: service.get_balances("abc"),
        lambda: service.list_transactions("abc", "2026-11-01"),
        lambda: service.find_expected_transfer("2026-11-01", amount="1", account="abc"),
    ):
        with pytest.raises(BankError) as error:
            call()
        assert error.value.code == "invalid_request"
    assert api.requests == []


def test_search_on_an_account_outside_the_session(service: BankService) -> None:
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-11-01", amount="1", account=UNKNOWN_ACCOUNT)
    assert error.value.code == "unknown_account"


# --- list_transactions -----------------------------------------------------------------


def test_list_transactions_complete_coverage(service: BankService) -> None:
    out = service.list_transactions(ACCOUNT_A, "2026-11-01", "2026-11-30")
    assert out["account"] == ACCOUNT_A
    assert out["coverage"] == {
        "complete": True,
        "assured": True,
        "date_from": "2026-11-01",
        "date_to": "2026-11-30",
        "earliest_seen": "2026-11-01",
        "latest_seen": "2026-11-28",
        "assured_from": ASSURED_FROM,
        "set_aside": NONE_SET_ASIDE,
    }
    assert len(out["transactions"]) == 24 and out["transactions"][-1]["date"] is None
    dates = [t["date"] for t in out["transactions"][:-1]]
    assert dates == sorted(dates, reverse=True)
    assert dates[0] == "2026-11-28"


def test_list_transactions_incomplete_coverage(api: FakeApi) -> None:
    out = _service(api, max_pages=1).list_transactions(ACCOUNT_A, "2026-11-01", "2026-11-30")
    assert out["coverage"]["complete"] is False and "date_from" not in out["coverage"]
    assert out["coverage"] == {
        "complete": False,
        "assured": False,
        "earliest_seen": "2026-11-01",
        "latest_seen": "2026-11-09",
        "assured_from": ASSURED_FROM,
        "set_aside": NONE_SET_ASIDE,
    }
    assert len(out["transactions"]) == 10


def test_incomplete_coverage_without_any_date(api: FakeApi) -> None:
    api.transactions[ACCOUNT_A] = [api.transactions[ACCOUNT_A][-1]] * 3  # undated operations
    api.page_size = 1
    out = _service(api, max_pages=1).list_transactions(ACCOUNT_A, "2026-11-01", "2026-11-30")
    assert out["coverage"] == {
        "complete": False,
        "assured": False,
        "earliest_seen": None,
        "latest_seen": None,
        "assured_from": ASSURED_FROM,
        "set_aside": NONE_SET_ASIDE,
    }


def test_date_to_defaults_to_today(service: BankService, api: FakeApi) -> None:
    out = service.list_transactions(ACCOUNT_A, "2026-11-01")
    assert out["coverage"]["date_to"] == "2026-12-02"
    request = next(r for r in api.requests if r.url.path.endswith("/transactions"))
    assert request.url.params["date_to"] == "2026-12-02"
    assert request.url.params["date_from"] == "2026-11-01"


def test_status_filter_is_passed(service: BankService) -> None:
    out = service.list_transactions(ACCOUNT_A, "2026-11-01", "2026-11-30", status="pending")
    assert [t["status"] for t in out["transactions"]] == ["pending"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"date_from": "2026-11-30", "date_to": "2026-11-01"},
        {"date_from": "30/11/2026"},
        {"date_from": "2027-01-01"},
        {"date_from": "2026-11-01", "status": "weird"},
        {"date_from": "20261101"},
        {"date_from": "2026-02-30"},
        {"date_from": "2026-11-01", "date_to": "2026-11-31"},
    ],
)
def test_invalid_dates_and_status_make_no_request(service: BankService, api: FakeApi, kwargs: dict) -> None:
    with pytest.raises(BankError) as error:
        service.list_transactions(ACCOUNT_A, **kwargs)
    assert error.value.code == "invalid_request"
    assert api.requests == []


# --- find_expected_transfer ------------------------------------------------------------


def test_find_by_amount_and_counterparty(service: BankService) -> None:
    out = service.find_expected_transfer(
        "2026-11-01", "2026-11-30", amount="850.00", counterparty="societe exemple"
    )
    assert set(out) == {
        "verdict", "matches", "candidates", "candidates_truncated", "accounts_searched", "coverage",
    }  # fmt: skip
    assert out["verdict"] == "found" and out["matches"][0]["transaction"]["reference"] == "REF-0001"
    assert out["accounts_searched"] == [ACCOUNT_A, ACCOUNT_B] and len(out["candidates"]) == 2
    match = out["matches"][0]
    assert match["account"] == ACCOUNT_A
    assert match["criteria"] == {"amount": True, "counterparty": True, "remittance": None}
    assert match["counterparty_found_in"] == "name"
    assert match["amount_difference"] == "0.00"
    assert set(match) == {"account", "transaction", "criteria", "counterparty_found_in", "amount_difference"}
    by_account = {c["account"]: c for c in out["candidates"]}
    assert by_account[ACCOUNT_B]["criteria"] == {"amount": False, "counterparty": True, "remittance": None}
    assert by_account[ACCOUNT_B]["amount_difference"] == "-750.00"
    assert by_account[ACCOUNT_A]["transaction"]["status"] == "pending"
    assert out["coverage"] == ASSURED_NOVEMBER


def test_find_by_amount_only_gives_two_candidates(service: BankService) -> None:
    out = service.find_expected_transfer("2026-11-01", "2026-11-30", amount="850.00")
    assert out["verdict"] == "candidates"
    assert [m["transaction"]["remittance"] for m in out["matches"]] == [["ACOMPTE"], ["LOYER NOVEMBRE"]]
    assert [m["transaction"]["status"] for m in out["matches"]] == ["pending", "booked"]
    assert out["candidates"] == []


def test_find_in_remittance(service: BankService) -> None:
    out = service.find_expected_transfer("2026-11-01", "2026-11-30", counterparty="dupont")
    assert out["verdict"] == "found"
    match = out["matches"][0]
    assert match["counterparty_found_in"] == "remittance"
    assert match["transaction"]["remittance"] == ["REMBOURSEMENT DUPONT ET FILS"]
    assert match["amount_difference"] is None
    assert match["criteria"] == {"amount": None, "counterparty": True, "remittance": None}


def test_find_nothing(service: BankService) -> None:
    out = service.find_expected_transfer("2026-11-01", "2026-11-30", amount="999999.99")
    assert out["verdict"] == "not_found"
    assert out["matches"] == [] and out["candidates"] == []
    assert out["coverage"] == ASSURED_NOVEMBER


def test_find_nothing_when_incomplete(api: FakeApi) -> None:
    with pytest.raises(BankError) as error:
        _service(api, max_pages=1).find_expected_transfer("2026-11-01", "2026-11-30", amount="999999.99")
    assert error.value.code == "incomplete_search"


def test_found_on_an_incomplete_read_carries_the_incomplete_coverage(api: FakeApi) -> None:
    out = _service(api, max_pages=1).find_expected_transfer("2026-11-01", "2026-11-30", remittance="loyer")
    assert out["verdict"] == "found"
    assert out["coverage"] == {
        "complete": False,
        "assured": False,
        "earliest_seen": "2026-11-01",
        "latest_seen": "2026-11-10",
        "assured_from": ASSURED_FROM,
        "set_aside": NONE_SET_ASIDE,
    }


def test_amount_with_a_comma_is_accepted(service: BankService) -> None:
    with_comma = service.find_expected_transfer(
        "2026-11-01", "2026-11-30", amount="850,00", counterparty="societe"
    )
    with_dot = service.find_expected_transfer(
        "2026-11-01", "2026-11-30", amount="850.00", counterparty="societe"
    )
    assert with_comma["verdict"] == "found" and with_comma == with_dot


def test_tolerance_is_applied(service: BankService) -> None:
    out = service.find_expected_transfer("2026-11-01", "2026-11-30", amount="42", amount_tolerance="0,50")
    assert out["verdict"] == "found"
    assert out["matches"][0]["amount_difference"] == "0.50"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"amount": "-50"},
        {"amount": "abc"},
        {"amount": "10", "amount_tolerance": "-1"},
        {"direction": "sideways"},
        {},
        {"amount": "NaN"},
        {"amount": "Infinity"},
        {"amount": "1,000.00"},
        {"amount": "1 000"},
        {"amount": "1e3"},
        {"amount": ""},
        {"amount": "10", "amount_tolerance": "abc"},
        {"counterparty": "   "},
        {"amount": "10", "date_to": "2026-10-01"},
    ],
)
def test_invalid_search_arguments(service: BankService, api: FakeApi, kwargs: dict) -> None:
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-11-01", **kwargs)
    assert error.value.code == "invalid_request"
    assert api.requests == []


def test_single_account_search(service: BankService, api: FakeApi) -> None:
    out = service.find_expected_transfer(
        "2026-11-01", "2026-11-30", counterparty="societe exemple", account=ACCOUNT_B
    )
    assert out["accounts_searched"] == [ACCOUNT_B]
    assert out["verdict"] == "found" and out["matches"][0]["account"] == ACCOUNT_B
    assert f"/accounts/{ACCOUNT_A}/transactions" not in _paths(api)


def test_sent_direction(service: BankService) -> None:
    out = service.find_expected_transfer("2026-11-01", "2026-11-30", remittance="carte 07", direction="sent")
    assert out["verdict"] == "found"
    assert out["matches"][0]["transaction"]["direction"] == "debit"


# --- coverage: assured period, operations set aside -------------------------------------

NOT_ASSURED = (
    "Nothing matched from {d} on. Before that date the bank may not have served its "
    "history, so 'not found' cannot be asserted for the whole period. Search again with "
    "date_from={d} for a firm answer."
)
NEVER_ASSURED = (
    "The requested period lies entirely before {d}, the earliest date the bank is known "
    "to serve: no firm answer is possible for it."
)
INCOMPLETE = (
    "Nothing matched, but the period was not fully read (page cap reached, or operations set aside): "
    "'not found' cannot be asserted."
)


def _unreadable(field: str, value: Any) -> dict[str, Any]:
    """A fictitious operation whose `field` the adapter cannot read."""
    operation = copy.deepcopy(OLD_PURCHASE)
    operation[field] = value
    return operation


def test_a_period_starting_ninety_days_ago_is_assured(service: BankService) -> None:
    assert service_module.ASSURED_DAYS == 90
    out = service.find_expected_transfer("2026-09-03", amount="999999.99")
    assert (out["verdict"], out["coverage"]["assured"], out["coverage"]["assured_from"]) == (
        "not_found",
        True,
        "2026-09-03",
    )
    assert (out["coverage"]["date_from"], out["coverage"]["date_to"]) == ("2026-09-03", "2026-12-02")


def test_one_day_earlier_nothing_found_is_an_error_that_names_the_date(service: BankService) -> None:
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-09-02", amount="999999.99")
    assert error.value.code == "period_not_assured" and "date_from=2026-09-03" in error.value.message
    assert error.value.message == NOT_ASSURED.format(d="2026-09-03")


def test_an_older_operation_read_extends_the_assured_period(api: FakeApi) -> None:
    api.transactions[ACCOUNT_A].insert(0, copy.deepcopy(OLD_PURCHASE))
    service = _service(api)
    out = service.find_expected_transfer("2026-06-01", amount="999999.99", account=ACCOUNT_A)
    assert out["verdict"] == "not_found"
    coverage = out["coverage"]
    assert coverage["assured"] is True
    assert (coverage["assured_from"], coverage["date_from"]) == ("2026-06-01", "2026-06-01")
    assert coverage["earliest_seen"] == "2026-06-01"
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-05-31", amount="999999.99", account=ACCOUNT_A)
    assert error.value.message == NOT_ASSURED.format(d="2026-06-01")


def test_a_period_entirely_before_the_assured_date(service: BankService) -> None:
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-07-01", "2026-08-01", amount="999999.99")
    assert error.value.code == "period_not_assured"
    assert error.value.message == NEVER_ASSURED.format(d="2026-09-03")


def test_the_last_day_before_the_assured_date_is_never_assured(service: BankService) -> None:
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-07-01", "2026-09-02", amount="999999.99")
    assert error.value.message == NEVER_ASSURED.format(d="2026-09-03")
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-07-01", "2026-09-03", amount="999999.99")
    assert error.value.message == NOT_ASSURED.format(d="2026-09-03")


def test_the_weakest_account_decides_for_a_search_over_several(api: FakeApi) -> None:
    api.transactions[ACCOUNT_A].insert(0, copy.deepcopy(OLD_PURCHASE))  # account B serves November only
    service = _service(api)
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-06-01", amount="999999.99")
    assert error.value.code == "period_not_assured"
    assert error.value.message == NOT_ASSURED.format(d="2026-09-03")
    out = service.find_expected_transfer("2026-09-03", amount="999999.99")
    assert (out["verdict"], out["coverage"]["assured_from"]) == ("not_found", "2026-09-03")
    assert out["coverage"]["earliest_seen"] == "2026-06-01"


def test_a_match_is_returned_even_when_the_period_is_not_assured(service: BankService) -> None:
    out = service.find_expected_transfer(
        "2026-06-01", "2026-11-30", amount="850.00", counterparty="societe exemple"
    )
    assert out["verdict"] == "found"
    assert out["coverage"]["complete"] is True and out["coverage"]["assured"] is False
    assert "date_from" not in out["coverage"] and "date_to" not in out["coverage"]
    assert out["coverage"]["assured_from"] == ASSURED_FROM


def test_candidates_are_returned_even_when_the_period_is_not_assured(service: BankService) -> None:
    out = service.find_expected_transfer("2026-06-01", "2026-11-30", amount="850.00")
    assert out["verdict"] == "candidates" and out["coverage"]["assured"] is False


def test_a_set_aside_operation_makes_the_coverage_incomplete(api: FakeApi) -> None:
    api.transactions[ACCOUNT_A].append(_unreadable("booking_date", "2026/11/03"))
    out = _service(api).list_transactions(ACCOUNT_A, "2026-11-01", "2026-11-30")
    assert out["coverage"]["complete"] is False
    assert out["coverage"]["assured"] is False and "date_from" not in out["coverage"]
    assert out["coverage"]["set_aside"] == {
        "count": 1,
        "shapes": [{"field": "booking_date", "problem": "bad_format", "count": 1}],
    }
    assert len(out["transactions"]) == 24


def test_set_aside_shapes_are_counted_over_the_accounts_most_frequent_first(api: FakeApi) -> None:
    api.transactions[ACCOUNT_A] += [
        _unreadable("remittance_information", "NOT A LIST"),
        _unreadable("value_date", "2026-13-01"),
        _unreadable("remittance_information", "NOT A LIST"),
    ]
    api.transactions[ACCOUNT_B].append(_unreadable("booking_date", "01/11/2026"))
    out = _service(api).find_expected_transfer("2026-11-01", "2026-11-30", remittance="loyer")
    assert out["verdict"] == "found"
    assert out["coverage"]["set_aside"] == {
        "count": 4,
        "shapes": [
            {"field": "remittance_information", "problem": "wrong_type", "count": 2},
            {"field": "booking_date", "problem": "bad_format", "count": 1},
            {"field": "value_date", "problem": "bad_format", "count": 1},
        ],
    }
    assert "NOT A LIST" not in str(out["coverage"])


def test_nothing_found_with_a_set_aside_operation_is_incomplete_search(api: FakeApi) -> None:
    api.transactions[ACCOUNT_B].append(_unreadable("booking_date", "2026/11/03"))
    with pytest.raises(BankError) as error:
        _service(api).find_expected_transfer("2026-11-01", "2026-11-30", amount="999999.99")
    assert (error.value.code, error.value.message) == ("incomplete_search", INCOMPLETE)


def test_every_operation_set_aside_is_never_not_found(api: FakeApi) -> None:
    api.transactions[ACCOUNT_A] = [_unreadable("booking_date", "2026/11/03")] * 3
    service = _service(api)
    listing = service.list_transactions(ACCOUNT_A, "2026-11-01", "2026-11-30")
    assert listing["transactions"] == []
    assert listing["coverage"]["set_aside"]["count"] == 3
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-11-01", "2026-11-30", amount="999999.99", account=ACCOUNT_A)
    assert error.value.code == "incomplete_search"


def test_list_transactions_reports_the_assured_period_and_refuses_nothing(service: BankService) -> None:
    out = service.list_transactions(ACCOUNT_A, "2026-06-01")
    assert len(out["transactions"]) == 24
    assert out["coverage"] == {
        "complete": True,
        "assured": False,
        "earliest_seen": "2026-11-01",
        "latest_seen": "2026-11-28",
        "assured_from": ASSURED_FROM,
        "set_aside": NONE_SET_ASIDE,
    }


# --- a session reopened by the owner is picked up --------------------------------------


class _CountingFactory:
    """Builds a reader on the fake API; the stored session's end date can be changed."""

    def __init__(self, api: FakeApi, valid_until: datetime) -> None:
        self.api = api
        self.valid_until = valid_until
        self.calls = 0

    def __call__(self) -> tuple[EnableBankingReader, StoredSession]:
        self.calls += 1
        client = ReadOnlyClient(lambda: TOKEN, transport=self.api.transport())
        return EnableBankingReader(client, SESSION_ID), _stored(self.valid_until)


def test_stored_session_reopened_by_the_owner_is_picked_up(api: FakeApi) -> None:
    factory = _CountingFactory(api, datetime(2026, 12, 1, tzinfo=UTC))
    service = BankService(factory, clock=lambda: NOW)
    with pytest.raises(BankError) as error:
        service.list_accounts()
    assert error.value.code == "session_expired"
    assert api.requests == []
    factory.valid_until = datetime(2027, 1, 1, tzinfo=UTC)  # the owner opened a new session
    assert service.list_accounts()["session"]["status"] == "AUTHORIZED"
    assert factory.calls == 2


def test_session_expired_at_the_api_rebuilds_the_reader(api: FakeApi) -> None:
    factory = _CountingFactory(api, datetime(2027, 1, 1, tzinfo=UTC))
    service = BankService(factory, clock=lambda: NOW)
    service.list_accounts()
    api.fail_with = (401, {"message": "Fictitious error", "code": 401, "error": "EXPIRED_SESSION"})
    with pytest.raises(BankError) as error:
        service.get_balances(ACCOUNT_A)
    assert error.value.code == "session_expired"
    api.fail_with = None
    assert service.get_balances(ACCOUNT_A)["account"] == ACCOUNT_A
    assert factory.calls == 2


def test_session_not_authorized_at_the_api_rebuilds_the_reader(api: FakeApi) -> None:
    factory = _CountingFactory(api, datetime(2027, 1, 1, tzinfo=UTC))
    service = BankService(factory, clock=lambda: NOW)
    api.session_status = "REVOKED"
    with pytest.raises(BankError):
        service.list_accounts()
    api.session_status = "AUTHORIZED"
    service.list_accounts()
    assert factory.calls == 2


def test_reader_is_kept_in_the_good_case_and_after_other_errors(api: FakeApi) -> None:
    factory = _CountingFactory(api, datetime(2027, 1, 1, tzinfo=UTC))
    service = BankService(factory, clock=lambda: NOW)
    service.list_accounts()
    service.get_balances(ACCOUNT_A)
    assert factory.calls == 1
    with pytest.raises(BankError) as error:
        service.get_balances(UNKNOWN_ACCOUNT)
    assert error.value.code == "unknown_account"
    service.list_accounts()
    assert factory.calls == 1


# --- guard tied to the reader, session without account, future end date ---------------


def test_rebuilt_reader_is_checked_again_by_the_guard(api: FakeApi) -> None:
    factory = _CountingFactory(api, datetime(2027, 1, 1, tzinfo=UTC))
    service = BankService(factory, clock=lambda: NOW)
    service.list_accounts()
    service.list_accounts()
    assert _paths(api).count("/application") == 1
    api.session_status = "REVOKED"
    with pytest.raises(BankError):
        service.list_accounts()
    api.session_status = "AUTHORIZED"
    service.list_accounts()
    assert factory.calls == 2
    assert _paths(api).count("/application") == 2


def test_rebuilt_reader_on_a_production_application_is_refused(api: FakeApi) -> None:
    factory = _CountingFactory(api, datetime(2027, 1, 1, tzinfo=UTC))
    service = BankService(factory, clock=lambda: NOW)
    service.list_accounts()
    api.session_status = "REVOKED"
    with pytest.raises(BankError):
        service.list_accounts()
    api.session_status = "AUTHORIZED"
    api.environment = "PRODUCTION"
    with pytest.raises(BankError) as error:
        service.list_accounts()
    assert error.value.code == "not_sandbox"


def test_search_on_a_session_without_account(service: BankService, api: FakeApi) -> None:
    api.accounts = {}
    assert service.list_accounts()["accounts"] == []
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-11-01", "2026-11-30", amount="850.00")
    assert error.value.code == "unknown_account"
    assert "no account" in error.value.message


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.list_transactions(ACCOUNT_A, "2026-11-01", "2026-12-03"),
        lambda s: s.find_expected_transfer("2026-11-01", "2026-12-03", amount="850.00"),
    ],
)
def test_date_to_in_the_future_makes_no_request(service: BankService, api: FakeApi, call: Callable) -> None:
    with pytest.raises(BankError) as error:
        call(service)
    assert error.value.code == "invalid_request"
    assert api.requests == []


def test_date_to_today_is_accepted(service: BankService) -> None:
    out = service.list_transactions(ACCOUNT_A, "2026-11-01", "2026-12-02")
    assert out["coverage"]["date_to"] == "2026-12-02"
    assert (
        service.find_expected_transfer("2026-11-01", "2026-12-02", amount="850.00")["verdict"] == "candidates"
    )


# --- concurrent calls: the SDK runs each synchronous tool in its own worker thread ------

WAIT = 5.0  # seconds: an upper bound for events that must happen, never a race
GRACE = 0.5  # seconds left to the second call to run ahead, if nothing stops it


class _SlowGuardReader:
    """A reader whose first `GET /application` blocks until the test releases it."""

    def __init__(self, failing_session_thread: str | None = None) -> None:
        self.entered = threading.Event()  # the first guard is in progress
        self.release = threading.Event()  # the test lets it answer
        self.guard_passed = threading.Event()  # that first guard has answered SANDBOX
        self.balances_called = threading.Event()
        self.balances_after_guard: list[bool] = []
        self.guards = 0
        self._count_lock = threading.Lock()
        self._failing_session_thread = failing_session_thread

    def application(self) -> Application:
        with self._count_lock:
            self.guards += 1
            first = self.guards == 1
        if first:
            self.entered.set()
            assert self.release.wait(WAIT)
            self.guard_passed.set()
        return Application(environment="SANDBOX", active=True)

    def session(self) -> SessionState:
        if threading.current_thread().name == self._failing_session_thread:
            raise BankError("session_expired", "Fictitious end of session.")
        return SessionState(status="AUTHORIZED", valid_until=None, account_ids=(ACCOUNT_A,))

    def account(self, account_id: str) -> Account:
        return Account(
            id=account_id, name="Titulaire Fictif", currency="EUR", type="CACC", identification=None
        )

    def balances(self, account_id: str) -> list[Balance]:
        self.balances_after_guard.append(self.guard_passed.is_set())
        self.balances_called.set()
        return [Balance(type="CLBD", label=None, amount=Decimal("1.00"), currency="EUR", reference_date=None)]

    def transactions(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("not used here")


def _in_thread(name: str, call: Callable[[], Any], outcomes: dict[str, Any]) -> threading.Thread:
    def run() -> None:
        try:
            outcomes[name] = call()
        except Exception as error:  # recorded for the assertions, whatever it is
            outcomes[name] = error

    thread = threading.Thread(target=run, name=name, daemon=True)
    thread.start()
    return thread


def _service_on(reader: _SlowGuardReader) -> BankService:
    return BankService(lambda: (reader, _stored(datetime(2027, 1, 1, tzinfo=UTC))), clock=lambda: NOW)


def test_no_account_data_before_the_guard_of_the_reader_in_use_has_passed() -> None:
    reader = _SlowGuardReader()
    service = _service_on(reader)
    outcomes: dict[str, Any] = {}
    first = _in_thread("first", service.list_accounts, outcomes)
    assert reader.entered.wait(WAIT)  # the first call is inside the guard
    second = _in_thread("second", lambda: service.get_balances(ACCOUNT_A), outcomes)
    # Without serialisation the second call reaches the balances here; with it, it waits.
    reader.balances_called.wait(GRACE)
    reader.release.set()
    first.join(WAIT)
    second.join(WAIT)
    assert not first.is_alive() and not second.is_alive()
    assert reader.balances_after_guard == [True]
    assert reader.guards == 1  # one guard per reader, never a second one alongside it
    assert isinstance(outcomes["first"], dict) and outcomes["first"]["accounts"][0]["account"] == ACCOUNT_A
    assert isinstance(outcomes["second"], dict) and outcomes["second"]["account"] == ACCOUNT_A


def test_a_session_dropped_by_another_call_does_not_break_a_call_in_progress() -> None:
    reader = _SlowGuardReader(failing_session_thread="second")
    service = _service_on(reader)
    outcomes: dict[str, Any] = {}
    first = _in_thread("first", service.list_accounts, outcomes)
    assert reader.entered.wait(WAIT)
    second = _in_thread("second", lambda: service.get_balances(ACCOUNT_A), outcomes)
    # Without serialisation the second call ends the session (and drops the reader) here.
    second.join(GRACE)
    reader.release.set()
    first.join(WAIT)
    second.join(WAIT)
    assert not first.is_alive() and not second.is_alive()
    assert not isinstance(outcomes["first"], Exception), repr(outcomes["first"])
    assert outcomes["first"]["accounts"][0]["account"] == ACCOUNT_A
    assert isinstance(outcomes["second"], BankError) and outcomes["second"].code == "session_expired"


@pytest.mark.parametrize(
    "stray",
    [
        {"status": "PDNG", "booking_date": None, "value_date": "2026-06-01"},
        {"status": "PDNG", "booking_date": "2026-06-01"},
        {"status": "BOOK", "booking_date": "2026-11-20", "value_date": "2026-06-01"},
        {"status": "BOOK", "booking_date": None, "value_date": "2026-06-01"},
        {"status": "RJCT", "booking_date": "2026-06-01"},
    ],
)
def test_only_a_booked_operation_extends_the_assured_period(api: FakeApi, stray: dict) -> None:
    """A stray old date does not prove that the bank serves its booked history back to there."""
    operation = {**copy.deepcopy(OLD_PURCHASE), **stray}
    api.transactions[ACCOUNT_A].append({k: v for k, v in operation.items() if v is not None})
    with pytest.raises(BankError) as error:
        _service(api).find_expected_transfer("2026-06-01", amount="123456.78", account=ACCOUNT_A)
    assert error.value.code == "period_not_assured"


def test_the_search_tells_when_candidates_were_cut(api: FakeApi) -> None:
    out = _service(api).find_expected_transfer("2026-11-01", amount="850.00")
    assert out["candidates_truncated"] is False


def test_a_filler_date_before_the_period_assures_nothing(api: FakeApi) -> None:
    api.transactions[ACCOUNT_A].append({**copy.deepcopy(OLD_PURCHASE), "booking_date": "0001-01-01"})
    with pytest.raises(BankError) as error:
        _service(api).find_expected_transfer("2020-01-01", amount="123456.78", account=ACCOUNT_A)
    assert error.value.code == "period_not_assured"


@pytest.mark.parametrize("amount", ["1,250", "1.250", "12.500", "850,000"])
def test_an_ambiguous_thousands_separator_is_refused(service: BankService, api: FakeApi, amount: str) -> None:
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-11-01", amount=amount)
    assert error.value.code == "invalid_request" and "thousands" in error.value.message
    assert amount not in error.value.message and api.requests == []


def test_the_date_advised_for_several_accounts_gives_a_firm_answer(api: FakeApi) -> None:
    api.transactions[ACCOUNT_A].append({**copy.deepcopy(OLD_PURCHASE), "booking_date": "2026-07-01"})
    api.transactions[ACCOUNT_B].append({**copy.deepcopy(OLD_PURCHASE), "booking_date": "2026-08-20"})
    with pytest.raises(BankError) as error:
        _service(api).find_expected_transfer("2026-06-01", amount="123456.78")
    assert f"date_from={ASSURED_FROM}" in error.value.message
    assert _service(api).find_expected_transfer(ASSURED_FROM, amount="123456.78")["verdict"] == "not_found"


def test_a_small_tolerance_of_three_decimals_is_accepted(service: BankService) -> None:
    out = service.find_expected_transfer("2026-11-01", amount="42.50", amount_tolerance="0.005")
    assert out["verdict"] == "found"


def test_the_currency_reaches_the_search(service: BankService) -> None:
    for currency, verdict in (("eur", "found"), ("USD", "not_found")):
        out = service.find_expected_transfer("2026-11-01", amount="42.50", currency=currency)
        assert out["verdict"] == verdict
    with pytest.raises(BankError) as error:
        service.find_expected_transfer("2026-11-01", amount="42.50", currency="euros")
    assert error.value.code == "invalid_request"


def test_a_match_booked_outside_the_period_is_flagged(service: BankService) -> None:
    # The fake bank ignores the dates asked for, as a real one may.
    out = service.find_expected_transfer("2026-11-20", amount="42.50")
    assert out["verdict"] == "candidates" and out["matches"][0]["outside_period"] is True


def test_a_changed_session_file_rebuilds_the_reader(api: FakeApi) -> None:
    """The owner reopened the session while the old one still held: its accounts are the new ones."""
    built, stamp = [], ["first"]

    def factory() -> tuple[EnableBankingReader, StoredSession]:
        built.append(stamp[0])
        client = ReadOnlyClient(lambda: TOKEN, transport=api.transport())
        return EnableBankingReader(client, SESSION_ID), _stored(datetime(2027, 1, 1, tzinfo=UTC))

    service = BankService(factory, clock=lambda: NOW, session_stamp=lambda: stamp[0])
    service.list_accounts()
    service.list_accounts()
    stamp[0] = "second"
    service.list_accounts()
    assert built == ["first", "second"]
