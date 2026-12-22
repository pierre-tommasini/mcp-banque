"""Search for an expected transfer: pure logic, no network, no disk, no clock."""

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from mcp_banque.domain import Transaction
from mcp_banque.errors import BankError

MAX_CANDIDATES = 20

_DIRECTIONS = {"received": "credit", "sent": "debit"}


_SETTLED = ("booked", "pending")
# Letters that Unicode does not decompose, written as banks write them in plain capitals.
_LETTERS = str.maketrans({"œ": "oe", "æ": "ae", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th"})


def _folded(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.casefold().translate(_LETTERS)


def normalize(text: str) -> str:
    """Fold case, accents, ligatures, punctuation and whitespace runs, for containment tests only."""
    return " ".join("".join(c if c.isalnum() else " " for c in _folded(text)).split())


@dataclass(frozen=True)
class _Text:
    """A text in the forms compared, computed once."""

    plain: str  # punctuation read as a space
    tight: str  # punctuation removed
    glued: str  # spaces removed as well

    @classmethod
    def of(cls, text: str) -> "_Text":
        plain = normalize(text)
        tight = " ".join("".join(c for c in _folded(text) if c.isalnum() or c.isspace()).split())
        return cls(plain, tight, plain.replace(" ", ""))


def _long_enough(fragment: _Text) -> bool:
    """Whether dropping the spaces of the bank's text is worth it for this fragment.

    A reference or a long word may be served in groups ("RF18 5390", "L OREAL"); a short word
    would be found across any two words: "ana" does not match "Jean Arnaud".
    """
    if " " in fragment.plain:
        return True
    return len(fragment.glued) >= (4 if any(c.isdigit() for c in fragment.glued) else 5)


def _holds(texts: list[_Text], fragment: _Text, joined: str = "") -> Literal["plain", "glued"] | None:
    """How the texts hold the fragment, if they do.

    "plain": as written, save the typography. "glued": only once an apostrophe, a hyphen or a
    space is dropped, as some banks do; this may also bring two different numbers together
    ("1-12" and "112"), so it never gives "found" by itself. `joined` is the lines put end to
    end: a word the bank cut there, or two words that only look like one.
    """
    if any(fragment.plain in text.plain for text in texts):
        return "plain"
    loose = _long_enough(fragment)
    if fragment.plain in joined or any(
        fragment.tight in text.tight or (loose and fragment.glued in text.glued) for text in texts
    ):
        return "glued"
    return None


def _invalid(message: str) -> BankError:
    return BankError("invalid_request", message)


@dataclass(frozen=True)
class Criteria:
    amount: Decimal | None
    tolerance: Decimal
    counterparty: str | None
    remittance: str | None
    direction: Literal["received", "sent"]
    currency: str | None = None  # qualifies the amount; None: any currency

    def __post_init__(self) -> None:
        if self.direction not in _DIRECTIONS:
            raise _invalid("direction must be 'received' or 'sent'.")
        if self.amount is None and self.counterparty is None and self.remittance is None:
            raise _invalid("Give at least one of amount, counterparty or remittance.")
        if self.amount is not None and self.amount < 0:
            raise _invalid("amount must not be negative.")
        if self.currency is not None and self.amount is None:
            raise _invalid("currency qualifies amount: give both.")
        if self.tolerance < 0:
            raise _invalid("amount_tolerance must not be negative.")
        if self.counterparty is not None and not normalize(self.counterparty):
            raise _invalid("counterparty must contain some text.")
        if self.remittance is not None and not normalize(self.remittance):
            raise _invalid("remittance must contain some text.")


@dataclass(frozen=True)
class Evaluation:
    account_id: str
    transaction: Transaction
    amount: bool | None  # None: criterion not given
    counterparty: bool | None
    counterparty_found_in: Literal["name", "remittance"] | None
    remittance: bool | None
    amount_difference: Decimal | None  # transaction amount minus expected amount
    satisfied: int
    full: bool
    outside_period: bool = False  # dated outside the period asked for: the bank ignored the dates
    undated: bool = False  # no date at all, on a search bounded by a period
    approximate_text: bool = False  # a text criterion holds only once separators are dropped

    @property
    def conclusive(self) -> bool:
        """Whether this full match may carry the verdict "found" by itself."""
        doubtful = self.outside_period or self.undated or self.approximate_text
        return self.transaction.status in _SETTLED and not doubtful


@dataclass(frozen=True)
class SearchResult:
    verdict: Literal["found", "candidates", "not_found"]
    matches: tuple[Evaluation, ...]  # satisfy every given criterion
    candidates: tuple[Evaluation, ...]  # satisfy some of them
    candidates_truncated: bool = False  # more than MAX_CANDIDATES satisfied some of them


def _remittance_texts(t: Transaction) -> tuple[list[_Text], str]:
    """The remittance lines, alone and joined with a space; then the lines joined with nothing.

    A bank cuts the remittance text into fixed-width lines, so a fragment may straddle a
    line break, between two words or inside one. Joining only adds texts to search: it can
    turn a "nothing" into a match, never the reverse.
    """
    lines = [line.strip() for line in t.remittance]
    if len(lines) < 2:
        return [_Text.of(line) for line in lines], ""
    return [_Text.of(text) for text in (*lines, " ".join(lines))], normalize("".join(lines))


def _outside(t: Transaction, period: tuple[date, date] | None, until_now: bool) -> bool:
    """Whether the operation's date falls outside the period.

    In a period that ends today, a pending operation may carry a coming date: it is known now.
    """
    if period is None or t.date is None or (until_now and t.status == "pending" and t.date > period[1]):
        return False
    return not period[0] <= t.date <= period[1]


def _evaluate(
    account_id: str,
    t: Transaction,
    criteria: Criteria,
    fragments: tuple[_Text | None, _Text | None],
    period: tuple[date, date] | None,
    until_now: bool,
) -> Evaluation:
    counterparty, remittance = fragments
    texts, joined = _remittance_texts(t) if counterparty or remittance else ([], "")
    ways: list[str | None] = []
    results: list[bool] = []

    amount_ok: bool | None = None
    difference: Decimal | None = None
    if criteria.amount is not None:
        difference = t.amount - criteria.amount
        amount_ok = abs(difference) <= criteria.tolerance and (
            criteria.currency is None or criteria.currency.upper() == t.currency.upper()
        )
        results.append(amount_ok)

    counterparty_ok: bool | None = None
    found_in: Literal["name", "remittance"] | None = None
    if counterparty is not None:
        in_name = _holds([_Text.of(t.counterparty_name)], counterparty) if t.counterparty_name else None
        in_lines = _holds(texts, counterparty, joined)
        if in_name == "plain" or (in_name is not None and in_lines != "plain"):
            found_in = "name"
        elif in_lines is not None:
            found_in = "remittance"
        ways.append(in_name if found_in == "name" else in_lines)
        counterparty_ok = found_in is not None
        results.append(counterparty_ok)

    remittance_ok: bool | None = None
    if remittance is not None:
        references = [_Text.of(r) for r in (t.reference, t.reference_number) if r is not None]
        way = _holds([*texts, *references], remittance, joined)
        remittance_ok = way is not None
        ways.append(way)
        results.append(remittance_ok)

    satisfied = sum(results)
    return Evaluation(
        account_id=account_id,
        transaction=t,
        amount=amount_ok,
        counterparty=counterparty_ok,
        counterparty_found_in=found_in,
        remittance=remittance_ok,
        amount_difference=difference,
        satisfied=satisfied,
        full=satisfied == len(results),
        outside_period=_outside(t, period, until_now),
        undated=period is not None and t.date is None,
        approximate_text="glued" in ways,
    )


def _recency_key(e: Evaluation) -> tuple[int, int]:
    """Most recent first, a transaction without date last."""
    d = e.transaction.date
    return (1, 0) if d is None else (0, -d.toordinal())


def search(
    transactions: Iterable[tuple[str, Transaction]],
    criteria: Criteria,
    complete: bool,
    period: tuple[date, date] | None = None,
    *,
    until_now: bool = False,
) -> SearchResult:
    """Give the verdict. "found" needs one full match, booked or pending, inside `period`.

    A doubtful full match (rejected, undated, dated outside the period because the bank
    ignored the dates, or matching a text only once glued) is shown, and only ever gives
    "candidates". Nothing that meets a criterion is ever left out of the verdict.
    `until_now`: the period ends today.
    """
    fragments = (
        None if criteria.counterparty is None else _Text.of(criteria.counterparty),
        None if criteria.remittance is None else _Text.of(criteria.remittance),
    )
    wanted = _DIRECTIONS[criteria.direction]
    evaluations = [
        _evaluate(account_id, t, criteria, fragments, period, until_now)
        for account_id, t in transactions
        if t.direction == wanted
    ]
    matches = sorted((e for e in evaluations if e.full), key=_recency_key)
    partials = sorted(
        (e for e in evaluations if not e.full and e.satisfied > 0),
        key=lambda e: (-e.satisfied, *_recency_key(e)),
    )
    truncated = len(partials) > MAX_CANDIDATES
    partials = partials[:MAX_CANDIDATES]

    if len(matches) == 1 and matches[0].conclusive:
        verdict: Literal["found", "candidates", "not_found"] = "found"
    elif matches or partials:
        verdict = "candidates"
    elif complete:
        verdict = "not_found"
    else:
        raise BankError(
            "incomplete_search",
            "Nothing matched, but the period was not fully read (page cap reached, or operations "
            "set aside): 'not found' cannot be asserted.",
        )
    return SearchResult(verdict, tuple(matches), tuple(partials), truncated)
