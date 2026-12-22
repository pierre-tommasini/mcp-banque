"""Frozen domain types shared by every module of the server."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

BALANCE_LABELS: dict[str, str] = {
    "CLAV": "closing available",
    "CLBD": "closing booked",
    "FWAV": "forward available",
    "INFO": "information",
    "ITAV": "interim available",
    "ITBD": "interim booked",
    "OPAV": "opening available",
    "OPBD": "opening booked",
    "PRCD": "previously closed booked",
    "XPCD": "expected",
    "VALU": "value date",
    "OTHR": "other",
}


def mask_identifier(value: str | None) -> str | None:
    """Hide an account identifier: keep only the last four characters of a long one."""
    if value is None:
        return None
    compact = "".join(value.split())
    if len(compact) >= 8:
        return "****" + compact[-4:]
    return "****"


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True)
class ShapeProblem:
    """What made a response unreadable: a documented field and a kind of anomaly.

    Both come from a fixed vocabulary written in the adapter; never a value nor a field
    name read in the response.
    """

    field: str
    problem: str


@dataclass(frozen=True)
class Application:
    environment: str
    active: bool


@dataclass(frozen=True)
class SessionState:
    status: str
    valid_until: datetime | None
    account_ids: tuple[str, ...]


@dataclass(frozen=True)
class Account:
    id: str
    name: str | None
    currency: str
    type: str | None
    identification: str | None  # already masked


@dataclass(frozen=True)
class Balance:
    type: str
    label: str | None
    amount: Decimal
    currency: str
    reference_date: date | None


@dataclass(frozen=True)
class Transaction:
    booking_date: date | None
    value_date: date | None
    transaction_date: date | None
    amount: Decimal
    currency: str
    direction: Literal["credit", "debit"]
    status: str
    counterparty_name: str | None
    counterparty_account: str | None  # already masked
    remittance: tuple[str, ...]
    reference: str | None
    amount_sign_normalised: bool = False  # a debit sent with a negative amount, made positive
    reference_number: str | None = None  # the payment's own reference, when `reference` is another

    @property
    def date(self) -> date | None:
        return self.booking_date or self.value_date or self.transaction_date

    def to_dict(self) -> dict[str, Any]:
        rendered: dict[str, Any] = {
            "date": _iso(self.date),
            "booking_date": _iso(self.booking_date),
            "value_date": _iso(self.value_date),
            "amount": format(self.amount, "f"),
            "currency": self.currency,
            "direction": self.direction,
            "status": self.status,
            "counterparty": self.counterparty_name,
            "counterparty_account": self.counterparty_account,
            "remittance": list(self.remittance),
            "reference": self.reference,
        }
        if self.reference_number is not None:
            rendered["reference_number"] = self.reference_number
        if self.amount_sign_normalised:
            rendered["amount_sign_normalised"] = True
        return rendered
