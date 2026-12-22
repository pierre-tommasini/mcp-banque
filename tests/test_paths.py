"""Shared path checks: synchronised folders, network paths, git markers."""

import pytest

from mcp_banque.paths import git_marker_above, is_network_path, through_synchronised_folder


@pytest.mark.parametrize("name", ["OneDrive - Exemple", "Dropbox", "iCloudDrive", "box", "Mon Drive"])
def test_a_synchronised_name_anywhere_in_the_path_is_seen(tmp_path, name):
    assert through_synchronised_folder(tmp_path / name / "dossier")


def test_an_ordinary_path_is_not_synchronised(tmp_path):
    assert not through_synchronised_folder(tmp_path / "boxes" / "dossier")


@pytest.mark.parametrize("text", ["\\\\hote\\partage", "//hote/partage", "a\x00b"])
def test_network_and_nul_paths_are_refused_on_their_text(text):
    assert is_network_path(text)


def test_an_ordinary_text_is_not_a_network_path():
    assert not is_network_path("dossier/fichier.pdf")


@pytest.mark.parametrize("marker", ["dir", "file"])
def test_git_marker_above_finds_a_folder_or_a_file(tmp_path, marker):
    git = tmp_path / ".git"
    git.mkdir() if marker == "dir" else git.write_text("gitdir: ailleurs", encoding="utf-8")
    assert git_marker_above(tmp_path / "a" / "b") == tmp_path


def test_git_marker_above_is_none_outside_any_repository(tmp_path):
    if git_marker_above(tmp_path) is not None:
        pytest.skip("the temporary folder sits under a git repository on this machine")
    assert git_marker_above(tmp_path / "a") is None
