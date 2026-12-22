"""Errors with stable, machine-readable codes."""

CODES = frozenset(
    {
        "config_incomplete",
        "session_missing",
        "session_expired",
        "not_sandbox",
        "application_inactive",
        "period_unavailable",
        "rate_limited",
        "bank_error",
        "unknown_account",
        "psu_header_required",
        "aggregator_error",
        "network_error",
        "invalid_request",
        "incomplete_search",
        "period_not_assured",
        "statement_refused",
        "statement_unreadable",
        "profile_refused",
        "production_refused_here",
        "environment_mismatch",
        "internal_error",
    }
)


class BankError(Exception):
    """An error carrying a stable code from CODES and a human-readable message."""

    def __init__(self, code: str, message: str) -> None:
        if code not in CODES:
            raise ValueError(f"unknown error code: {code!r}")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
