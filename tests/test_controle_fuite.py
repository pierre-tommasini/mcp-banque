"""The leak check itself. Every value is fabricated here, never written whole in this file."""

import re

import pytest
from controle_fuite import (
    EMAIL_LABEL,
    HOME_LABEL,
    IBAN_LABEL,
    KEY_LABEL,
    NAME_HIDDEN,
    TOKEN_LABEL,
    find_leaks,
    main,
)

# Assembled at run time: the check reads this file too.
IBAN = "GB82" + "WEST" + "12345698765432"  # the standard's public example, valid check digits
KEY = "-----BEGIN " + "PRIVATE KEY-----\n" + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIB" + "\n"


def _leaks(tmp_path, text, name="note.txt", **options):
    (tmp_path / name).write_text(text, encoding="utf-8")
    return find_leaks(tmp_path, **options)


@pytest.mark.parametrize("text", [IBAN, "GB82 " + "WEST 1234 5698 7654 32", f"iban={IBAN.lower()};"])
def test_an_iban_with_valid_check_digits_is_a_leak(tmp_path, text):
    assert _leaks(tmp_path, text) == [("note.txt", IBAN_LABEL)]


@pytest.mark.parametrize("before", ["n12 ", "XX0012345678901234567890 ", "ab12 cd34 "])
def test_what_precedes_an_iban_does_not_hide_it(tmp_path, before):
    assert _leaks(tmp_path, before + IBAN) == [("note.txt", IBAN_LABEL)]


@pytest.mark.parametrize("gap", ["\u00a0", "\u202f", "\t", "-", "  ", ".", "_"])
def test_an_iban_is_seen_whatever_separates_its_groups(tmp_path, gap):
    text = gap.join(IBAN[i : i + 4] for i in range(0, len(IBAN), 4))
    assert _leaks(tmp_path, text) == [("note.txt", IBAN_LABEL)]


def test_an_iban_stuck_to_its_label_is_a_leak(tmp_path):
    assert _leaks(tmp_path, "IBAN" + IBAN) == [("note.txt", IBAN_LABEL)]


def test_a_token_after_a_hyphen_is_a_leak(tmp_path):
    text = "token-" + "eyJ" + "a" * 20 + "." + "eyJ" + "b" * 20 + "." + "c" * 20
    assert _leaks(tmp_path, text) == [("note.txt", TOKEN_LABEL)]


def test_an_address_in_the_name_of_an_image_is_a_leak(tmp_path):
    assert _leaks(tmp_path, "rien", name="zoe@" + "exemple.fr.png") == [(NAME_HIDDEN, EMAIL_LABEL)]


def test_an_address_on_the_copyright_line_is_a_leak(tmp_path):
    text = "Copyright (c) 2026 Zoe <zoe@" + "exemple.fr>\n"
    assert _leaks(tmp_path, text, name="LICENSE") == [("LICENSE", EMAIL_LABEL)]


def test_a_home_folder_with_an_accent_is_a_leak(tmp_path):
    assert _leaks(tmp_path, "C:" + "\\Users\\Élodie\\x") == [("note.txt", HOME_LABEL)]


def test_an_iban_in_a_file_name_is_a_leak(tmp_path):
    assert _leaks(tmp_path, "rien", name=f"releve_{IBAN}.txt") == [(NAME_HIDDEN, IBAN_LABEL)]


@pytest.mark.parametrize("name", ["logo@" + "2x.png", "src/" + "home/index.js", "app/" + "Users/list.tsx"])
def test_ordinary_file_names_are_not_leaks(tmp_path, name):
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    assert _leaks(tmp_path, "rien", name=name) == []


@pytest.mark.parametrize(
    "text",
    [
        KEY.replace("KEY-----", "KEY BLOCK-----").replace("BEGIN ", "BEGIN PGP "),
        "# " + KEY.replace("\n", "\n# "),
        KEY.replace("-----\n", "-----\\nProc-Type: 4,ENCRYPTED\\nDEK-Info: AES-256-CBC,00\\n\\n"),
        KEY.replace("-----\n", "-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-256-CBC,00\n\n"),
    ],
)
def test_other_forms_of_private_key_are_leaks(tmp_path, text):
    assert _leaks(tmp_path, text) == [("note.txt", KEY_LABEL)]


def test_a_fictitious_iban_is_not_a_leak(tmp_path):
    assert _leaks(tmp_path, "XX0012345678901234567890 and GB00" + "WEST12345698765432") == []


@pytest.mark.parametrize("text", [KEY, KEY.replace("\n", "\\n"), KEY.replace("PRIVATE", "RSA PRIVATE")])
def test_a_private_key_block_is_a_leak(tmp_path, text):
    assert _leaks(tmp_path, text) == [("note.txt", KEY_LABEL)]


def test_a_mere_key_header_is_not_a_leak(tmp_path):
    assert _leaks(tmp_path, "-----BEGIN " + "PRIVATE KEY-----\n{KEY}\n") == []


def test_a_file_name_is_searched_and_never_printed(tmp_path, capsys):
    patterns = ((("nom du propriétaire"), re.compile("zorglub", re.IGNORECASE)),)
    found = _leaks(tmp_path, "rien", name="notes-Zorglub.txt", patterns=patterns)
    assert found == [(NAME_HIDDEN, "nom du propriétaire")]


def test_the_command_reports_without_the_value(tmp_path, capsys):
    (tmp_path / "note.txt").write_text(IBAN, encoding="utf-8")
    assert main([str(tmp_path), "--generiques-seulement"]) == 1
    output = capsys.readouterr()
    assert IBAN not in output.out + output.err and IBAN_LABEL in output.err


OWNER = (("nom du propriétaire", re.compile("zorglub", re.IGNORECASE)),)


def test_the_copyright_line_of_the_licence_may_name_its_holder(tmp_path):
    text = "MIT License\n\nCopyright (c) 2026 Zorglub\n"
    assert _leaks(tmp_path, text, name="LICENSE", patterns=OWNER) == []
    assert _leaks(tmp_path, text + "Zorglub\n", name="LICENSE", patterns=OWNER) == [("LICENSE", OWNER[0][0])]
    (tmp_path / "LICENSE").unlink()
    assert _leaks(tmp_path, text, name="note.txt", patterns=OWNER) == [("note.txt", OWNER[0][0])]


def test_a_signed_token_is_a_leak(tmp_path):
    token = ".".join(["eyJ" + "hbGciOiJSUzI1NiJ9", "eyJ" + "pc3MiOiJleGVtcGxlIn0", "c2lnbmF0dXJlLWZpY3RpdmU"])
    assert _leaks(tmp_path, token) == [("note.txt", TOKEN_LABEL)]
