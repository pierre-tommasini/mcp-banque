"""On-demand tests against the aggregator's sandbox: `uv run python -m pytest -m sandbox -q -s`.

Excluded by default (marker `sandbox`), skipped until the owner has filled `.env`, stored
the key and opened a session. They calibrate themselves on what the sandbox bank holds and
assume nothing about its content. What they print carries counts, codes and an order only:
no identifier, no name, no amount. Assertions compare booleans and counts, so that a red run
prints none of the bank's data either.
"""

import os
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from mcp_banque.config import Config, load_config
from mcp_banque.errors import BankError
from mcp_banque.server import build_server, build_service
from mcp_banque.service import BankService

pytestmark = pytest.mark.sandbox

ROOT = Path(__file__).resolve().parents[2]
IMPOSSIBLE_AMOUNT = "987654321.99"


def _clock() -> datetime:
    return datetime.now().astimezone()


@pytest.fixture(scope="module")
def config() -> Config:
    config = load_config(ROOT, os.environ)
    key = config.private_key_path
    if config.application_id is None or key is None or not key.is_file() or not config.session_file.is_file():
        pytest.skip("the sandbox is not set up: fill .env, store the key and open a session first")
    return config


@pytest.fixture(scope="module")
def service(config: Config) -> BankService:
    return build_service(config, _clock)


@pytest.fixture(scope="module")
def listing(service: BankService) -> dict[str, Any]:
    return service.list_accounts()


@pytest.fixture(scope="module")
def account(listing: dict[str, Any]) -> str:
    assert listing["accounts"], "the sandbox session carries no account"
    return listing["accounts"][0]["account"]


@pytest.fixture(scope="module")
def window(service: BankService, account: str) -> tuple[str, dict[str, Any]]:
    """The widest period the bank serves (ten years back, else one year), and what it holds."""
    today = _clock().date()
    ten_years = today.replace(year=today.year - 10, day=min(today.day, 28)).isoformat()
    try:
        return ten_years, service.list_transactions(account, ten_years)
    except BankError as error:
        if error.code != "period_unavailable":
            raise
    one_year = (today - timedelta(days=365)).isoformat()
    return one_year, service.list_transactions(account, one_year)


@pytest.fixture(scope="module")
def window_start(window: tuple[str, dict[str, Any]]) -> str:
    return window[0]


@pytest.fixture(scope="module")
def history(window: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return window[1]


@pytest.fixture(scope="module")
def chosen(history: dict[str, Any]) -> dict[str, Any]:
    """One credit read from the sandbox, preferably with a remittance line and a date."""
    credits = [t for t in history["transactions"] if t["direction"] == "credit" and t["date"]]
    if not credits:
        pytest.fail("the sandbox bank holds no credit: the owner adds one in the aggregator's control panel")
    with_text = [t for t in credits if t["remittance"] and t["remittance"][0].strip()]
    return (with_text or credits)[0]


def _criteria(chosen: dict[str, Any], account: str) -> dict[str, Any]:
    criteria = {
        "date_from": chosen["date"],
        "date_to": chosen["date"],
        "amount": chosen["amount"],
        "account": account,
    }
    if chosen["remittance"] and chosen["remittance"][0].strip():
        criteria["remittance"] = chosen["remittance"][0]
    elif chosen["counterparty"]:
        criteria["counterparty"] = chosen["counterparty"]
    return criteria


def _holds(out: dict[str, Any], chosen: dict[str, Any]) -> bool:
    """Whether the chosen operation is among the matches or the candidates of a search."""
    return any(entry["transaction"] == chosen for entry in out["matches"] + out["candidates"])


def _masked(value: str | None) -> bool:
    return value is None or value.startswith("****")


def test_application_is_sandbox(listing: dict[str, Any]) -> None:
    # Reaching the session at all means the guard accepted the application as a sandbox one.
    assert listing["session"]["status"] == "AUTHORIZED"
    assert listing["session"]["days_left"] >= 0
    assert len(listing["accounts"]) >= 1


def test_accounts_balances_and_transactions_are_readable(
    service: BankService, listing: dict[str, Any], account: str, history: dict[str, Any]
) -> None:
    unmasked_accounts = sum(1 for entry in listing["accounts"] if not _masked(entry["identification"]))
    assert unmasked_accounts == 0, f"{unmasked_accounts} account number(s) not masked"

    balances = service.get_balances(account)["balances"]
    assert len(balances) >= 1
    unreadable = sum(1 for balance in balances if not Decimal(balance["amount"]).is_finite())
    assert unreadable == 0, f"{unreadable} balance amount(s) not finite"

    transactions = history["transactions"]
    assert history["coverage"]["complete"] is True
    assert len(transactions) >= 1
    odd_direction = sum(1 for t in transactions if t["direction"] not in {"credit", "debit"})
    negative = sum(1 for t in transactions if Decimal(t["amount"]) < 0)
    unmasked = sum(1 for t in transactions if not _masked(t["counterparty_account"]))
    assert (odd_direction, negative, unmasked) == (0, 0, 0), (
        f"{odd_direction} unknown direction(s), {negative} negative amount(s), "
        f"{unmasked} counterparty account(s) not masked"
    )


def test_probe(
    config: Config,
    service: BankService,
    listing: dict[str, Any],
    account: str,
    history: dict[str, Any],
    window_start: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """What the documentation leaves open, observed and printed (counts, codes and an order only)."""
    transactions = history["transactions"]
    dates = sorted(t["date"] for t in transactions if t["date"])
    counts = Counter((t["direction"], t["status"]) for t in transactions)
    lines = [
        f"accounts: {len(listing['accounts'])}",
        f"window read: from {window_start}",
        "operations by direction and status: "
        + ", ".join(f"{direction}/{status}={count}" for (direction, status), count in sorted(counts.items())),
        f"operations: {len(transactions)}, undated: {sum(1 for t in transactions if not t['date'])}",
    ]

    # Page size and order: what one page holds, against the whole.
    one_page = build_service(config, _clock, max_pages=1).list_transactions(account, window_start)
    first = one_page["coverage"]
    lines.append(f"first page: {len(one_page['transactions'])} operation(s)")
    if first["complete"] or not dates:
        order = "a single page"
    elif first["latest_seen"] == dates[-1] and first["earliest_seen"] != dates[0]:
        order = "most recent first"
    elif first["earliest_seen"] == dates[0] and first["latest_seen"] != dates[-1]:
        order = "oldest first"
    else:
        order = "unclear"
    lines.append(f"page order: {order}")

    # A period the bank cannot hold: ten years before the window.
    old_start = date.fromisoformat(window_start) - timedelta(days=3653)
    old_end = old_start + timedelta(days=30)
    try:
        old = service.list_transactions(account, old_start.isoformat(), old_end.isoformat())
        lines.append(
            f"period ten years before the window: {len(old['transactions'])} operation(s),"
            f" complete={old['coverage']['complete']}"
        )
    except BankError as error:
        lines.append(f"period ten years before the window: {error.code}")

    with capsys.disabled():
        print()
        for line in lines:
            print("sandbox probe |", line)
    # One page never holds more than the whole, and a capped read never claims the period.
    assert len(one_page["transactions"]) <= len(transactions)
    assert first["complete"] or "date_from" not in first


def test_expected_transfer_is_found(service: BankService, account: str, chosen: dict[str, Any]) -> None:
    out = service.find_expected_transfer(**_criteria(chosen, account))
    assert out["verdict"] in {"found", "candidates"}
    assert _holds(out, chosen), "the chosen credit is not among the results"
    assert out["coverage"]["complete"] is True


def test_impossible_transfer_is_not_found(
    service: BankService, account: str, history: dict[str, Any]
) -> None:
    # Over the whole history: the search follows every page before it may answer "nothing".
    earliest = min(t["date"] for t in history["transactions"] if t["date"])
    out = service.find_expected_transfer(earliest, amount=IMPOSSIBLE_AMOUNT, account=account)
    assert out["verdict"] == "not_found"
    assert out["coverage"]["complete"] is True
    assert (len(out["matches"]), len(out["candidates"])) == (0, 0)


@pytest.mark.anyio
async def test_through_the_protocol(service: BankService, account: str, chosen: dict[str, Any]) -> None:
    day = {"date_from": chosen["date"], "date_to": chosen["date"], "account": account}
    async with Client(build_server(service, None), raise_exceptions=True) as client:
        found = await client.call_tool("find_expected_transfer", _criteria(chosen, account))
        nothing = await client.call_tool("find_expected_transfer", {**day, "amount": IMPOSSIBLE_AMOUNT})
    assert found.is_error is False
    assert found.structured_content["verdict"] in {"found", "candidates"}
    assert _holds(found.structured_content, chosen), "the chosen credit is not among the results"
    assert nothing.is_error is False
    assert nothing.structured_content["verdict"] == "not_found"
