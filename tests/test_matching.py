"""Tests of the expected-transfer search: pure logic, no network, no disk."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from mcp_banque.domain import Transaction
from mcp_banque.errors import BankError
from mcp_banque.matching import MAX_CANDIDATES, Criteria, normalize, search

ACCOUNT = "11111111-1111-1111-1111-111111111111"


def tx(
    amount="850.00",
    *,
    direction="credit",
    name="Societe Exemple SARL",
    remittance=(),
    reference=None,
    booking=date(2026, 11, 20),
    status="booked",
):
    return Transaction(
        booking_date=booking,
        value_date=None,
        transaction_date=None,
        amount=Decimal(amount),
        currency="EUR",
        direction=direction,
        status=status,
        counterparty_name=name,
        counterparty_account=None,
        remittance=tuple(remittance),
        reference=reference,
    )


def crit(
    amount=None,
    tolerance="0",
    counterparty=None,
    remittance=None,
    direction="received",
):
    return Criteria(
        amount=None if amount is None else Decimal(amount),
        tolerance=Decimal(tolerance),
        counterparty=counterparty,
        remittance=remittance,
        direction=direction,
    )


def run(transactions, criteria, complete=True):
    return search([(ACCOUNT, t) for t in transactions], criteria, complete)


@pytest.mark.parametrize(
    "raw, expected",
    [("Société  Exemple\tSARL", "societe exemple sarl"), ("ÉTÉ", "ete")],
)
def test_normalize(raw, expected):
    assert normalize(raw) == expected


def test_criteria_require_at_least_one():
    with pytest.raises(BankError) as info:
        crit()
    assert info.value.code == "invalid_request"


@pytest.mark.parametrize(
    "kwargs, argument",
    [
        ({"counterparty": " \t "}, "counterparty"),
        ({"remittance": ""}, "remittance"),
        ({"amount": "850", "tolerance": "-1"}, "tolerance"),
        ({"amount": "-850"}, "amount"),
        ({"amount": "850", "direction": "both"}, "direction"),
    ],
)
def test_invalid_criteria_are_refused_without_echoing_values(kwargs, argument):
    with pytest.raises(BankError) as info:
        crit(**kwargs)
    assert info.value.code == "invalid_request"
    assert argument in info.value.message


def test_single_full_match_is_found():
    result = run([tx("850.00"), tx("12.00")], crit(amount="850"))
    assert result.verdict == "found"
    assert len(result.matches) == 1
    assert result.matches[0].full is True
    assert result.matches[0].satisfied == 1


def test_several_full_matches_are_candidates():
    result = run([tx("850.00"), tx("850.00", booking=date(2026, 11, 21))], crit(amount="850"))
    assert result.verdict == "candidates"
    assert len(result.matches) == 2
    assert result.matches[0].transaction.booking_date == date(2026, 11, 21)


def test_partial_only_is_candidates():
    result = run(
        [tx("850.00", name="Autre Nom")],
        crit(amount="850", counterparty="exemple"),
    )
    assert result.verdict == "candidates"
    assert result.matches == ()
    assert len(result.candidates) == 1
    assert result.candidates[0].amount is True
    assert result.candidates[0].counterparty is False
    assert result.candidates[0].full is False
    assert result.candidates[0].satisfied == 1


def test_nothing_is_not_found_when_complete():
    result = run([tx("12.00", name="Autre")], crit(amount="850"), complete=True)
    assert result.verdict == "not_found"
    assert result.matches == ()
    assert result.candidates == ()


def test_nothing_when_incomplete_raises_incomplete_search():
    with pytest.raises(BankError) as info:
        run([tx("12.00")], crit(amount="850"), complete=False)
    assert info.value.code == "incomplete_search"
    assert info.value.message == (
        "Nothing matched, but the period was not fully read (page cap reached, or operations set aside): "
        "'not found' cannot be asserted."
    )
    with pytest.raises(BankError):
        run([], crit(amount="850"), complete=False)


def test_empty_input_is_not_found_when_complete():
    assert run([], crit(amount="850")).verdict == "not_found"


def test_partial_when_incomplete_is_candidates_never_not_found():
    result = run(
        [tx("850.00", name="Autre Nom")],
        crit(amount="850", counterparty="exemple"),
        complete=False,
    )
    assert result.verdict == "candidates"


def test_found_when_incomplete_stays_found():
    result = run([tx("850.00")], crit(amount="850"), complete=False)
    assert result.verdict == "found"


def test_found_keeps_partials_as_candidates():
    result = run(
        [
            tx("850.00", name="Societe Exemple SARL"),
            tx("850.00", name="Autre Nom"),
        ],
        crit(amount="850", counterparty="exemple"),
    )
    assert result.verdict == "found"
    assert len(result.matches) == 1
    assert len(result.candidates) == 1
    assert result.candidates[0].counterparty is False


def test_direction_received_ignores_debits():
    result = run([tx("850.00", direction="debit")], crit(amount="850", direction="received"))
    assert result.verdict == "not_found"


def test_direction_sent_ignores_credits():
    credit = tx("850.00", direction="credit")
    debit = tx("850.00", direction="debit")
    result = run([credit, debit], crit(amount="850", direction="sent"))
    assert result.verdict == "found"
    assert result.matches[0].transaction.direction == "debit"


def test_amount_tolerance():
    criteria = crit(amount="850.00", tolerance="5")
    assert run([tx("847.50")], criteria).verdict == "found"
    assert run([tx("855.00")], criteria).verdict == "found"
    assert run([tx("844.99")], criteria).verdict == "not_found"
    assert run([tx("855.01")], criteria).verdict == "not_found"


def test_amount_difference_is_signed():
    result = run([tx("847.50")], crit(amount="850.00", tolerance="5"))
    assert result.matches[0].amount_difference == Decimal("-2.50")


def test_amount_difference_filled_when_amount_not_satisfied():
    result = run(
        [tx("900.00", name="Societe Exemple SARL")],
        crit(amount="850.00", counterparty="exemple"),
    )
    assert result.candidates[0].amount is False
    assert result.candidates[0].amount_difference == Decimal("50.00")


def test_amount_difference_none_without_amount():
    result = run([tx()], crit(counterparty="exemple"))
    assert result.matches[0].amount_difference is None
    assert result.matches[0].amount is None


def test_counterparty_found_in_name_then_remittance():
    in_name = run([tx(name="DUPONT ET FILS")], crit(counterparty="dupont"))
    assert in_name.matches[0].counterparty is True
    assert in_name.matches[0].counterparty_found_in == "name"

    in_remittance = run(
        [tx(name="Autre", remittance=["Virement DUPONT ET FILS"])],
        crit(counterparty="dupont"),
    )
    assert in_remittance.matches[0].counterparty is True
    assert in_remittance.matches[0].counterparty_found_in == "remittance"

    both = run(
        [tx(name="Dupont", remittance=["facture dupont"])],
        crit(counterparty="dupont"),
    )
    assert both.matches[0].counterparty_found_in == "name"


def test_counterparty_ignores_case_accents_and_repeated_spaces():
    result = run([tx(name="Société   EXEMPLE")], crit(counterparty="societe exemple"))
    assert result.verdict == "found"


def test_counterparty_found_in_is_none_when_not_given_or_not_found():
    assert run([tx()], crit(amount="850")).matches[0].counterparty_found_in is None
    result = run([tx(name="Autre")], crit(amount="850", counterparty="zzz"))
    assert result.candidates[0].counterparty_found_in is None


def test_remittance_matches_reference_too():
    by_reference = run([tx(reference="FACT-2026-11")], crit(remittance="fact-2026"))
    assert by_reference.verdict == "found"
    by_line = run([tx(remittance=["Loyer novembre"])], crit(remittance="LOYER"))
    assert by_line.verdict == "found"
    assert run([tx(remittance=["Loyer"])], crit(remittance="autre")).verdict == "not_found"


def test_remittance_does_not_look_at_counterparty_name():
    assert run([tx(name="Loyer SARL")], crit(remittance="loyer")).verdict == "not_found"


def test_no_fuzzy_matching():
    assert run([tx(name="Dupond")], crit(counterparty="dupont")).verdict == "not_found"


def test_pending_transactions_are_included():
    result = run([tx(status="pending")], crit(amount="850"))
    assert result.verdict == "found"
    assert result.matches[0].transaction.status == "pending"


def test_evaluation_carries_account_id():
    result = run([tx()], crit(amount="850"))
    assert result.matches[0].account_id == ACCOUNT


def test_candidates_sorted_by_satisfied_then_date_desc_and_capped():
    criteria = crit(amount="850", counterparty="exemple", remittance="loyer")
    partials = [
        tx("850.00", name="Autre", booking=date(2026, 10, day)) for day in range(1, 26)
    ]
    two_criteria = tx(
        "850.00", name="Societe Exemple", booking=date(2026, 1, 1)
    )
    undated = tx("850.00", name="Autre", booking=None)
    result = run([*partials, undated, two_criteria], criteria)
    assert result.verdict == "candidates"
    assert result.matches == ()
    assert len(result.candidates) == MAX_CANDIDATES == 20
    assert result.candidates[0].satisfied == 2
    assert result.candidates[1].transaction.booking_date == date(2026, 10, 25)
    dates = [e.transaction.date for e in result.candidates[1:]]
    assert dates == sorted(dates, reverse=True)


def test_undated_transaction_comes_last():
    criteria = crit(amount="850", counterparty="exemple")
    undated = tx("850.00", name="Autre", booking=None)
    dated = tx("850.00", name="Autre", booking=date(2020, 1, 1))
    result = run([undated, dated], criteria)
    assert [e.transaction.date for e in result.candidates] == [date(2020, 1, 1), None]


def test_matches_sorted_most_recent_first_undated_last():
    undated = tx("850.00", booking=None)
    old = tx("850.00", booking=date(2026, 1, 1))
    new = tx("850.00", booking=date(2026, 6, 1))
    result = run([undated, old, new], crit(amount="850"))
    assert [e.transaction.date for e in result.matches] == [
        date(2026, 6, 1),
        date(2026, 1, 1),
        None,
    ]


# A bank cuts the remittance text into fixed-width lines: a fragment may straddle a line break.


def test_remittance_fragment_across_a_line_break_matches():
    t = tx(name=None, remittance=("REMBOURSEMENT DUPONT ET", "FILS"))
    result = run([t], crit(remittance="dupont et fils"))
    assert result.verdict == "found"
    assert result.matches[0].remittance is True


def test_remittance_word_cut_by_a_line_break_matches():
    t = tx(name=None, remittance=("REMBOURSEMENT DUP", "ONT ET FILS"))
    result = run([t], crit(remittance="dupont"))
    assert result.verdict == "candidates" and result.matches


def test_counterparty_fragment_across_a_line_break_is_found_in_remittance():
    t = tx(name=None, remittance=("VIR DE SOCIETE", "EXEMPLE SARL"))
    result = run([t], crit(counterparty="société exemple"))
    assert result.verdict == "found"
    assert result.matches[0].counterparty_found_in == "remittance"


def test_counterparty_word_cut_by_a_line_break_is_found_in_remittance():
    t = tx(name=None, remittance=("VIR DE SOCIETE EXEM", "PLE SARL"))
    result = run([t], crit(counterparty="exemple"))
    assert result.verdict == "candidates"
    assert result.matches[0].counterparty_found_in == "remittance"


def test_joined_lines_do_not_invent_a_match():
    t = tx(name=None, remittance=("REMBOURSEMENT DUPONT ET", "FILS"))
    assert run([t], crit(remittance="dupont fils")).verdict == "not_found"


def test_join_without_space_can_match_two_neighbouring_line_ends():
    # It adds a match to look at: never a "nothing", and never a "found" either.
    t = tx(name=None, remittance=("CARTE 12", "34 VILLE"))
    assert run([t], crit(remittance="1234")).verdict == "candidates"


@pytest.mark.parametrize("lines", [(), ("LOYER NOVEMBRE",)])
def test_no_or_one_remittance_line_behaves_as_a_single_text(lines):
    t = tx(name=None, remittance=lines)
    expected = "found" if lines else "not_found"
    assert run([t], crit(remittance="loyer novembre")).verdict == expected
    assert run([t], crit(remittance="acompte")).verdict == "not_found"


# Banks write a name in plain capitals; the user types it as it is spelled.


@pytest.mark.parametrize(
    ("typed", "served"),
    [
        ("L’Orée", "L'OREE DU BOIS"),
        ("L'Orée", "L OREE DU BOIS"),
        ("Jean-Marc", "M JEAN MARC EXEMPLE"),
        ("Jean Marc", "M JEAN-MARC EXEMPLE"),
        ("Cœur", "AU COEUR EXEMPLE"),
        ("Lærke", "LAERKE EXEMPLE"),
        ("Strauß", "STRAUSS EXEMPLE"),
    ],
)
def test_typography_never_hides_a_transfer(typed, served):
    assert run([tx(name=served)], crit(counterparty=typed)).verdict == "found"
    assert run([tx(name=None, remittance=[served])], crit(remittance=typed)).verdict == "found"


@pytest.mark.parametrize(
    ("typed", "served"),
    [
        ("L’Orée", "LOREE DU BOIS"),
        ("LOREE", "L'OREE DU BOIS"),
        ("FAC 2026-0123", "FAC20260123"),
        ("FAC20260123", "FAC-2026-0123"),
        ("FACTURE 1-12", "FACTURE 112"),
        ("12/11", "REF 412118"),
        ("de Valo", "CREDEVALOR"),
        ("RF18539007547034", "RF18 5390 0754 7034"),
        ("1234", "FACTURE 12 34"),
        ("LOREAL", "L OREAL"),
    ],
)
def test_a_text_that_matches_only_once_glued_is_a_candidate(typed, served):
    """Never hidden, never "found" either: gluing may bring two different numbers together."""
    result = run([tx(name=None, remittance=[served])], crit(remittance=typed))
    assert result.verdict == "candidates" and result.matches[0].approximate_text is True


def test_a_plain_word_does_not_match_across_two_words():
    # Joining words is allowed only when the fragment itself was written with a separator.
    assert run([tx(name="JEAN ARNAUD")], crit(counterparty="ana")).verdict == "not_found"


def test_a_criterion_of_punctuation_only_is_refused():
    with pytest.raises(BankError) as info:
        crit(counterparty="-'")
    assert info.value.code == "invalid_request"


@pytest.mark.parametrize("status", ["RJCT", "CNCL", "SCHD", "OTHR"])
def test_a_transfer_neither_booked_nor_pending_is_never_found(status):
    result = run([tx(status=status)], crit(amount="850"))
    assert result.verdict == "candidates"
    assert result.matches[0].transaction.status == status


def test_the_cap_on_candidates_is_told():
    criteria = crit(amount="1", counterparty="exemple")
    assert run([tx() for _ in range(MAX_CANDIDATES)], criteria).candidates_truncated is False
    assert run([tx() for _ in range(MAX_CANDIDATES + 1)], criteria).candidates_truncated is True


def test_a_fragment_across_lines_joined_both_ways_is_found():
    t = tx(name=None, remittance=("FACTURE NUM", "ERO 12", "AOUT"))
    assert run([t], crit(remittance="numéro 12 août")).verdict == "candidates"


@pytest.mark.parametrize(
    ("typed", "lines"),
    [("1234", ("FACTURE 12", "34 EUROS")), ("ana", ("LOYER A", "NADEGE")), ("EDF", ("PRLV E", "DF"))],
)
def test_a_fragment_that_needs_two_lines_glued_is_a_candidate(typed, lines):
    """The bank may have cut a word there, or these are two words: only a reader can tell."""
    result = run([tx(name=None, remittance=lines)], crit(remittance=typed))
    assert result.verdict == "candidates" and result.matches[0].approximate_text is True


def test_the_payment_reference_is_searched_beside_the_entry_reference():
    t = replace(tx(reference="E1"), reference_number="RF18539007547034")
    assert run([t], crit(remittance="rf18539007547034")).verdict == "found"
    assert run([t], crit(remittance="E1")).verdict == "found"


def test_a_currency_qualifies_the_amount():
    yen = replace(tx("850"), currency="JPY")
    assert run([yen], replace(crit(amount="850"), currency="EUR")).verdict == "not_found"
    assert run([yen], replace(crit(amount="850"), currency="JPY")).verdict == "found"


def test_a_currency_without_an_amount_is_refused():
    with pytest.raises(BankError) as info:
        replace(crit(counterparty="exemple"), currency="EUR")
    assert info.value.code == "invalid_request"


PERIOD = (date(2026, 11, 1), date(2026, 11, 30))


@pytest.mark.parametrize("booking", [date(2026, 10, 31), date(2026, 12, 1)])
def test_a_full_match_booked_outside_the_period_is_never_found(booking):
    result = search([(ACCOUNT, tx(booking=booking))], crit(amount="850"), True, PERIOD)
    assert result.verdict == "candidates" and result.matches[0].outside_period is True


def test_a_partial_match_outside_the_period_is_shown_and_flagged():
    criteria = crit(amount="850", counterparty="zzz")
    result = search([(ACCOUNT, tx(booking=date(2026, 12, 1)))], criteria, True, PERIOD)
    assert result.verdict == "candidates" and result.candidates[0].outside_period is True


def test_a_value_date_outside_the_period_is_outside_too():
    t = replace(tx(booking=None), value_date=date(2026, 6, 1))
    result = search([(ACCOUNT, t)], crit(amount="850"), True, PERIOD)
    assert result.verdict == "candidates" and result.matches[0].outside_period is True


def test_a_match_without_any_date_is_not_found_in_the_period():
    assert search([(ACCOUNT, tx(booking=None))], crit(amount="850"), True, PERIOD).verdict == "candidates"


def test_a_pending_transfer_dated_after_today_is_in_a_period_that_ends_today():
    t = tx(status="pending", booking=date(2026, 12, 1))
    assert search([(ACCOUNT, t)], crit(amount="850"), True, PERIOD, until_now=True).verdict == "found"
    assert search([(ACCOUNT, t)], crit(amount="850"), True, PERIOD).verdict == "candidates"


def test_the_currency_of_the_bank_is_compared_in_any_case():
    lower = replace(tx(), currency="eur")
    assert run([lower], replace(crit(amount="850"), currency="EUR")).verdict == "found"


@pytest.mark.parametrize("booking", [date(2026, 11, 1), date(2026, 11, 30)])
def test_a_match_in_the_period_is_found(booking):
    result = search([(ACCOUNT, tx(booking=booking))], crit(amount="850"), True, PERIOD)
    assert result.verdict == "found" and result.matches[0].outside_period is False
