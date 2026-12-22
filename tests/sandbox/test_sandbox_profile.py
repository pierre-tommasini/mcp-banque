"""On-demand tests against the sandbox, through a profile folder: `uv run python -m pytest -m sandbox -q -s`.

Excluded by default (marker `sandbox`), skipped until the owner has made the sandbox profile
folder (key, profile.toml with `environment = "sandbox"`) and opened a session in it with
`--profile`. Like test_sandbox.py, they calibrate themselves on what the sandbox bank holds
and assume nothing about its content; the assured period is read from a coverage the service
gives, never supposed. Assertions compare booleans, counts and codes held in local names, so
that a red run prints none of the bank's data; what they print carries counts and codes only.
"""

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from mcp_banque.config import Config
from mcp_banque.errors import BankError
from mcp_banque.profile import load_profile
from mcp_banque.server import build_server, build_service
from mcp_banque.service import BankService

pytestmark = pytest.mark.sandbox

ROOT = Path(__file__).resolve().parents[2]
PROFILE = ROOT / ".mcp-banque" / "sandbox-profile"
IMPOSSIBLE_AMOUNT = "987654321.99"


def _clock() -> datetime:
    return datetime.now().astimezone()


def _sandbox_profile(folder: Path) -> Config:
    """The profile's configuration, or a skip naming what is missing (nothing read from it)."""
    if not folder.is_dir():
        pytest.skip("no sandbox profile: the owner makes .mcp-banque/sandbox-profile first")
    config = load_profile(str(folder))
    if not config.session_file.is_file():
        pytest.skip("the sandbox profile has no session: the owner opens one with --profile first")
    return config


@pytest.fixture(scope="module")
def config() -> Config:
    return _sandbox_profile(PROFILE)


@pytest.fixture(scope="module")
def service(config: Config) -> BankService:
    return build_service(config, _clock)


@pytest.fixture(scope="module")
def listing(service: BankService) -> dict[str, Any]:
    return service.list_accounts()


@pytest.fixture(scope="module")
def account(listing: dict[str, Any]) -> str:
    count = len(listing["accounts"])
    assert count >= 1, "the sandbox profile's session carries no account"
    return listing["accounts"][0]["account"]


@pytest.fixture(scope="module")
def history(service: BankService, account: str) -> dict[str, Any]:
    """The widest period the bank serves (ten years back, else one year), and what it holds."""
    today = _clock().date()
    ten_years = today.replace(year=today.year - 10, day=min(today.day, 28)).isoformat()
    try:
        return service.list_transactions(account, ten_years)
    except BankError as error:
        if error.code != "period_unavailable":
            raise
    return service.list_transactions(account, (today - timedelta(days=365)).isoformat())


@pytest.fixture(scope="module")
def assured_from(history: dict[str, Any]) -> str:
    return history["coverage"]["assured_from"]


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


def test_the_profile_declares_the_sandbox(config: Config) -> None:
    declared = (config.environment, config.from_profile)
    assert declared == ("sandbox", True)


@pytest.mark.anyio
async def test_accounts_are_listed_through_the_profile(service: BankService, listing: dict[str, Any]) -> None:
    # Reaching the session at all means the guard accepted the application as the profile's.
    environment = listing["server"]["environment"]
    count = len(listing["accounts"])
    assert (environment, count >= 1) == ("sandbox", True)
    async with Client(build_server(service, None), raise_exceptions=True) as client:
        listed = await client.call_tool("list_accounts", {})
    is_error = listed.is_error
    served = listed.structured_content["server"]["environment"]
    served_count = len(listed.structured_content["accounts"])
    assert (is_error, served, served_count == count) == (False, "sandbox", True)
    print(f"\nsandbox profile | accounts: {count}, environment: {environment}")


def test_expected_transfer_is_found_through_the_profile(
    service: BankService, account: str, chosen: dict[str, Any]
) -> None:
    out = service.find_expected_transfer(**_criteria(chosen, account))
    verdict_ok = out["verdict"] in {"found", "candidates"}
    held = _holds(out, chosen)
    complete = out["coverage"]["complete"]
    assert (verdict_ok, held, complete) == (True, True, True)


def test_impossible_transfer_is_not_found_on_an_assured_period(
    service: BankService, account: str, assured_from: str
) -> None:
    out = service.find_expected_transfer(assured_from, amount=IMPOSSIBLE_AMOUNT, account=account)
    not_found = out["verdict"] == "not_found"
    assured = out["coverage"]["assured"] is True
    returned = (len(out["matches"]), len(out["candidates"]))
    assert (not_found, assured, returned) == (True, True, (0, 0))


def test_a_search_before_the_assured_period_is_a_dated_error(
    service: BankService, account: str, assured_from: str
) -> None:
    ten_years_before = (date.fromisoformat(assured_from) - timedelta(days=3653)).isoformat()
    with pytest.raises(BankError) as caught:
        service.find_expected_transfer(ten_years_before, amount=IMPOSSIBLE_AMOUNT, account=account)
    code = caught.value.code
    print(f"\nsandbox profile | search before the assured period: {code}")
    assert code == "period_not_assured"
