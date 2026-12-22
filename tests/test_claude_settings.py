"""Checks on the Claude Code configuration shipped with the repository.

"Shared settings" are the settings a recipient gets: the overlay file of ``partage/`` when
this is the private repository, the repository's own file otherwise (shared copy).
"""

import json
import re
import shutil
from pathlib import Path

import pytest

from mcp_banque.profile import PROFILE_FILE, load_profile

ROOT = Path(__file__).resolve().parents[1]
OWN = ROOT / ".claude" / "settings.json"
OVERLAY = ROOT / "partage" / ".claude" / "settings.json"
SHARED = OVERLAY if OVERLAY.exists() else OWN
PRESENT = [path for path in (OWN, OVERLAY) if path.exists()]


def _deny(path: Path) -> list[str]:
    return json.loads(path.read_text(encoding="utf-8"))["permissions"]["deny"]


def test_own_settings_exist() -> None:
    assert OWN.exists()


@pytest.mark.parametrize("path", PRESENT, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_settings_parse_and_deny_secrets(path: Path) -> None:
    deny = _deny(path)
    assert isinstance(deny, list)
    assert "Read(/.env)" in deny
    assert "Read(~/.ssh/**)" in deny


def test_shared_settings_deny_env_edit_and_synced_folder() -> None:
    deny = _deny(SHARED)
    for rule in ("Edit(/.env)", "Read(~/OneDrive/**)", "Edit(~/OneDrive/**)"):
        assert rule in deny


@pytest.mark.parametrize(
    "forbidden",
    [
        r"mcp__[0-9a-f]{8}-",  # connector identifier
        r"[A-Za-z]:[\\/]",  # drive letter
        r"//[a-z]/",  # absolute path, Git Bash form
        r"/(?:Users|home)/",  # home folder of a given machine
    ],
)
def test_shared_settings_are_generic(forbidden: str) -> None:
    assert not re.search(forbidden, SHARED.read_text(encoding="utf-8"))


@pytest.mark.parametrize("rel", ["CLAUDE.md", "partage/CLAUDE.md"])
def test_claude_md_fits_the_skeleton(rel: str) -> None:
    path = ROOT / rel
    if not path.exists():
        pytest.skip(f"{rel} is not part of this copy")
    assert len(path.read_text(encoding="utf-8").splitlines()) <= 80


def test_local_settings_are_ignored_by_the_repo() -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".claude/settings.local.json" in [line.strip() for line in lines]


@pytest.mark.parametrize("rule", ["Read(/secrets/**)", "Read(/**/*.pem)", "Read(/.mcp-banque/**)"])
def test_shared_settings_deny_key_and_session_files(rule: str) -> None:
    assert rule in _deny(SHARED)


@pytest.mark.parametrize("entry", ["secrets/", "*.pem", ".mcp-banque/", ".env", "statements/", "*.pdf"])
def test_secret_files_are_ignored_by_the_repo(entry: str) -> None:
    lines = [line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert entry in lines


def test_env_example_lists_exactly_the_four_variables() -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    names = [line.split("=", 1)[0] for line in lines if line and not line.startswith("#")]
    assert names == [
        "ENABLEBANKING_APPLICATION_ID",
        "ENABLEBANKING_PRIVATE_KEY_PATH",
        "ENABLEBANKING_REDIRECT_URL",
        "MCP_BANQUE_STATEMENTS_DIR",
    ]


def test_profile_example_is_a_valid_fictitious_profile(tmp_path: Path) -> None:
    shutil.copyfile(ROOT / "config" / "profile.example.toml", tmp_path / PROFILE_FILE)
    config = load_profile(str(tmp_path), code_location=tmp_path / "code")
    assert config.application_id == "00000000-0000-4000-8000-000000000000"
