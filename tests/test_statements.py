"""read_statement: bounded folder, synchronised-folder refusal, text and tables."""

import re
import sys
from pathlib import Path

import pytest

from mcp_banque import statements
from mcp_banque.errors import BankError
from mcp_banque.statements import check_directory, read_statement, resolve_statement
from tests.support import statement_factory
from tests.support.statement_factory import OPERATIONS


@pytest.fixture
def statements_dir(tmp_path: Path) -> Path:
    """A folder holding fabricated statements; `outside.pdf` sits next to it."""
    directory = tmp_path / "statements"
    directory.mkdir()
    statement_factory.simple_table_statement(directory / "simple.pdf")
    statement_factory.multi_page_statement(directory / "multi.pdf")
    statement_factory.scanned_like_statement(directory / "scan.pdf")
    statement_factory.encrypted_statement(directory / "locked.pdf")
    (directory / "garbage.pdf").write_bytes(b"this is not a pdf at all")
    (directory / "notes.txt").write_text("notes")
    (directory / "sub").mkdir()
    statement_factory.simple_table_statement(tmp_path / "outside.pdf")
    return directory


def _code(call) -> str:
    with pytest.raises(BankError) as error:
        call()
    return error.value.code


def test_simple_table_text_and_rows(statements_dir):
    result = read_statement(statements_dir, "simple.pdf")
    assert result["file"] == "simple.pdf"
    assert result["page_count"] == 1
    assert result["truncated"] is False and result["next_page"] is None
    page = result["pages"][0]
    assert page["number"] == 1 and page["has_text"] is True
    for day, label, amount in OPERATIONS:
        assert day in page["text"] and label in page["text"] and amount in page["text"]
        assert [day, label, amount] in page["tables"][0]


def test_multi_page(statements_dir):
    result = read_statement(statements_dir, "multi.pdf")
    assert result["page_count"] == 3
    assert [page["number"] for page in result["pages"]] == [1, 2, 3]
    text = "\n".join(page["text"] for page in result["pages"])
    for day, label, amount in OPERATIONS:
        assert day in text and label in text and amount in text


def test_page_without_text_layer(statements_dir):
    page = read_statement(statements_dir, "scan.pdf")["pages"][0]
    assert page["has_text"] is False and page["text"] == "" and "no text layer" in page["note"]
    assert page["tables"] == []


def test_pages_range(statements_dir):
    result = read_statement(statements_dir, "multi.pdf", pages="2-3")
    assert [page["number"] for page in result["pages"]] == [2, 3]
    assert result["page_count"] == 3 and result["truncated"] is False


def test_single_page(statements_dir):
    result = read_statement(statements_dir, "multi.pdf", pages="3")
    assert [page["number"] for page in result["pages"]] == [3]


def test_page_cap_sets_truncated_and_next_page(statements_dir, monkeypatch):
    monkeypatch.setattr(statements, "MAX_PAGES_PER_CALL", 2)
    first = read_statement(statements_dir, "multi.pdf")
    assert [page["number"] for page in first["pages"]] == [1, 2]
    assert first["truncated"] is True and first["next_page"] == 3
    second = read_statement(statements_dir, "multi.pdf", pages="3")
    assert [page["number"] for page in second["pages"]] == [3]
    assert second["truncated"] is False and second["next_page"] is None
    ranged = read_statement(statements_dir, "multi.pdf", pages="2-3")
    assert [page["number"] for page in ranged["pages"]] == [2, 3]
    assert ranged["truncated"] is False


def test_page_cap_inside_a_range(statements_dir, monkeypatch):
    monkeypatch.setattr(statements, "MAX_PAGES_PER_CALL", 1)
    result = read_statement(statements_dir, "multi.pdf", pages="2-3")
    assert [page["number"] for page in result["pages"]] == [2]
    assert result["truncated"] is True and result["next_page"] == 3


@pytest.mark.parametrize("pages", ["0", "4-2", "abc", "99", "", "1-", "-2", "1-99", "2-x"])
def test_bad_pages_argument(statements_dir, pages):
    assert _code(lambda: read_statement(statements_dir, "multi.pdf", pages=pages)) == (
        "invalid_request"
    )


def test_variable_absent():
    with pytest.raises(BankError) as error:
        read_statement(None, "x.pdf")
    assert error.value.code == "statement_refused"
    assert "MCP_BANQUE_STATEMENTS_DIR" in error.value.message


def test_directory_missing_or_not_a_directory(tmp_path):
    assert _code(lambda: check_directory(tmp_path / "absent")) == "statement_refused"
    (tmp_path / "file.txt").write_text("x")
    assert _code(lambda: check_directory(tmp_path / "file.txt")) == "statement_refused"


@pytest.mark.parametrize("path", ["../outside.pdf", "sub/../../outside.pdf", "notes.txt", "sub",
                                  "absent.pdf"])
def test_path_refused(statements_dir, path):
    with pytest.raises(BankError) as error:
        resolve_statement(statements_dir, path)
    assert error.value.code == "statement_refused"
    assert "outside" not in error.value.message


def test_absolute_path_outside_is_refused_without_echo(statements_dir, tmp_path):
    outside = tmp_path / "outside.pdf"
    with pytest.raises(BankError) as error:
        read_statement(statements_dir, str(outside))
    assert error.value.code == "statement_refused"
    assert str(tmp_path) not in error.value.message


def test_absolute_path_inside_the_directory_is_accepted(statements_dir):
    result = read_statement(statements_dir, str(statements_dir / "simple.pdf"))
    assert result["file"] == "simple.pdf"


def test_upper_case_suffix_is_accepted(statements_dir):
    (statements_dir / "simple.pdf").rename(statements_dir / "UPPER.PDF")
    assert read_statement(statements_dir, "UPPER.PDF")["page_count"] == 1


def test_file_name_with_spaces_and_accents(statements_dir):
    statement_factory.simple_table_statement(statements_dir / "relevé novembre.pdf")
    result = read_statement(statements_dir, "relevé novembre.pdf")
    assert result["file"] == "relevé novembre.pdf"


def test_symlink_leaving_the_directory_is_refused(statements_dir, tmp_path):
    link = statements_dir / "link.pdf"
    try:
        link.symlink_to(tmp_path / "outside.pdf")
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links cannot be created here")
    assert _code(lambda: read_statement(statements_dir, "link.pdf")) == "statement_refused"


@pytest.mark.parametrize(
    "folder",
    ["OneDrive", "OneDrive - Perso", "Dropbox", "Google Drive", "iCloudDrive", "Nextcloud",
     "kDrive", "Proton Drive", "Box", "MEGA", "onedrive", "pCloud Drive", "ownCloud",
     "GoogleDrive", "Box Sync", "MEGAsync", "CloudStorage", "Mobile Documents", "My Drive",
     "Mon Drive", "Shared drives", "Drives partagés"],
)
def test_synced_directory_is_refused(tmp_path, folder):
    directory = tmp_path / folder / "statements"
    directory.mkdir(parents=True)
    with pytest.raises(BankError) as error:
        check_directory(directory)
    assert error.value.code == "statement_refused"
    assert str(tmp_path) not in error.value.message


def test_synced_ancestor_further_up_is_refused(tmp_path):
    directory = tmp_path / "Dropbox" / "a" / "b"
    directory.mkdir(parents=True)
    assert _code(lambda: check_directory(directory)) == "statement_refused"


def test_similar_name_is_not_refused(tmp_path):
    for name in ("Boxes", "Megaphone"):
        directory = tmp_path / name
        directory.mkdir()
        assert check_directory(directory) == directory.resolve()


def test_garbage_file_gives_statement_unreadable(statements_dir):
    with pytest.raises(BankError) as error:
        read_statement(statements_dir, "garbage.pdf")
    assert error.value.code == "statement_unreadable"
    assert "not a pdf" not in error.value.message
    sentence = r"The PDF could not be read \(encrypted or damaged\): [A-Za-z_]\w*"
    assert re.fullmatch(sentence, error.value.message)


def test_encrypted_file_gives_statement_unreadable(statements_dir):
    with pytest.raises(BankError) as error:
        read_statement(statements_dir, "locked.pdf")
    assert error.value.code == "statement_unreadable"
    assert error.value.__suppress_context__ is True
    assert error.value.message.startswith("The PDF could not be read (encrypted or damaged): ")


def test_file_gone_before_its_size_is_read_gives_statement_unreadable(statements_dir, monkeypatch):
    monkeypatch.setattr(statements, "resolve_statement", lambda base, path: statements_dir / "gone.pdf")
    with pytest.raises(BankError) as error:
        read_statement(statements_dir, "simple.pdf")
    assert error.value.code == "statement_unreadable"
    assert error.value.message == "The PDF could not be read (inaccessible): FileNotFoundError"


def test_file_is_closed_after_an_error(statements_dir):
    with pytest.raises(BankError):
        read_statement(statements_dir, "garbage.pdf")
    (statements_dir / "garbage.pdf").unlink()  # fails on Windows if the handle is open


def test_oversized_file_is_refused(statements_dir, monkeypatch):
    monkeypatch.setattr(statements, "MAX_FILE_BYTES", 10)
    assert _code(lambda: read_statement(statements_dir, "simple.pdf")) == "statement_refused"


HOST = "host-fictif.invalid"
BS = chr(92)  # a backslash


@pytest.fixture
def disk_spy(monkeypatch):
    """Record the argument of every filesystem call that could reach a network path.

    A call whose argument names the made-up host is recorded but never delegated (it raises
    instead), so no test can reach a network path, even when the code under test is wrong.
    """
    import ntpath
    import os

    recorded: list[str] = []

    def wrap(owner, name):
        original = getattr(owner, name, None)
        if original is None:
            return

        def spy(*args, **kwargs):
            if args:
                first = args[0]
                text = os.fsdecode(first) if isinstance(first, (str, bytes, os.PathLike)) else ""
                recorded.append(text)
                if HOST in recorded[-1]:
                    raise OSError("blocked by the test spy")
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, spy)

    for owner, name in [
        (os, "stat"), (os, "lstat"), (os, "scandir"), (os, "listdir"), (os, "open"),
        (os.path, "realpath"), (os.path, "exists"), (os.path, "isfile"), (os.path, "isdir"),
        (os.path, "abspath"), (ntpath, "realpath"), (ntpath, "_getfinalpathname"),
        (ntpath, "_getfullpathname"), (ntpath, "_getfinalpathname_nonstrict"),
        (ntpath, "abspath"),
    ]:
        wrap(owner, name)
    return recorded


@pytest.mark.parametrize(
    "path",
    [
        BS * 2 + HOST + BS + "share" + BS + "x.pdf",
        f"//{HOST}/share/x.pdf",
        BS * 2 + "?" + BS + "UNC" + BS + HOST + BS + "share" + BS + "x.pdf",
        BS * 2 + "." + BS + "pipe" + BS + HOST,
        BS + "/" + HOST + "/share/x.pdf",
        "C:x.pdf",
        "bad" + chr(0) + "name.pdf",
    ],
)
def test_network_and_device_paths_are_refused_lexically(statements_dir, disk_spy, path):
    with pytest.raises(BankError) as error:
        resolve_statement(statements_dir, path)
    assert error.value.code == "statement_refused"
    assert HOST not in error.value.message
    assert not [call for call in disk_spy if HOST in call]


def test_absolute_path_elsewhere_is_refused(statements_dir, tmp_path, disk_spy):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    statement_factory.simple_table_statement(elsewhere / "x.pdf")
    assert _code(lambda: resolve_statement(statements_dir, str(elsewhere / "x.pdf"))) == (
        "statement_refused"
    )


def test_unc_candidate_reaches_no_filesystem_call(statements_dir, disk_spy):
    for path in (BS * 2 + HOST + BS + "share" + BS + "x.pdf", f"//{HOST}/share/x.pdf"):
        assert _code(lambda p=path: read_statement(statements_dir, p)) == "statement_refused"
    assert not [call for call in disk_spy if HOST in call]


def test_lexical_check_is_done_before_the_disk(statements_dir, disk_spy):
    disk_spy.clear()
    assert _code(lambda: resolve_statement(statements_dir, "../outside.pdf")) == (
        "statement_refused"
    )
    assert not [call for call in disk_spy if call.endswith("outside.pdf")]


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="directory junctions")


def _junction(target: Path, link: Path) -> None:
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


@windows_only
def test_junction_leaving_the_directory_is_refused(statements_dir, tmp_path):
    outside = tmp_path / "outside_folder"
    outside.mkdir()
    statement_factory.simple_table_statement(outside / "secret.pdf")
    _junction(outside, statements_dir / "j")
    assert _code(lambda: read_statement(statements_dir, "j/secret.pdf")) == "statement_refused"


@windows_only
def test_directory_junction_into_a_synced_folder_is_refused(tmp_path):
    synced = tmp_path / "OneDrive" / "statements"
    synced.mkdir(parents=True)
    link = tmp_path / "innocent"
    _junction(synced, link)
    assert _code(lambda: check_directory(link)) == "statement_refused"


@windows_only
def test_directory_junction_to_a_plain_folder_is_accepted(tmp_path):
    target = tmp_path / "plain"
    target.mkdir()
    statement_factory.simple_table_statement(target / "simple.pdf")
    link = tmp_path / "linked"
    _junction(target, link)
    assert check_directory(link) == target.resolve()
    assert read_statement(link, "simple.pdf")["page_count"] == 1


# --- a synchronised folder, accepted only when the profile says so ----------------------------


@pytest.fixture
def synchronised_dir(tmp_path: Path) -> Path:
    """A made-up synchronised folder holding one fabricated statement."""
    folder = tmp_path / "OneDrive - Exemple" / "releves"
    folder.mkdir(parents=True)
    statement_factory.simple_table_statement(folder / "releve.pdf")
    statement_factory.simple_table_statement(folder.parent / "outside.pdf")
    return folder


def test_a_synchronised_folder_is_read_when_the_profile_says_so(synchronised_dir):
    result = read_statement(synchronised_dir, "releve.pdf", allow_synchronised=True)
    assert result["page_count"] == 1
    assert check_directory(synchronised_dir, allow_synchronised=True) == synchronised_dir.resolve()


def test_a_synchronised_folder_stays_refused_by_default(synchronised_dir):
    assert _code(lambda: read_statement(synchronised_dir, "releve.pdf")) == "statement_refused"
    assert _code(lambda: check_directory(synchronised_dir)) == "statement_refused"
    assert _code(lambda: check_directory(synchronised_dir, allow_synchronised=False)) == (
        "statement_refused"
    )


def test_allowing_the_folder_does_not_widen_the_paths(synchronised_dir, tmp_path, disk_spy):
    outside = synchronised_dir.parent / "outside.pdf"
    refused = [
        "../outside.pdf",
        str(outside),
        BS * 2 + HOST + BS + "share" + BS + "x.pdf",
        f"//{HOST}/share/x.pdf",
        "C:x.pdf",
        "bad" + chr(0) + "name.pdf",
    ]
    for path in refused:
        assert _code(
            lambda p=path: read_statement(synchronised_dir, p, allow_synchronised=True)
        ) == "statement_refused", path
    (synchronised_dir / "notes.txt").write_text("notes")
    assert _code(
        lambda: read_statement(synchronised_dir, "notes.txt", allow_synchronised=True)
    ) == "statement_refused"
    link = synchronised_dir / "link.pdf"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pass
    else:
        assert _code(
            lambda: read_statement(synchronised_dir, "link.pdf", allow_synchronised=True)
        ) == "statement_refused"
    assert not [call for call in disk_spy if HOST in call]


def test_allowing_the_folder_keeps_the_caps(synchronised_dir, monkeypatch):
    monkeypatch.setattr(statements, "MAX_FILE_BYTES", 10)
    assert _code(
        lambda: read_statement(synchronised_dir, "releve.pdf", allow_synchronised=True)
    ) == "statement_refused"


def test_allowing_the_folder_still_needs_a_folder(tmp_path):
    assert _code(lambda: check_directory(None, allow_synchronised=True)) == "statement_refused"
    assert _code(
        lambda: check_directory(tmp_path / "OneDrive - Exemple", allow_synchronised=True)
    ) == "statement_refused"


def test_no_folder_designated_says_where_to_designate_one():
    with pytest.raises(BankError) as error:
        check_directory(None)
    assert error.value.message == (
        "no statements folder is designated "
        "(MCP_BANQUE_STATEMENTS_DIR, or [statements] directory in the profile)"
    )


def test_a_network_statements_folder_is_refused_before_any_access(monkeypatch):
    def touched(*_args, **_kwargs):
        raise AssertionError("the disk was reached")

    monkeypatch.setattr(Path, "resolve", touched)
    with pytest.raises(BankError) as error:
        check_directory(Path("//serveur-exemple/partage"))
    assert error.value.code == "statement_refused"
