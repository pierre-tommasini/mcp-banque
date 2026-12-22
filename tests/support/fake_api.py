"""A fake Enable Banking API: a recording transport and a fictitious data set.

Shared by the adapter, server and protocol tests. Responses have the documented shapes of
the API; every value is invented. Tests change the behaviour by setting
attributes (`environment`, `active`, `fail_with`, `page_size`, `leading_empty_pages`) or by
editing the per-instance data (`accounts`, `balances`, `transactions`); nothing is shared
between two instances. `OLD_PURCHASE` is an operation the default data set does not serve.
"""

import copy
from typing import Any

import httpx2

SESSION_ID = "99999999-9999-4999-8999-999999999999"
ACCOUNT_A = "11111111-1111-4111-8111-111111111111"  # CACC, EUR, iban XX0012345678901234567890
ACCOUNT_B = "22222222-2222-4222-8222-222222222222"  # SVGS, EUR, iban XX0098765432109876543210
VALID_UNTIL = "2027-01-01T00:00:00+00:00"
APPLICATION_KID = "33333333-3333-4333-8333-333333333333"


def _operation(
    indicator: str,
    amount: str,
    status: str = "BOOK",
    *,
    booking_date: str | None = None,
    value_date: str | None = None,
    debtor: str | None = None,
    debtor_iban: str | None = None,
    creditor: str | None = None,
    remittance: list[str] | None = None,
    entry_reference: str | None = None,
) -> dict[str, Any]:
    """One operation as the API serves it: mandatory fields, plus the optional ones given."""
    operation: dict[str, Any] = {
        "transaction_amount": {"currency": "EUR", "amount": amount},
        "credit_debit_indicator": indicator,
        "status": status,
        "remittance_information": remittance or [],
    }
    if booking_date is not None:
        operation["booking_date"] = booking_date
    if value_date is not None:
        operation["value_date"] = value_date
    if debtor is not None:
        operation["debtor"] = {"name": debtor}
    if debtor_iban is not None:
        operation["debtor_account"] = {"iban": debtor_iban}
    if creditor is not None:
        operation["creditor"] = {"name": creditor}
    if entry_reference is not None:
        operation["entry_reference"] = entry_reference
    return operation


RENT = _operation(
    "CRDT",
    "850.00",
    booking_date="2026-11-05",
    debtor="Société Exemple SARL",
    debtor_iban="XX0055555555555555554321",
    remittance=["LOYER NOVEMBRE"],
    entry_reference="REF-0001",
)
REFUND = _operation("CRDT", "42.50", booking_date="2026-11-12", remittance=["REMBOURSEMENT DUPONT ET FILS"])
PENDING = _operation(
    "CRDT", "850.00", "PDNG", value_date="2026-11-28", debtor="Autre Payeur", remittance=["ACOMPTE"]
)
NODATE = _operation("DBIT", "5.00")
PURCHASES = [
    _operation(
        "DBIT",
        f"{9 + n}.00",
        booking_date=f"2026-11-{n:02d}",
        creditor=f"Commerce Exemple {n:02d}",
        remittance=[f"CARTE {n:02d}"],
        entry_reference=f"REF-1{n:02d}",
    )
    for n in range(1, 21)
]
SAVINGS = _operation(
    "CRDT",
    "100.00",
    booking_date="2026-11-10",
    debtor="Société Exemple SARL",
    remittance=["VIREMENT EPARGNE"],
)
# Not served by default: a test adds it to an account to show a bank serving an older history.
OLD_PURCHASE = _operation(
    "DBIT",
    "7.00",
    booking_date="2026-06-01",
    creditor="Commerce Exemple Ancien",
    remittance=["CARTE ANCIENNE"],
    entry_reference="REF-0600",
)


def _date_of(operation: dict[str, Any]) -> str:
    return operation.get("booking_date") or operation.get("value_date") or "9999-12-31"


# Served in date order, the undated operation last: 24 operations, pages of 10, 10 and 4.
OPERATIONS_A = sorted([*PURCHASES, RENT, REFUND, PENDING, NODATE], key=_date_of)
OPERATIONS_B = [SAVINGS]

ACCOUNTS = {
    ACCOUNT_A: {
        "account_id": {"iban": "XX0012345678901234567890"},
        "name": "Titulaire Fictif",
        "currency": "EUR",
        "cash_account_type": "CACC",
        "uid": ACCOUNT_A,
        "identification_hash": "fictitious-identification-hash-a",
    },
    ACCOUNT_B: {
        "account_id": {"iban": "XX0098765432109876543210"},
        "name": "Titulaire Fictif",
        "currency": "EUR",
        "cash_account_type": "SVGS",
        "uid": ACCOUNT_B,
        "identification_hash": "fictitious-identification-hash-b",
    },
}

BALANCES = {
    ACCOUNT_A: [
        {
            "name": "Closing booked",
            "balance_amount": {"currency": "EUR", "amount": "1234.56"},
            "balance_type": "CLBD",
            "reference_date": "2026-11-30",
        },
        {
            "name": "Interim available",
            "balance_amount": {"currency": "EUR", "amount": "1200.00"},
            "balance_type": "ITAV",
        },
    ],
    ACCOUNT_B: [
        {
            "name": "Closing booked",
            "balance_amount": {"currency": "EUR", "amount": "100.00"},
            "balance_type": "CLBD",
            "reference_date": "2026-11-30",
        },
    ],
}


def _error(status: int, api_code: str) -> httpx2.Response:
    return httpx2.Response(
        status,
        json={"message": "Fictitious error", "code": status, "error": api_code, "detail": None},
    )


class FakeApi:
    """The aggregator API, faked: answers the five readable paths, records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.environment: str = "SANDBOX"
        self.active: bool = True
        self.fail_with: tuple[int, dict] | None = None
        self.page_size: int = 10
        self.leading_empty_pages: int = 0  # empty pages carrying a key, served before the data
        self.session_status: str = "AUTHORIZED"
        self.valid_until: str | None = VALID_UNTIL
        self.accounts: dict[str, dict[str, Any]] = copy.deepcopy(ACCOUNTS)
        self.balances: dict[str, list[dict[str, Any]]] = copy.deepcopy(BALANCES)
        self.transactions: dict[str, list[dict[str, Any]]] = {
            ACCOUNT_A: copy.deepcopy(OPERATIONS_A),
            ACCOUNT_B: copy.deepcopy(OPERATIONS_B),
        }

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handler)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.fail_with is not None:
            status, body = self.fail_with
            return httpx2.Response(status, json=body)
        parts = request.url.path.strip("/").split("/")
        if parts == ["application"]:
            return httpx2.Response(200, json=self._application())
        if len(parts) == 2 and parts[0] == "sessions":
            if parts[1] != SESSION_ID:
                return _error(404, "SESSION_DOES_NOT_EXIST")
            return httpx2.Response(200, json=self._session())
        if len(parts) == 3 and parts[0] == "accounts":
            uid, what = parts[1], parts[2]
            if uid not in self.accounts:
                return _error(404, "ACCOUNT_DOES_NOT_EXIST")
            if what == "details":
                return httpx2.Response(200, json=self.accounts[uid])
            if what == "balances":
                return httpx2.Response(200, json={"balances": self.balances.get(uid, [])})
            if what == "transactions":
                return httpx2.Response(200, json=self._page(uid, request.url.params))
        return _error(404, "NOT_FOUND")

    def _application(self) -> dict[str, Any]:
        return {
            "name": "Application Exemple",
            "kid": APPLICATION_KID,
            "environment": self.environment,
            "redirect_urls": ["https://example.org/callback"],
            "active": self.active,
            "countries": ["FI"],
            "services": ["AIS"],
        }

    def _session(self) -> dict[str, Any]:
        return {
            "status": self.session_status,
            "access": {"valid_until": self.valid_until},
            "accounts": list(self.accounts),
            "accounts_data": [
                {"uid": uid, "identification_hash": account["identification_hash"]}
                for uid, account in self.accounts.items()
            ],
        }

    def _page(self, uid: str, params: Any) -> dict[str, Any]:
        """One page of operations. No filtering by date; `transaction_status` is honoured."""
        operations = self.transactions.get(uid, [])
        status = params.get("transaction_status")
        if status is not None:
            operations = [op for op in operations if op.get("status") == status]
        pages: list[list[dict[str, Any]]] = [[] for _ in range(self.leading_empty_pages)]
        pages += [
            operations[start : start + self.page_size] for start in range(0, len(operations), self.page_size)
        ]
        if not pages:
            pages = [[]]
        key = params.get("continuation_key")
        index = int(key.removeprefix("page-")) if key else 0
        following = f"page-{index + 1}" if index + 1 < len(pages) else None
        return {"transactions": pages[index], "continuation_key": following}
