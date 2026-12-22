"""Proofs that the server reads and never writes: static reading of its sources, recorded traffic.

Each static helper has its own self-check: it is fed a source written by the test that breaks
the rule, and must catch it. A helper that cannot fail would prove nothing.
"""

import ast
import importlib.util
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mcp import Client
from support.fake_api import ACCOUNT_A, SESSION_ID, FakeApi
from support.profiles import make_profile

from mcp_banque.config import StoredSession
from mcp_banque.enablebanking.adapter import EnableBankingReader
from mcp_banque.enablebanking.client import ReadOnlyClient
from mcp_banque.paths import git_marker_above
from mcp_banque.profile import is_production, load_profile
from mcp_banque.server import build_server, build_service
from mcp_banque.service import BankService

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "src"  # both packages: the server and the session command
SRC = SOURCES / "mcp_banque"
PRODUCTION = "production"
PRODUCTION_HOME = "mcp_banque/profile.py"  # the only file that may name it
ENVIRONMENT = "environment"  # compared in the profile module only
WRITE_CALLS = {"post", "put", "patch", "delete", "request", "send", "stream"}
NETWORK_MODULES = {
    "httpx", "requests", "aiohttp", "urllib.request", "urllib3", "http.client", "socket", "mcp.client",
}  # fmt: skip
# The allowlist: every top-level module the server's files may import. Anything else (a new
# network door such as `subprocess`, `ssl`, `asyncio`, `anyio`, `httpcore2`...) fails the proof.
ALLOWED_IMPORTS = {
    # standard library, as used
    "argparse", "collections", "dataclasses", "datetime", "decimal", "functools", "json", "logging", "os",
    "pathlib", "re", "sys", "threading", "tomllib", "typing", "unicodedata", "uuid",
    # libraries and the package itself
    "mcp", "jwt", "cryptography", "pdfplumber", "dotenv", "mcp_banque",
}  # fmt: skip
ALLOWED_IMPORTS_OF = {"enablebanking/client.py": {"httpx2"}}  # by file, relative to the package
FORBIDDEN_WORD = "payments"  # only the tests name it
PSU_PREFIX = "psu-"  # no header of this prefix is ever sent

# Redefined here on purpose, not imported from the client: the test must not share the list
# it verifies.
_ID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
ALLOWED = (
    r"/application",
    rf"/sessions/{_ID}",
    rf"/accounts/{_ID}/details",
    rf"/accounts/{_ID}/balances",
    rf"/accounts/{_ID}/transactions",
)
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


# --- static helpers --------------------------------------------------------------------


def _sources(root: Path) -> Iterator[tuple[Path, ast.Module]]:
    for path in sorted(root.rglob("*.py")):
        yield path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _package_of(path: Path, root: Path) -> list[str]:
    """Dotted parts of the package holding `path`, `root` being the package `mcp_banque`."""
    return [root.name, *path.relative_to(root).parent.parts]


def _imported_modules(path: Path, tree: ast.Module, root: Path) -> set[str]:
    """Every module a file imports: `import x`, `import x.y`, `from x import y` (x and x.y)."""
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                package = _package_of(path, root)
                base = package[: len(package) - (node.level - 1)]
                module = ".".join([*base, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            modules.add(module)
            # `from urllib import request` imports the module urllib.request.
            modules.update(f"{module}.{alias.name}" for alias in node.names)
    return modules


def _is_module_or_child(module: str, name: str) -> bool:
    return module == name or module.startswith(name + ".")


def importers_of(name: str, root: Path = SRC) -> set[Path]:
    """Files under `root` importing module `name` or one of its submodules (by dotted name)."""
    return {
        path
        for path, tree in _sources(root)
        if any(_is_module_or_child(module, name) for module in _imported_modules(path, tree, root))
    }


def imports_off_the_list(
    allowed: set[str] = ALLOWED_IMPORTS,
    allowed_of: dict[str, set[str]] = ALLOWED_IMPORTS_OF,
    root: Path = SRC,
) -> list[str]:
    """Every top-level module imported off the allowlist: `<file> <module>`."""
    found = []
    for path, tree in _sources(root):
        name = path.relative_to(root).as_posix()
        permitted = allowed | allowed_of.get(name, set())
        tops = {module.split(".")[0] for module in _imported_modules(path, tree, root)}
        found.extend(f"{name} {top}" for top in sorted(tops - permitted))
    return found


def write_calls(root: Path = SRC) -> list[str]:
    """Every call of an attribute named like an HTTP write method: `<file>:<line> .<name>(`."""
    found = []
    for path, tree in _sources(root):
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in WRITE_CALLS
            ):
                found.append(f"{path.name}:{node.lineno} .{node.func.attr}(")
    return found


def files_containing(word: str, root: Path = SRC) -> set[Path]:
    return {path for path in root.rglob("*.py") if word in path.read_text(encoding="utf-8").casefold()}


def _names_production(node: ast.AST) -> bool:
    if not isinstance(node, ast.Constant):
        return False
    value = node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
    return isinstance(value, str) and value.casefold() == PRODUCTION


def _annotations(tree: ast.AST) -> Iterator[ast.expr]:
    for node in ast.walk(tree):
        if isinstance(node, ast.arg | ast.AnnAssign) and node.annotation is not None:
            yield node.annotation
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns is not None:
            yield node.returns


def _production_lines(tree: ast.AST) -> set[int]:
    """Lines of every constant equal to `production` in any case, read inside string annotations too."""
    lines = {node.lineno for node in ast.walk(tree) if _names_production(node)}
    for annotation in _annotations(tree):
        for node in ast.walk(annotation):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                try:
                    written = ast.parse(node.value.strip(), mode="eval")
                except SyntaxError:
                    continue
                if _production_lines(written):
                    lines.add(node.lineno)
    return lines


def production_constants(root: Path = SOURCES) -> list[str]:
    """Every constant naming the production environment under `root`: `<file>:<line>`."""
    return [
        f"{path.relative_to(root).as_posix()}:{line}"
        for path, tree in _sources(root)
        for line in sorted(_production_lines(tree))
    ]


def _is_environment(node: ast.AST) -> bool:
    """An attribute named `environment` (or `_environment`), or a bare name `environment`."""
    if isinstance(node, ast.Attribute):
        return node.attr.lstrip("_") == ENVIRONMENT
    return isinstance(node, ast.Name) and node.id == ENVIRONMENT


def _reads_environment(operand: ast.AST) -> bool:
    """Whether an operand is, or is built on, the environment (`x.environment.upper()` too)."""
    return any(_is_environment(node) for node in ast.walk(operand))


def environment_comparisons(root: Path = SOURCES) -> list[str]:
    """Every comparison or `match` whose operand reads an environment, under `root`: `<file>:<line>`."""
    found = []
    for path, tree in _sources(root):
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
            elif isinstance(node, ast.Match):
                operands = [node.subject]
            else:
                continue
            if any(_reads_environment(operand) for operand in operands):
                found.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    return sorted(set(found))


def profile_flags_set(root: Path = SOURCES) -> list[str]:
    """Every keyword `from_profile=True` (a true constant) under `root`: `<file>:<line>`."""
    return sorted(
        {
            f"{path.relative_to(root).as_posix()}:{node.value.lineno}"
            for path, tree in _sources(root)
            for node in ast.walk(tree)
            if isinstance(node, ast.keyword)
            and node.arg == "from_profile"
            and isinstance(node.value, ast.Constant)
            and node.value.value is True
        }
    )


def psu_constants(root: Path = SOURCES) -> list[str]:
    """Every string constant starting with `psu-` in any case under `root`: `<file>:<line>`."""
    found = []
    for path, tree in _sources(root):
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str | bytes):
                value = node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
                if value.casefold().startswith(PSU_PREFIX):
                    found.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    return sorted(set(found))


WRITING_METHODS = {
    "write_text", "write_bytes", "unlink", "rename", "replace", "rmdir", "mkdir", "touch", "chmod",
    "remove", "removedirs", "makedirs", "truncate", "symlink", "link", "utime", "write", "writelines",
    "rmtree", "copy", "copyfile", "move",
}  # fmt: skip
FILE_MODULES = {"os", "shutil"}  # their `replace(a, b)` moves a file; `str.replace(a, b)` does not


def _opens_for_writing(node: ast.Call) -> bool:
    """Whether a call is `open(...)` with a mode that is not read-only.

    The builtin `open` must show a readable read-only mode (or none). An attribute `.open(...)`
    is a library's or a path's: only a mode written in the call as a string counts there, since
    `pdfplumber.open(path)` takes a path, not a mode.
    """
    func = node.func
    if isinstance(func, ast.Name) and func.id == "open":
        mode = node.args[1] if len(node.args) > 1 else None
        builtin = True
    elif isinstance(func, ast.Attribute) and func.attr == "open":
        mode = node.args[0] if node.args else None
        builtin = False
    else:
        return False
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = keyword.value
    if mode is None:
        return False
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return any(letter in mode.value for letter in "wax+")
    return builtin  # a builtin open whose mode cannot be read is not proven read-only


def writing_calls(path: Path) -> list[str]:
    """Every call in one file that writes, deletes or renames: `<file>:<line> <name>(`."""
    found = []
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        named = isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
        receiver = func.value.id if named else None
        # `Path.replace(target)` takes one argument; `str.replace(old, new)` takes two or more,
        # and so does `os.replace(src, dst)`: the receiver `os` (or `shutil`) tells them apart.
        if isinstance(func, ast.Attribute) and func.attr in WRITING_METHODS and not (
            func.attr == "replace" and len(node.args) != 1 and receiver not in FILE_MODULES
        ):
            found.append(f"{path.name}:{node.lineno} .{func.attr}(")
        elif isinstance(func, ast.Attribute) and func.attr == "open" and receiver == "os":
            # `os.open(path, flags)`: its flags are not a mode string; refused whatever they are.
            found.append(f"{path.name}:{node.lineno} os.open(")
        elif _opens_for_writing(node):
            found.append(f"{path.name}:{node.lineno} open(")
    return found


# --- self-checks: each helper catches a source that breaks its rule ---------------------


def _write(root: Path, sources: dict[str, str]) -> None:
    for name, text in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_importers_of_catches_every_import_form(tmp_path: Path) -> None:
    root = tmp_path / "mcp_banque"
    _write(
        root,
        {
            "plain.py": "import mcp_banque_session\n",
            "dotted.py": "import mcp_banque_session.cli as cli\n",
            "from_package.py": "from mcp_banque_session import cli\n",
            "from_module.py": "from mcp_banque_session.cli import main\n",
            "nested/inside.py": "def f():\n    import mcp_banque_session\n",
            "lookalike.py": "import mcp_banque_sessions\nimport mcp_banque\n",
            "submodule.py": "from urllib import request\n",
            "http_named.py": "import httpx2\nfrom http import HTTPStatus\n",
            "http_client.py": "from http import client\n",
            "relative.py": "from .enablebanking import client\n",
        },
    )
    assert {p.name for p in importers_of("mcp_banque_session", root)} == {
        "plain.py", "dotted.py", "from_package.py", "from_module.py", "inside.py",
    }  # fmt: skip
    assert {p.name for p in importers_of("urllib.request", root)} == {"submodule.py"}
    assert {p.name for p in importers_of("httpx2", root)} == {"http_named.py"}
    assert importers_of("httpx", root) == set()  # httpx2 is not httpx
    assert {p.name for p in importers_of("http.client", root)} == {"http_client.py"}
    assert {p.name for p in importers_of("mcp_banque.enablebanking.client", root)} == {"relative.py"}


def test_imports_off_the_list_catches_any_other_module(tmp_path: Path) -> None:
    root = tmp_path / "mcp_banque"
    _write(
        root,
        {
            "fine.py": "import json\nfrom mcp.server import MCPServer\nfrom . import errors\n",
            "runner.py": "import subprocess\n",
            "nested/hidden.py": "def f():\n    from ssl import create_default_context\n",
            "transport.py": "import httpx2\n",
            "enablebanking/client.py": "import httpx2\n",
        },
    )
    assert imports_off_the_list(root=root) == [
        "nested/hidden.py ssl", "runner.py subprocess", "transport.py httpx2",
    ]  # fmt: skip


def test_write_calls_catches_an_attribute_call(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "bad.py": "def f(http):\n    return http.post('/x')\n",
            "worse.py": "def g(c):\n    c.request('DELETE', '/y')\n    c.send(None)\n",
            "fine.py": "def h(c):\n    c.get('/z')\n    c.posted()\n    post = 1\n",
        },
    )
    found = write_calls(tmp_path)
    assert found == ["bad.py:2 .post(", "worse.py:2 .request(", "worse.py:3 .send("]


def test_files_containing_catches_the_word_in_any_case(tmp_path: Path) -> None:
    _write(tmp_path, {"a.py": f"# {FORBIDDEN_WORD.upper()}\n", "b.py": "x = 'pay'\n"})
    assert {p.name for p in files_containing(FORBIDDEN_WORD, tmp_path)} == {"a.py"}


def test_production_constants_catches_every_form(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "mcp_banque/profile.py": 'HOME = "production"\n',
            "mcp_banque/plain.py": 'x = "Production"\n',
            "mcp_banque/formatted.py": 'y = f"PRODUCTION"\n',
            "mcp_banque/annotated.py": (
                "from typing import Literal\n\n"
                'def f(e: Literal["production"]) -> None: ...\n'
                'def g() -> Literal["Production"]: ...\n'
                'v: Literal["PRODUCTION"] = None\n'
            ),
            "mcp_banque/written.py": (
                "v: \"Literal['production']\" = None\ndef h(e: 'Literal[\"PRODUCTION\"]'): ...\n"
            ),
            "mcp_banque_session/other.py": "z = b'production'\n",
            "mcp_banque/fine.py": (
                '"""A production docstring."""\n'
                'a = "production profile"\nb = "productions"\n# production\n'
                'w: "not valid python (" = None\nproduction = 1\n'
            ),
        },
    )
    assert production_constants(tmp_path) == [
        "mcp_banque/annotated.py:3", "mcp_banque/annotated.py:4", "mcp_banque/annotated.py:5",
        "mcp_banque/formatted.py:1", "mcp_banque/plain.py:1", "mcp_banque/profile.py:1",
        "mcp_banque/written.py:1", "mcp_banque/written.py:2", "mcp_banque_session/other.py:1",
    ]  # fmt: skip


def test_psu_constants_catches_every_form(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "mcp_banque/plain.py": 'h = {"Psu-Ip-Address": "1"}\n',
            "mcp_banque/upper.py": 'x = "PSU-USER-AGENT"\n',
            "mcp_banque/formatted.py": 'y = f"psu-{1}"\n',
            "mcp_banque_session/raw.py": "z = b'psu-accept'\n",
            "mcp_banque/fine.py": (
                '"""No psu- header."""\n'
                'a = "a psu- header"\nb = "psu"\nc = "psuedo"\n# psu-x\npsu_x = 1\n'
            ),
        },
    )
    assert psu_constants(tmp_path) == [
        "mcp_banque/formatted.py:1", "mcp_banque/plain.py:1", "mcp_banque/upper.py:1",
        "mcp_banque_session/raw.py:1",
    ]  # fmt: skip


def test_writing_calls_catches_every_way_to_write(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(
        "def f(p, q):\n"
        "    p.write_text('x')\n"
        "    p.write_bytes(b'x')\n"
        "    p.unlink()\n"
        "    p.rename(q)\n"
        "    p.replace(q)\n"
        "    p.rmdir()\n"
        "    p.mkdir()\n"
        "    p.touch()\n"
        "    p.chmod(0)\n"
        "    open(p, 'w')\n"
        "    open(p, mode='ab')\n"
        "    open(p, 'r+')\n"
        "    open(p, 'xb')\n"
        "    p.open('w')\n"
        "    open(p, q)\n",
        encoding="utf-8",
    )
    assert [entry.split(" ", 1)[1] for entry in writing_calls(bad)] == [
        ".write_text(", ".write_bytes(", ".unlink(", ".rename(", ".replace(", ".rmdir(",
        ".mkdir(", ".touch(", ".chmod(", "open(", "open(", "open(", "open(", "open(", "open(",
    ]  # fmt: skip
    fine = tmp_path / "fine.py"
    fine.write_text(
        "def g(p):\n    open(p)\n    open(p, 'rb')\n    p.open('r')\n    p.stat()\n"
        "    'x'.replace('a', 'b')\n    p.name.replace('a', 'b')\n    pdfplumber.open(p)\n"
        "    os.fspath(p)\n    os.path.join(p, 'x')\n",
        encoding="utf-8",
    )
    assert writing_calls(fine) == []


def test_environment_comparisons_catches_every_form(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "mcp_banque/profile.py": "def p(config):\n    return config.environment == HOME\n",
            "mcp_banque/equal.py": "def a(config):\n    return config.environment == 'sandbox'\n",
            "mcp_banque/negated.py": "def b(config):\n    return 'sandbox' != config.environment\n",
            "mcp_banque/member.py": "def c(config):\n    return config.environment in KINDS\n",
            "mcp_banque/folded.py": "def d(config):\n    return config.environment.casefold() == 'sandbox'\n",
            "mcp_banque/private.py": "def e(self):\n    return self._environment != 'sandbox'\n",
            "mcp_banque/bare.py": "def f(environment):\n    return environment == 'sandbox'\n",
            "mcp_banque_session/matched.py": (
                "def g(config):\n    match config.environment:\n        case _:\n            pass\n"
            ),
            "mcp_banque/fine.py": (
                "def h(config, application):\n"
                "    show(environment=config.environment)\n"
                "    kind = application.environment\n"
                "    return config.from_profile == True, kind\n"
            ),
        },
    )
    assert environment_comparisons(tmp_path) == [
        "mcp_banque/bare.py:2", "mcp_banque/equal.py:2", "mcp_banque/folded.py:2",
        "mcp_banque/member.py:2", "mcp_banque/negated.py:2", "mcp_banque/private.py:2",
        "mcp_banque/profile.py:2", "mcp_banque_session/matched.py:2",
    ]  # fmt: skip


def test_profile_flags_set_catches_a_true_keyword(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "mcp_banque/profile.py": "c = Config(from_profile=True)\n",
            "mcp_banque/forged.py": "c = replace(config, from_profile=True)\n",
            "mcp_banque_session/call.py": "check(\n    'x',\n    from_profile=True,\n)\n",
            "mcp_banque/fine.py": (
                "a = Config(from_profile=False)\nb = check(from_profile=config.from_profile)\n"
                "from_profile = True\nd = {'from_profile': 1}\n"
            ),
        },
    )
    assert profile_flags_set(tmp_path) == [
        "mcp_banque/forged.py:1", "mcp_banque/profile.py:1", "mcp_banque_session/call.py:3",
    ]  # fmt: skip


def test_writing_calls_catches_the_os_and_shutil_ways(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(
        "def f(p, q, h):\n"
        "    os.remove(p)\n"
        "    os.removedirs(p)\n"
        "    os.makedirs(p)\n"
        "    os.truncate(p, 0)\n"
        "    os.symlink(p, q)\n"
        "    os.link(p, q)\n"
        "    os.utime(p)\n"
        "    h.write('x')\n"
        "    h.writelines(['x'])\n"
        "    shutil.rmtree(p)\n"
        "    shutil.copy(p, q)\n"
        "    shutil.copyfile(p, q)\n"
        "    shutil.move(p, q)\n"
        "    os.replace(p, q)\n"
        "    shutil.replace(p, q)\n"
        "    os.open(p, os.O_WRONLY)\n"
        "    os.open(p, os.O_RDONLY)\n",
        encoding="utf-8",
    )
    assert [entry.split(" ", 1)[1] for entry in writing_calls(bad)] == [
        ".remove(", ".removedirs(", ".makedirs(", ".truncate(", ".symlink(", ".link(", ".utime(",
        ".write(", ".writelines(", ".rmtree(", ".copy(", ".copyfile(", ".move(", ".replace(",
        ".replace(", "os.open(", "os.open(",
    ]  # fmt: skip


def test_the_sources_are_found() -> None:
    names = {path.relative_to(SRC).as_posix() for path, _ in _sources(SRC)}
    assert {"server.py", "service.py", "enablebanking/client.py", "statements.py"} <= names


# --- static proofs on the server's sources ---------------------------------------------


def test_server_never_imports_the_session_package() -> None:
    assert importers_of("mcp_banque_session") == set()


def test_only_the_client_module_imports_the_http_library() -> None:
    assert importers_of("httpx2") == {SRC / "enablebanking" / "client.py"}


@pytest.mark.parametrize("module", sorted(NETWORK_MODULES))
def test_no_other_network_module_is_imported(module: str) -> None:
    assert importers_of(module) == set()


def test_the_server_imports_only_modules_of_its_allowlist() -> None:
    assert imports_off_the_list() == []


def test_the_opentelemetry_sdk_is_not_installed() -> None:
    # The MCP SDK wraps messages in OpenTelemetry spans, inert with the API package alone; an
    # SDK with an exporter would be a network door outside the client module.
    find = importlib.util.find_spec
    assert find("opentelemetry") is None or find("opentelemetry.sdk") is None


def test_no_write_call_in_the_sources() -> None:
    assert write_calls() == []


def test_the_word_payments_is_absent_from_the_sources() -> None:
    for path in SRC.rglob("*.py"):
        assert FORBIDDEN_WORD not in path.read_text(encoding="utf-8").casefold()
    assert files_containing(FORBIDDEN_WORD) == set()


def test_production_is_named_in_the_profile_module_only() -> None:
    # Elsewhere the code asks profile.is_production(config), never compares the value.
    found = production_constants()
    assert found, "the profile module names it: the proof must see it"
    assert {entry.rsplit(":", 1)[0] for entry in found} == {PRODUCTION_HOME}, found


def test_the_environment_is_compared_in_the_profile_module_only() -> None:
    # A comparison on the environment elsewhere would be a second decision about production,
    # even without naming it. Both packages are read.
    found = environment_comparisons()
    assert found, "the profile module compares it: the proof must see it"
    assert {entry.rsplit(":", 1)[0] for entry in found} == {PRODUCTION_HOME}, found


def test_a_profile_is_declared_in_the_profile_module_only() -> None:
    # `from_profile=True` opens the profile's environment to the guards: only load_profile sets it.
    found = profile_flags_set()
    assert found, "the profile module sets it: the proof must see it"
    assert {entry.rsplit(":", 1)[0] for entry in found} == {PRODUCTION_HOME}, found


def test_the_statement_reader_never_writes() -> None:
    # the module of the statements opens nothing for writing, deletes and renames nothing.
    assert writing_calls(SRC / "statements.py") == []


def test_no_psu_header_in_the_sources() -> None:
    # no code sends a Psu-* header; adding one would claim that the user is present.
    assert psu_constants() == []


# --- dynamic proof: every request of every tool -----------------------------------------


def _service(api: FakeApi) -> BankService:
    def factory() -> tuple[EnableBankingReader, StoredSession]:
        client = ReadOnlyClient(lambda: "TOKEN", transport=api.transport())
        stored = StoredSession(
            session_id=SESSION_ID,
            valid_until=datetime(2027, 1, 1, tzinfo=UTC),
            aspsp_name="Banque Exemple",
            aspsp_country="XX",
            created=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        )
        return EnableBankingReader(client, SESSION_ID), stored

    return BankService(factory, clock=lambda: NOW)


@pytest.mark.anyio
async def test_every_request_of_every_tool_is_an_allowed_get() -> None:
    api = FakeApi()
    server = build_server(_service(api), None)
    calls = [
        ("list_accounts", {}),
        ("get_balances", {"account": ACCOUNT_A}),
        ("list_transactions", {"account": ACCOUNT_A, "date_from": "2026-11-01", "date_to": "2026-11-30"}),
        ("find_expected_transfer", {"date_from": "2026-11-01", "date_to": "2026-11-30", "amount": "850.00"}),
    ]
    async with Client(server, raise_exceptions=True) as client:
        for name, arguments in calls:
            before = len(api.requests)
            result = await client.call_tool(name, arguments)
            assert result.is_error is False, name
            assert len(api.requests) > before, f"{name} sent no request"
    assert api.requests
    for request in api.requests:
        assert request.method == "GET"
        assert request.url.scheme == "https" and request.url.host == "api.enablebanking.com"
        assert any(re.fullmatch(pattern, request.url.path) for pattern in ALLOWED), request.url.path


@pytest.mark.anyio
async def test_every_request_under_a_production_profile_is_an_allowed_get(
    tmp_path: Path, rsa_key_file: Path
) -> None:
    if git_marker_above(tmp_path) is not None:
        pytest.skip("the temporary folder sits under a git repository on this machine")
    # A fictitious production profile, served by a copy of the code standing in a temporary
    # folder (the place injected): the transport answers as a production application.
    folder = make_profile(tmp_path / "profil", environment="production")
    (folder / "application.pem").write_bytes(rsa_key_file.read_bytes())
    (folder / "session.json").write_text(
        json.dumps(
            {
                "session_id": SESSION_ID,
                "valid_until": "2027-01-01T00:00:00+00:00",
                "aspsp_name": "Banque Exemple",
                "aspsp_country": "XX",
                "created": "2026-12-01T09:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    config = load_profile(str(folder), code_location=tmp_path)
    assert is_production(config)
    api = FakeApi()
    api.environment = "PRODUCTION"
    server = build_server(build_service(config, lambda: NOW, transport=api.transport()), None)
    calls = [
        ("list_accounts", {}),
        ("get_balances", {"account": ACCOUNT_A}),
        ("list_transactions", {"account": ACCOUNT_A, "date_from": "2026-11-01", "date_to": "2026-11-30"}),
        ("find_expected_transfer", {"date_from": "2026-11-01", "date_to": "2026-11-30", "amount": "850.00"}),
    ]
    async with Client(server, raise_exceptions=True) as client:
        for name, arguments in calls:
            before = len(api.requests)
            result = await client.call_tool(name, arguments)
            assert result.is_error is False, name
            assert len(api.requests) > before, f"{name} sent no request"
            if name == "list_accounts":
                assert result.structured_content["server"]["environment"] == PRODUCTION
        before = len(api.requests)
        statement = await client.call_tool("read_statement", {"path": "releve.pdf"})
        assert statement.is_error is True and len(api.requests) == before  # local, never the API
    assert api.requests
    for request in api.requests:
        assert request.method == "GET"
        assert request.url.scheme == "https" and request.url.host == "api.enablebanking.com"
        assert any(re.fullmatch(pattern, request.url.path) for pattern in ALLOWED), request.url.path
        assert not [name for name in request.headers if name.casefold().startswith(PSU_PREFIX)]

