"""The service behind the tools: checks the arguments, guards the environment, shapes the outputs.

Order of checks for every call that reads the API, before any request: the arguments
(`invalid_request`), then the reader (`config_incomplete`, `session_missing`), then the end
date of the stored session (`session_expired`), then the environment guard
(`profile.check_application`: `not_sandbox`, `environment_mismatch`, `application_inactive`),
run once per reader built and remembered only when it succeeded. Without a profile the guard
passes the sandbox only; with one, the environment the profile declares.
The tool calls are serialised behind one lock held by the service.
No variable, argument or setting lifts the guard. No message carries the session
identifier, the token, or any text coming from the API.
"""

import functools
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Concatenate, ParamSpec, Protocol, TypeVar

from mcp_banque import __version__
from mcp_banque.config import REOPEN_SESSION, StoredSession
from mcp_banque.domain import Account, Application, Balance, SessionState, Transaction
from mcp_banque.enablebanking.adapter import TransactionList
from mcp_banque.enablebanking.client import UNKNOWN_ACCOUNT
from mcp_banque.errors import BankError
from mcp_banque.matching import Criteria, Evaluation, search
from mcp_banque.profile import check_application

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DECIMAL = re.compile(r"[0-9]+(?:[.,][0-9]+)?")
_THOUSANDS = re.compile(r"[1-9][0-9]{0,2}[.,][0-9]{3}")  # 1,250: a thousand or a unit?
_CURRENCY = re.compile(r"[A-Za-z]{3}")
_STATUSES = ("booked", "pending")

_SESSION_CODES = frozenset({"session_expired", "session_missing"})
_P = ParamSpec("_P")
_R = TypeVar("_R")

ASSURED_DAYS = 90  # many banks serve only the last 90 days once the authorization is an hour old

_NOT_ASSURED = (
    "Nothing matched from {assured_from} on. Before that date the bank may not have served its "
    "history, so 'not found' cannot be asserted for the whole period. Search again with "
    "date_from={assured_from} for a firm answer."
)
_NEVER_ASSURED = (
    "The requested period lies entirely before {assured_from}, the earliest date the bank is known "
    "to serve: no firm answer is possible for it."
)

_SESSION_ENDED = (
    f"The bank session has expired or is no longer authorized; {REOPEN_SESSION}. "
    "The server never opens a session itself."
)


class Reader(Protocol):
    """What the service needs from the reader (`EnableBankingReader` has this shape)."""

    def application(self) -> Application: ...
    def session(self) -> SessionState: ...
    def account(self, account_id: str) -> Account: ...
    def balances(self, account_id: str) -> list[Balance]: ...
    def transactions(
        self, account_id: str, date_from: date, date_to: date, status: str | None = None, max_pages: int = 50
    ) -> TransactionList: ...


def _invalid(message: str) -> BankError:
    return BankError("invalid_request", message)


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _account_argument(value: Any) -> str:
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise _invalid("account must be an account identifier as given by list_accounts.")
    return value


def _date_argument(name: str, value: Any) -> date:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise _invalid(f"{name} must be a date written YYYY-MM-DD.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _invalid(f"{name} is not a valid calendar date.") from None


def _period(date_from: Any, date_to: Any, today: date) -> tuple[date, date]:
    start = _date_argument("date_from", date_from)
    end = today if date_to is None else _date_argument("date_to", date_to)
    if start > today:
        raise _invalid("date_from must not be in the future.")
    if end > today:
        raise _invalid("date_to must not be in the future.")
    if start > end:
        raise _invalid("date_from must not be after date_to.")
    return start, end


def _decimal_argument(name: str, value: Any) -> Decimal:
    """A non-negative decimal: digits, with a dot or a comma as decimal separator."""
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise _invalid(
            f"{name} must be a non-negative decimal number such as 850.00 or 850,00, "
            "without sign or thousands separator."
        )
    if _THOUSANDS.fullmatch(value):
        raise _invalid(
            f"{name} is ambiguous: three digits after the separator may be thousands or decimals. "
            "Write 1250.00 for thousands; for three decimals, add a zero, such as 12.3450."
        )
    return Decimal(value.replace(",", "."))


def _currency_argument(value: Any) -> str:
    if not isinstance(value, str) or not _CURRENCY.fullmatch(value):
        raise _invalid("currency must be a three-letter code such as EUR.")
    return value.upper()


def _coverage(
    reads: list[tuple[str, TransactionList]], start: date, end: date, today: date
) -> dict[str, Any]:
    """What the reads cover: read in full or not, assured or not, and what was set aside.

    `complete`: every page read and no operation set aside. For each account read, the
    assured period starts at the earlier of today minus ASSURED_DAYS and the oldest booking date
    of a booked operation of the period (a sign that the bank serves back to there). A pending
    operation, a value date or a date before the period says nothing of the booked history and
    does not count. Over several accounts, the latest of these starts counts.
    `assured`: complete, and the period does not start before it.
    """
    floor = today - timedelta(days=ASSURED_DAYS)
    starts = [
        min(
            [
                floor,
                *(
                    t.booking_date
                    for t in read.transactions
                    if t.status == "booked" and t.booking_date is not None and t.booking_date >= start
                ),
            ]
        )
        for _, read in reads
    ]
    assured_from = max(starts, default=floor)
    complete = all(read.complete and not read.set_aside for _, read in reads)
    assured = complete and start >= assured_from
    dates = [t.date for _, read in reads for t in read.transactions if t.date is not None]
    shapes = Counter((shape.field, shape.problem) for _, read in reads for shape in read.set_aside)
    coverage: dict[str, Any] = {"complete": complete, "assured": assured}
    if assured:
        coverage["date_from"], coverage["date_to"] = start.isoformat(), end.isoformat()
    coverage.update(
        {
            "earliest_seen": _iso(min(dates)) if dates else None,
            "latest_seen": _iso(max(dates)) if dates else None,
            "assured_from": assured_from.isoformat(),
            "set_aside": {
                "count": sum(shapes.values()),
                "shapes": [
                    {"field": field, "problem": problem, "count": count}
                    for (field, problem), count in sorted(
                        shapes.items(), key=lambda item: (-item[1], item[0])
                    )
                ],
            },
        }
    )
    return coverage


def _by_recency(transactions: Iterable[Transaction]) -> list[Transaction]:
    """Most recent first, a transaction without any date last."""

    def key(t: Transaction) -> tuple[int, int]:
        d = t.date
        return (1, 0) if d is None else (0, -d.toordinal())

    return sorted(transactions, key=key)


def _match(e: Evaluation) -> dict[str, Any]:
    return {
        "account": e.account_id,
        "transaction": e.transaction.to_dict(),
        "criteria": {"amount": e.amount, "counterparty": e.counterparty, "remittance": e.remittance},
        "counterparty_found_in": e.counterparty_found_in,
        "amount_difference": format(e.amount_difference, "f") if e.amount_difference is not None else None,
        **({"outside_period": True} if e.outside_period else {}),
        **({"approximate_text": True} if e.approximate_text else {}),
    }


def _drops_ended_session(
    tool: "Callable[Concatenate[BankService, _P], _R]",
) -> "Callable[Concatenate[BankService, _P], _R]":
    """Run the tool under the service's lock; on a session error, forget the kept reader.

    The SDK runs each synchronous tool in a worker thread: holding the lock for the whole
    call serialises the calls, so no call sees a reader another call is building, checking
    or dropping. After a session error the next call builds the reader again: the owner may
    have opened a new session in between. Any other error keeps the reader (one long-lived
    reader, never one per call).
    """

    @functools.wraps(tool)
    def wrapper(self: "BankService", *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with self._lock:
            try:
                return tool(self, *args, **kwargs)
            except BankError as error:
                if error.code in _SESSION_CODES:
                    self._reader = None
                    self._stored = None
                    self._environment_checked = False  # the guard belongs to the reader
                raise

    return wrapper


class BankService:
    """Read-only operations on the stored session's accounts, for the MCP tools."""

    def __init__(
        self,
        reader_factory: Callable[[], tuple[Reader, StoredSession]],
        clock: Callable[[], datetime],
        max_pages: int = 50,
        *,
        environment: str = "sandbox",
        from_profile: bool = False,
        session_stamp: Callable[[], object] = lambda: None,
    ) -> None:
        """`session_stamp` changes when the stored session does; the reader is then built again."""
        self._reader_factory = reader_factory
        self._clock = clock
        self._max_pages = max_pages
        self._environment = environment
        self._from_profile = from_profile
        self._session_stamp = session_stamp
        self._stamp: object = None  # the stamp of the session the reader was built from
        self._reader: Reader | None = None
        self._stored: StoredSession | None = None
        self._environment_checked = False
        self._lock = threading.RLock()  # held for the whole of each tool call

    # --- checks shared by every call ---------------------------------------------------

    def _today(self) -> date:
        return self._clock().date()

    def _ready_reader(self) -> tuple[Reader, StoredSession]:
        """Build the reader once, check the stored session's end, then the environment guard.

        Called under the service's lock. Returns the very reader it checked, never a fresh
        read of the attribute.
        """
        reader, stored = self._reader, self._stored
        stamp = self._session_stamp()  # taken before the file is read: a later change is seen next time
        if reader is None or stored is None or stamp != self._stamp:
            # A failure here is not remembered: the next call tries again.
            self._reader = self._stored = None
            reader, stored = self._reader_factory()
            self._stamp = stamp
            # Every reader built by the factory goes through the environment guard once.
            self._reader, self._stored, self._environment_checked = reader, stored, False
        if stored.valid_until <= self._clock():
            raise BankError("session_expired", _SESSION_ENDED)
        if not self._environment_checked:
            application = reader.application()
            check_application(
                application.environment,
                application.active,
                expected=self._environment,
                from_profile=self._from_profile,
            )
            self._environment_checked = True
        return reader, stored

    def _authorized_session(self, reader: Reader) -> SessionState:
        state = reader.session()
        if state.status != "AUTHORIZED":
            raise BankError("session_expired", _SESSION_ENDED)
        return state

    def _session_account(self, reader: Reader, account: str) -> None:
        if account not in self._authorized_session(reader).account_ids:
            raise BankError("unknown_account", UNKNOWN_ACCOUNT)

    # --- tools -------------------------------------------------------------------------

    @_drops_ended_session
    def list_accounts(self) -> dict[str, Any]:
        reader, stored = self._ready_reader()
        state = self._authorized_session(reader)
        valid_until = state.valid_until or stored.valid_until
        accounts = [reader.account(uid) for uid in state.account_ids]
        return {
            # The environment guarded at the reader's construction: the one this service expects.
            "server": {"version": __version__, "environment": self._environment},
            "session": {
                "status": state.status,
                "valid_until": valid_until.isoformat(),
                "days_left": (valid_until - self._clock()).days,
            },
            "accounts": [
                {
                    "account": a.id,
                    "name": a.name,
                    "currency": a.currency,
                    "type": a.type,
                    "identification": a.identification,
                }
                for a in accounts
            ],
        }

    @_drops_ended_session
    def get_balances(self, account: str) -> dict[str, Any]:
        account = _account_argument(account)
        reader, _ = self._ready_reader()
        self._session_account(reader, account)
        return {
            "account": account,
            "balances": [
                {
                    "type": b.type,
                    "label": b.label,
                    "amount": format(b.amount, "f"),
                    "currency": b.currency,
                    "reference_date": _iso(b.reference_date),
                }
                for b in reader.balances(account)
            ],
        }

    @_drops_ended_session
    def list_transactions(
        self,
        account: str,
        date_from: str,
        date_to: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        account = _account_argument(account)
        today = self._today()  # read once: the period and its coverage share the same day
        start, end = _period(date_from, date_to, today)
        if status is not None and status not in _STATUSES:
            raise _invalid("status must be 'booked' or 'pending', or be left out.")
        reader, _ = self._ready_reader()
        self._session_account(reader, account)
        read = reader.transactions(account, start, end, status, max_pages=self._max_pages)
        return {
            "account": account,
            # Information only: listing refuses nothing, whatever the period.
            "coverage": _coverage([(account, read)], start, end, today),
            "transactions": [t.to_dict() for t in _by_recency(read.transactions)],
        }

    @_drops_ended_session
    def find_expected_transfer(
        self,
        date_from: str,
        date_to: str | None = None,
        amount: str | None = None,
        amount_tolerance: str | None = None,
        counterparty: str | None = None,
        remittance: str | None = None,
        direction: str = "received",
        account: str | None = None,
        currency: str | None = None,
    ) -> dict[str, Any]:
        today = self._today()  # read once: the period and its coverage share the same day
        start, end = _period(date_from, date_to, today)
        criteria = Criteria(
            amount=None if amount is None else _decimal_argument("amount", amount),
            tolerance=Decimal("0")
            if amount_tolerance is None
            else _decimal_argument("amount_tolerance", amount_tolerance),
            counterparty=counterparty,
            remittance=remittance,
            direction=direction,  # type: ignore[arg-type]  # checked by Criteria
            currency=None if currency is None else _currency_argument(currency),
        )
        if account is not None:
            account = _account_argument(account)

        reader, _ = self._ready_reader()
        state = self._authorized_session(reader)
        if account is None:
            searched = list(state.account_ids)
            if not searched:
                # Never a "nothing found" from having searched nothing.
                raise BankError("unknown_account", "The current session carries no account to search.")
        elif account in state.account_ids:
            searched = [account]
        else:
            raise BankError("unknown_account", UNKNOWN_ACCOUNT)

        reads = [(uid, reader.transactions(uid, start, end, max_pages=self._max_pages)) for uid in searched]
        coverage = _coverage(reads, start, end, today)
        # An incomplete read with nothing matched is `incomplete_search`, raised by search.
        result = search(
            ((uid, t) for uid, read in reads for t in read.transactions),
            criteria,
            complete=coverage["complete"],
            period=(start, end),
            until_now=end == today,
        )
        if result.verdict == "not_found" and not coverage["assured"]:
            # Never a "nothing" over a period the bank may not have served. Calculated dates only.
            assured_from = date.fromisoformat(coverage["assured_from"])
            if end < assured_from:
                raise BankError("period_not_assured", _NEVER_ASSURED.format(assured_from=assured_from))
            # Over several accounts, only the last ASSURED_DAYS are sure to give a firm answer: a
            # narrower search reads other oldest operations, hence another assured date.
            floor = today - timedelta(days=ASSURED_DAYS)
            advised = floor if len(reads) > 1 and floor <= end else assured_from
            raise BankError("period_not_assured", _NOT_ASSURED.format(assured_from=advised))
        return {
            "verdict": result.verdict,
            "matches": [_match(e) for e in result.matches],
            "candidates": [_match(e) for e in result.candidates],
            "candidates_truncated": result.candidates_truncated,
            "accounts_searched": searched,
            "coverage": coverage,
        }
