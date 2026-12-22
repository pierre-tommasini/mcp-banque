"""Turns the aggregator's JSON responses into domain types.

Every reading goes through `ReadOnlyClient.get`. What cannot be read is described by a
shape problem: a documented field and a kind of anomaly, both taken from the fixed
vocabulary below (`FIELDS`, `PROBLEMS`). Never a value, never a field name read in the
response: the diagnostic is written in the code.

- An operation that cannot be read is set aside: it gives a `ShapeProblem` in
  `TransactionList.set_aside`, a log line `set aside: <field> <problem>`, and the other
  operations come out. A debit sent with a negative amount is made positive and flagged;
  a credit sent with a negative amount is set aside.
- Anything unreadable above the operation (the list itself, a balance, an account's
  details, the session, the application) fails the whole call with `aggregator_error`,
  its sentence naming the field and the problem.
"""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from mcp_banque.domain import (
    BALANCE_LABELS,
    Account,
    Application,
    Balance,
    SessionState,
    ShapeProblem,
    Transaction,
    mask_identifier,
)
from mcp_banque.enablebanking.client import ReadOnlyClient
from mcp_banque.errors import BankError

PROBLEMS = ("missing", "wrong_type", "bad_format", "unknown_value", "contradictory_sign")
FIELDS = (
    # an operation
    "transactions",  # the list itself: the whole call fails
    "transaction",  # one item of the list, not an object: that operation is set aside
    "transaction_amount",
    "transaction_amount.amount",
    "transaction_amount.currency",
    "credit_debit_indicator",
    "status",
    "booking_date",
    "value_date",
    "transaction_date",
    "remittance_information",
    "creditor",
    "debtor",
    "creditor_account",
    "debtor_account",
    "entry_reference",
    "reference_number",
    "continuation_key",
    # a balance
    "balances",
    "balance_amount",
    "balance_amount.amount",
    "balance_amount.currency",
    "balance_type",
    "reference_date",
    # an account's details
    "currency",
    "name",
    "cash_account_type",
    "account_id",
    # the session (its `status` is the name above)
    "accounts",
    "access",
    "access.valid_until",
    # the application
    "environment",
    "active",
)

_AMOUNT = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DIRECTIONS = {"CRDT": "credit", "DBIT": "debit"}
_STATUS_WORDS = {"BOOK": "booked", "PDNG": "pending"}
_STATUS_CODES = {word: code for code, word in _STATUS_WORDS.items()}

logger = logging.getLogger("mcp_banque")


class _Unreadable(Exception):
    """Raised inside the parsers with the field read and the problem met; nothing else."""

    def __init__(self, field: str, problem: str) -> None:
        if field not in FIELDS or problem not in PROBLEMS:
            raise ValueError("shape problem off the fixed vocabulary")
        super().__init__(field, problem)
        self.shape = ShapeProblem(field, problem)


@dataclass(frozen=True)
class TransactionList:
    transactions: tuple[Transaction, ...]
    complete: bool  # False if the page cap was reached, or a page came back twice, with a page still pending
    set_aside: tuple[ShapeProblem, ...] = ()  # one per operation that could not be read


def _unreadable(problem: _Unreadable) -> BankError:
    field, kind = problem.shape.field, problem.shape.problem
    logger.warning("unreadable response: %s %s", field, kind)
    return BankError(
        "aggregator_error", f"The aggregator returned a response that could not be read ({field}: {kind})."
    )


def _object(value: Any, field: str) -> Mapping[str, Any]:
    if value is None:
        raise _Unreadable(field, "missing")
    if not isinstance(value, Mapping):
        raise _Unreadable(field, "wrong_type")
    return value


def _list(value: Any, field: str) -> list[Any]:
    if value is None:
        raise _Unreadable(field, "missing")
    if not isinstance(value, list):
        raise _Unreadable(field, "wrong_type")
    return value


def _text(value: Any, field: str) -> str:
    if value is None:
        raise _Unreadable(field, "missing")
    if not isinstance(value, str):
        raise _Unreadable(field, "wrong_type")
    return value


def _optional_text(value: Any, field: str) -> str | None:
    return None if value is None else _text(value, field)


def _optional_object(value: Any, field: str) -> Mapping[str, Any] | None:
    return None if value is None else _object(value, field)


def _amount(value: Any, object_field: str, amount_field: str, currency_field: str) -> tuple[Decimal, str]:
    """Read `{"currency", "amount"}`: a finite decimal string with a dot, sign kept."""
    money = _object(value, object_field)
    amount = _text(money.get("amount"), amount_field)
    if not _AMOUNT.fullmatch(amount):
        raise _Unreadable(amount_field, "bad_format")
    return Decimal(amount), _text(money.get("currency"), currency_field)


def _date(value: Any, field: str) -> date | None:
    if value is None:
        return None
    text = _text(value, field)
    if not _DATE.fullmatch(text):
        raise _Unreadable(field, "bad_format")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise _Unreadable(field, "bad_format") from None


def _datetime_with_offset(value: Any, field: str) -> datetime | None:
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(_text(value, field))
    except ValueError:
        raise _Unreadable(field, "bad_format") from None
    if moment.tzinfo is None:
        raise _Unreadable(field, "bad_format")
    return moment


def _account_number(value: Any, field: str) -> str | None:
    """An account reference: its IBAN, else its other identification, masked.

    Any anomaly inside the reference is reported on the reference's own field.
    """
    reference = _optional_object(value, field)
    if reference is None:
        return None
    iban = _optional_text(reference.get("iban"), field)
    if iban:
        return mask_identifier(iban)
    other = _optional_object(reference.get("other"), field)
    if other is None:
        return None
    return mask_identifier(_optional_text(other.get("identification"), field))


def _transaction(value: Any) -> Transaction:
    raw = _object(value, "transaction")
    amount, currency = _amount(
        raw.get("transaction_amount"),
        "transaction_amount",
        "transaction_amount.amount",
        "transaction_amount.currency",
    )
    indicator = _text(raw.get("credit_debit_indicator"), "credit_debit_indicator")
    direction = _DIRECTIONS.get(indicator)
    if direction is None:
        raise _Unreadable("credit_debit_indicator", "unknown_value")
    # The amount is documented without sign, the direction being in the indicator. A negative
    # debit says the same thing twice and is made positive; a negative credit contradicts itself.
    # A `-0.00` is zero: neither made positive nor set aside. The sign is turned without the
    # decimal context, so no digit is rounded away.
    normalised = amount < 0
    if normalised:
        if direction == "credit":
            raise _Unreadable("transaction_amount.amount", "contradictory_sign")
        amount = amount.copy_negate()
    elif amount.is_zero():
        amount = amount.copy_abs()
    status = _text(raw.get("status"), "status")
    # The counterparty of a credit is its debtor; of a debit, its creditor.
    side = "debtor" if direction == "credit" else "creditor"
    party = _optional_object(raw.get(side), side)
    remittance = raw.get("remittance_information")
    if remittance is None:
        remittance = []
    if not isinstance(remittance, list):
        raise _Unreadable("remittance_information", "wrong_type")
    # The bank's reference of the entry, and the reference the payer was asked to quote.
    entry_reference = _optional_text(raw.get("entry_reference"), "entry_reference") or None
    # Both are searched: one that cannot be read sets the operation aside, never drops in silence.
    reference_number = raw.get("reference_number")
    if type(reference_number) is int:
        reference_number = str(reference_number)
    reference_number = _optional_text(reference_number, "reference_number") or None
    return Transaction(
        booking_date=_date(raw.get("booking_date"), "booking_date"),
        value_date=_date(raw.get("value_date"), "value_date"),
        transaction_date=_date(raw.get("transaction_date"), "transaction_date"),
        amount=amount,
        currency=currency,
        direction=direction,
        status=_STATUS_WORDS.get(status, status),
        counterparty_name=_optional_text(party.get("name"), side) if party is not None else None,
        counterparty_account=_account_number(raw.get(f"{side}_account"), f"{side}_account"),
        remittance=tuple(_text(line, "remittance_information") for line in remittance),
        reference=entry_reference or reference_number,
        reference_number=reference_number if entry_reference not in (None, reference_number) else None,
        amount_sign_normalised=normalised,
    )


def _balance(value: Any) -> Balance:
    raw = _object(value, "balances")
    kind = _text(raw.get("balance_type"), "balance_type")
    amount, currency = _amount(
        raw.get("balance_amount"), "balance_amount", "balance_amount.amount", "balance_amount.currency"
    )
    reference_date = _date(raw.get("reference_date"), "reference_date")
    return Balance(kind, BALANCE_LABELS.get(kind), amount, currency, reference_date)


class EnableBankingReader:
    """Reads one session's accounts through the read-only client.

    An account's details do not change within a session: each is read once and kept in
    memory for the life of the reader, nothing on disk. A rebuilt reader starts
    from nothing.
    """

    def __init__(self, client: ReadOnlyClient, session_id: str) -> None:
        self._client = client
        self._session_id = session_id
        self._accounts: dict[str, Account] = {}

    def application(self) -> Application:
        body = self._client.get("/application")
        try:
            environment = _text(body.get("environment"), "environment")
            active = body.get("active")
            if active is None:
                raise _Unreadable("active", "missing")
            if not isinstance(active, bool):
                raise _Unreadable("active", "wrong_type")
            return Application(environment, active)
        except _Unreadable as problem:
            raise _unreadable(problem) from None

    def session(self) -> SessionState:
        body = self._client.get(f"/sessions/{self._session_id}")
        try:
            status = _text(body.get("status"), "status")
            access = _optional_object(body.get("access"), "access")
            valid_until = (
                _datetime_with_offset(access.get("valid_until"), "access.valid_until") if access else None
            )
            accounts = _list(body.get("accounts"), "accounts")
            return SessionState(status, valid_until, tuple(_text(uid, "accounts") for uid in accounts))
        except _Unreadable as problem:
            raise _unreadable(problem) from None

    def account(self, account_id: str) -> Account:
        kept = self._accounts.get(account_id)
        if kept is not None:
            return kept
        body = self._client.get(f"/accounts/{account_id}/details")
        try:
            account = Account(
                account_id,
                _optional_text(body.get("name"), "name"),
                # A bank that gives no currency is written `XXX` by the aggregator: kept as it is.
                _text(body.get("currency"), "currency"),
                _optional_text(body.get("cash_account_type"), "cash_account_type"),
                _account_number(body.get("account_id"), "account_id"),
            )
        except _Unreadable as problem:
            raise _unreadable(problem) from None
        self._accounts[account_id] = account
        return account

    def balances(self, account_id: str) -> list[Balance]:
        body = self._client.get(f"/accounts/{account_id}/balances")
        try:
            return [_balance(item) for item in _list(body.get("balances"), "balances")]
        except _Unreadable as problem:
            raise _unreadable(problem) from None

    def transactions(
        self,
        account_id: str,
        date_from: date,
        date_to: date,
        status: str | None = None,
        max_pages: int = 50,
    ) -> TransactionList:
        """Read every page of the period, up to `max_pages`; `strategy` is left to the API.

        An operation that cannot be read is set aside and counted; the page itself, or its
        continuation key, unreadable fails the call.
        """
        params = {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()}
        if status is not None:
            if status not in _STATUS_CODES:
                raise BankError("invalid_request", "The status filter must be 'booked' or 'pending'.")
            params["transaction_status"] = _STATUS_CODES[status]
        read: list[Transaction] = []
        set_aside: list[ShapeProblem] = []
        key: str | None = None
        seen: list[tuple[str, list[Any]]] = []
        for _ in range(max_pages):
            page_params = dict(params)
            if key is not None:
                page_params["continuation_key"] = key
            body = self._client.get(f"/accounts/{account_id}/transactions", page_params)
            try:
                items = _list(body.get("transactions"), "transactions")
                key = _optional_text(body.get("continuation_key"), "continuation_key") or None
            except _Unreadable as problem:
                raise _unreadable(problem) from None
            if key is not None:
                if (key, items) in seen:
                    break  # a page again: the bank goes round in circles, on its daily quota
                seen.append((key, items))
            for item in items:
                try:
                    read.append(_transaction(item))
                except _Unreadable as problem:
                    set_aside.append(problem.shape)
                    logger.warning("set aside: %s %s", problem.shape.field, problem.shape.problem)
            if key is None:
                return TransactionList(tuple(read), True, tuple(set_aside))
        return TransactionList(tuple(read), False, tuple(set_aside))
