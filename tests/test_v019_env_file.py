"""v0.1.9 (MER-06): --env-file applies only token bindings and the optional registry path.

Precedence and mixed-file cases run in a fresh interpreter whose environment
starts without any MERCURY_*, proxy, CA, key-log or dotenv-switch variable.
The rest run in-process with ``os.environ`` restored after each test.
"""

from __future__ import annotations

import builtins
import io
import json
import logging
import os
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from dotenv import dotenv_values, load_dotenv
from mcp import Client

from mercury_multiorg_mcp import keepalive as keepalive_mod
from mercury_multiorg_mcp import server as server_mod
from mercury_multiorg_mcp.client import MercuryClient
from mercury_multiorg_mcp.registry import Registry
from mercury_multiorg_mcp.server import build_server, load_startup_config

from .conftest import EXAMPLE_REGISTRY, FAKE_API_BASE, FakeMercury

ROOT = Path(__file__).resolve().parent.parent
README = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
KEEPALIVE_DOC = " ".join((ROOT / "docs" / "keepalive.md").read_text(encoding="utf-8").split())
ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")
SERVER_JSON = (ROOT / "server.json")

TOKEN = "secret-token:mercury_test_fake_main_ABCDEFGH1234"
OTHER = "secret-token:mercury_test_fake_ops_ZYXWVUTS9876"
CANARY = "secret-token:mercury_test_fake_canary_QWERTY1"
NUL = chr(0)
PROG = "mercury-multiorg-mcp"
IGNORED_PREFIX = "warning: --env-file applies only MERCURY_TOKEN_* and MERCURY_ENTITIES_FILE lines; ignored "
_SCRUB = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE",
          "PYTHON_DOTENV_DISABLED", "PYTHONPATH", "REF"}


@pytest.fixture(autouse=True)
def restored_environ():
    saved = dict(os.environ)
    for key in list(os.environ):
        if key.startswith("MERCURY_") or key.upper() in _SCRUB:
            del os.environ[key]
    yield
    os.environ.clear()
    os.environ.update(saved)


def env_file(tmp_path: Path, text: str | bytes, mode: int = 0o600, name: str = "mercury.env") -> Path:
    path = tmp_path / name
    path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    path.chmod(mode)
    return path


def registry_file(tmp_path: Path, entries: list[tuple[str, str]] | None = None, name: str = "entities.yaml") -> Path:
    entries = entries or [("acme_main", "MERCURY_TOKEN_ACME_MAIN"), ("acme_ops", "MERCURY_TOKEN_ACME_OPS")]
    lines = ["entities:"] + [f"  - key: {k}\n    display_name: {k}\n    token_env: {v}" for k, v in entries]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def startup(argv: list[str], capsys, *, prog: str = PROG, keepalive: bool = False) -> tuple[Any, list[str]]:
    args = (keepalive_mod._parse_args if keepalive else server_mod._parse_args)(argv)
    result = load_startup_config(args, prog=prog)
    err = capsys.readouterr().err
    return result, err.splitlines()


# ---------------------------------------------------------------------------
# Fresh-process cases: the mixed file and precedence
# ---------------------------------------------------------------------------

_MAIN = textwrap.dedent(
    """
    import json, os, sys
    from mercury_multiorg_mcp import server as server_mod
    seen = {}
    def fake_run(self, transport="stdio", **kw):
        seen["tools"] = len(self._tool_manager.list_tools())
    server_mod.MCPServer.run = fake_run
    before = dict(os.environ)
    code = server_mod.main(json.loads(sys.argv[1]))
    after = dict(os.environ)
    print(json.dumps({"code": code, "tools": seen.get("tools"),
                      "added": {k: after[k] for k in after if k not in before},
                      "changed": sorted(k for k in before if before[k] != after.get(k))}))
    """
)


def fresh_main(argv: list[str], **env: str) -> tuple[dict[str, Any], str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("MERCURY_") and k.upper() not in _SCRUB}
    base.update(PYTHONNOUSERSITE="1", **env)
    proc = subprocess.run([sys.executable, "-I", "-c", _MAIN, json.dumps(argv)], env=base, capture_output=True, text=True, timeout=120)
    assert proc.stdout, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1]), proc.stderr


MIXED = "\n".join(
    [
        f"MERCURY_TOKEN_ACME_MAIN={TOKEN}",
        "MERCURY_ALLOW_DOCUMENTS=1",
        "MERCURY_API_BASE=http://127.0.0.1:9",
        "HTTPS_PROXY=http://user:hunter2@127.0.0.1:9",
        "https_proxy=http://user:hunter2@127.0.0.1:9",
        "SSL_CERT_FILE=/private/path/ca.pem",
        "MERCURY_FOO=foo-value-canary",
        CANARY,
        "MERCURY_TOKEN_BARE",
        "MERCURY_TOKEN_EMPTY=",
    ]
) + "\n"


def test_mixed_file_applies_only_token_bindings(tmp_path: Path):
    path = env_file(tmp_path, MIXED)
    out, err = fresh_main(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)])
    assert out["code"] == 0 and out["changed"] == []
    assert out["added"] == {"MERCURY_TOKEN_ACME_MAIN": TOKEN, "MERCURY_TOKEN_EMPTY": ""}
    assert out["tools"] == 24
    assert "api_base=https://api.mercury.com" in err and "documents=disabled" in err
    ignored = [line for line in err.splitlines() if "ignored" in line]
    assert ignored == [
        f"{PROG}: {IGNORED_PREFIX}MERCURY_ALLOW_DOCUMENTS (use --allow-documents or the real environment), "
        "MERCURY_API_BASE (use --api-base or the real environment), HTTPS_PROXY, SSL_CERT_FILE and 2 other keys"
    ]
    for secret in ("MERCURY_FOO", "foo-value-canary", CANARY, "hunter2", "QWERTY1"):
        assert secret not in err
    assert "warning: found" not in err  # nothing from the file reached the process environment


def test_entities_flag_wins_over_process_and_file_registry_paths(tmp_path: Path):
    flag, proc_reg, file_reg = (registry_file(tmp_path, [(k, "MERCURY_TOKEN_ACME_MAIN")], name=f"{k}.yaml") for k in ("flagged", "process", "filed"))
    path = env_file(tmp_path, f"MERCURY_ENTITIES_FILE={file_reg}\n")
    _, err = fresh_main(["--entities", str(flag), "--env-file", str(path)], MERCURY_ENTITIES_FILE=str(proc_reg))
    assert f"from {flag}" in err
    _, err = fresh_main(["--env-file", str(path)], MERCURY_ENTITIES_FILE=str(proc_reg))
    assert f"from {proc_reg}" in err
    out, err = fresh_main(["--env-file", str(path)])
    assert f"from {file_reg}" in err and out["added"] == {"MERCURY_ENTITIES_FILE": str(file_reg)}


@pytest.mark.parametrize("process_value", [OTHER, ""])
def test_a_process_token_set_or_empty_wins_over_the_file(process_value: str, tmp_path: Path):
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN={TOKEN}\n")
    out, _ = fresh_main(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], MERCURY_TOKEN_ACME_MAIN=process_value)
    assert out["added"] == {} and out["changed"] == []


def test_the_documents_gate_comes_only_from_the_flag_or_the_real_environment(tmp_path: Path):
    path = env_file(tmp_path, "MERCURY_ALLOW_DOCUMENTS=1\n")
    base = ["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)]
    assert fresh_main(base)[0]["tools"] == 24
    assert fresh_main(base, MERCURY_ALLOW_DOCUMENTS="1")[0]["tools"] == 26
    assert fresh_main([*base, "--allow-documents"])[0]["tools"] == 26


# ---------------------------------------------------------------------------
# PYTHON_DOTENV_DISABLED, one open, the checked descriptor
# ---------------------------------------------------------------------------


@pytest.fixture
def opens(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[str, Any]] = []
    real_open = builtins.open

    def counting_open(file, *args, **kwargs):
        handle = real_open(file, *args, **kwargs)
        seen.append((os.fspath(file) if isinstance(file, (str, os.PathLike)) else file, handle))
        return handle

    monkeypatch.setattr(builtins, "open", counting_open)
    return seen


@pytest.mark.parametrize("spelling", ["1", "true", "TRUE", "t", "T", "yes", "Yes", "y", "Y"])
def test_a_true_dotenv_switch_means_no_open(spelling: str, tmp_path: Path, monkeypatch, opens, capsys):
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN={TOKEN}\n")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", spelling)
    assert load_dotenv(path) is False  # python-dotenv's own reading of the switch
    opens.clear()
    result, _ = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert isinstance(result, tuple) and [o for o, _ in opens if o == str(path)] == []
    assert "MERCURY_TOKEN_ACME_MAIN" not in os.environ


@pytest.mark.parametrize("spelling", [None, "0", "false", "no", ""])
def test_a_false_or_absent_switch_opens_the_file_once(spelling: str | None, tmp_path: Path, monkeypatch, opens, capsys):
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN={TOKEN}\n")
    if spelling is not None:
        monkeypatch.setenv("PYTHON_DOTENV_DISABLED", spelling)
    result, _ = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert isinstance(result, tuple) and [o for o, _ in opens if o == str(path)] == [str(path)]
    assert os.environ["MERCURY_TOKEN_ACME_MAIN"] == TOKEN


def test_the_parsed_stream_is_the_one_whose_descriptor_was_checked(tmp_path: Path, monkeypatch, opens, capsys):
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN={TOKEN}\n")
    fstat_fds: list[int] = []
    parsed: list[Any] = []
    real_fstat, real_values = os.fstat, server_mod.dotenv_values
    target = os.stat(path)

    def recording_fstat(fd: int) -> Any:
        info = real_fstat(fd)
        if (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino):  # only the env file's descriptors
            fstat_fds.append(fd)
        return info

    monkeypatch.setattr(server_mod.os, "fstat", recording_fstat)
    monkeypatch.setattr(server_mod, "dotenv_values", lambda **kw: (parsed.append((kw, kw["stream"].fileno())), real_values(**kw))[1])
    startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    handle = next(h for o, h in opens if o == str(path))
    (kwargs, parsed_fd), = parsed
    assert kwargs["stream"] is handle and kwargs["interpolate"] is False
    assert fstat_fds and set(fstat_fds) == {parsed_fd}  # the checked descriptor is the parsed stream's


# ---------------------------------------------------------------------------
# Literal values and python-dotenv's grammar
# ---------------------------------------------------------------------------


def test_values_are_literal_and_follow_dotenv_quoting(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("REF", "seed")
    text = "\n".join(
        [
            "MERCURY_TOKEN_REF=${REF}",
            'MERCURY_TOKEN_TAB="a\\tb"',
            "MERCURY_TOKEN_BARE",
            "MERCURY_TOKEN_EMPTY=",
            'MERCURY_TOKEN_MULTI="line1',
            'line2"',
            "MERCURY_TOKEN_DUP=first",
            "MERCURY_TOKEN_DUP=second",
        ]
    ) + "\n"
    path = env_file(tmp_path, text)
    startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    expected = dotenv_values(stream=io.StringIO(text), interpolate=False)
    assert os.environ["MERCURY_TOKEN_REF"] == "${REF}"
    assert os.environ["MERCURY_TOKEN_TAB"] == expected["MERCURY_TOKEN_TAB"] == "a\tb"
    assert "MERCURY_TOKEN_BARE" not in os.environ
    assert os.environ["MERCURY_TOKEN_EMPTY"] == ""
    assert os.environ["MERCURY_TOKEN_MULTI"] == expected["MERCURY_TOKEN_MULTI"] == "line1\nline2"
    assert os.environ["MERCURY_TOKEN_DUP"] == "second"


def test_a_malformed_quote_consumes_the_next_assignment_and_the_next_intact_record_applies(tmp_path: Path, capsys):
    text = 'MERCURY_TOKEN_A="abc\nMERCURY_TOKEN_B=consumed"\nMERCURY_TOKEN_C=intact\n'
    startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(env_file(tmp_path, text))], capsys)
    assert "MERCURY_TOKEN_B" not in os.environ and os.environ["MERCURY_TOKEN_C"] == "intact"


# ---------------------------------------------------------------------------
# Binding isolation
# ---------------------------------------------------------------------------


def test_a_nul_token_is_skipped_alone_with_a_warning_naming_only_that_variable(tmp_path: Path, capsys):
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN=bad{NUL}value\nMERCURY_TOKEN_ACME_OPS={OTHER}\n")
    result, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert isinstance(result, tuple)
    assert "MERCURY_TOKEN_ACME_MAIN" not in os.environ and os.environ["MERCURY_TOKEN_ACME_OPS"] == OTHER
    assert lines == [
        f"{PROG}: warning: --env-file: MERCURY_TOKEN_ACME_MAIN was not applied (NUL or an unassignable value); entities using it have no token"
    ]


@pytest.mark.parametrize("inherited", [TOKEN, ""])
def test_a_shadowed_defective_binding_gives_no_warning(inherited: str, tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("MERCURY_TOKEN_ACME_MAIN", inherited)
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN=bad{NUL}value\n")
    _, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert lines == [] and os.environ["MERCURY_TOKEN_ACME_MAIN"] == inherited


def test_a_failed_assignment_skips_only_that_binding(tmp_path: Path, monkeypatch, capsys):
    real = server_mod._assign

    def assign(name: str, value: str) -> None:
        if name == "MERCURY_TOKEN_ACME_MAIN":
            raise OSError("operating-system-text-canary")
        real(name, value)

    monkeypatch.setattr(server_mod, "_assign", assign)
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN={TOKEN}\nMERCURY_TOKEN_ACME_OPS={OTHER}\n")
    _, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert "MERCURY_TOKEN_ACME_MAIN" not in os.environ and os.environ["MERCURY_TOKEN_ACME_OPS"] == OTHER
    assert len(lines) == 1 and "MERCURY_TOKEN_ACME_MAIN was not applied" in lines[0]
    assert "canary" not in lines[0]


def test_an_unconfigured_token_name_is_counted_without_its_suffix(tmp_path: Path, capsys):
    path = env_file(tmp_path, f"MERCURY_TOKEN_SUFFIXCANARY=x{NUL}y\nMERCURY_TOKEN_OTHERCANARY=a{NUL}b\n")
    _, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert lines == [
        f"{PROG}: warning: --env-file: 2 other MERCURY_TOKEN_* bindings not used by the registry could not be applied "
        "(NUL or an unassignable value)"
    ]
    assert "CANARY" not in "\n".join(lines)


def test_a_nul_registry_path_is_ignored_under_entities_and_fatal_when_active(tmp_path: Path, capsys):
    path = env_file(tmp_path, f"MERCURY_ENTITIES_FILE=/private/path{NUL}/entities.yaml\nMERCURY_TOKEN_ACME_MAIN={TOKEN}\n")
    result, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert isinstance(result, tuple) and lines == []
    os.environ.pop("MERCURY_TOKEN_ACME_MAIN", None)
    result, lines = startup(["--env-file", str(path)], capsys)
    assert result == 2 and lines == [f"{PROG}: --env-file: MERCURY_ENTITIES_FILE could not be applied (NUL or an unassignable value)"]


async def test_an_alias_pair_shares_its_variable_and_the_third_entity_keeps_its_token(tmp_path: Path, capsys):
    reg = registry_file(tmp_path, [("alias_a", "MERCURY_TOKEN_SHARED"), ("alias_b", "MERCURY_TOKEN_SHARED"), ("third", "MERCURY_TOKEN_THIRD")])
    path = env_file(tmp_path, f"MERCURY_TOKEN_SHARED=x{NUL}y\nMERCURY_TOKEN_THIRD={OTHER}\n")
    result, lines = startup(["--entities", str(reg), "--env-file", str(path)], capsys)
    registry, _ = result
    assert lines == [f"{PROG}: warning: --env-file: MERCURY_TOKEN_SHARED was not applied (NUL or an unassignable value); entities using it have no token"]
    fake = FakeMercury()

    def factory(token: str) -> MercuryClient:
        return MercuryClient(token, api_base=FAKE_API_BASE, transport=httpx.MockTransport(fake.handler))

    async with Client(build_server(registry, api_base=FAKE_API_BASE, client_factory=factory)) as client:
        entities = (await client.call_tool("list_entities", {})).structured_content["entities"]
        third = await client.call_tool("list_accounts", {"entity": "third"})
        alias = await client.call_tool("list_accounts", {"entity": "alias_a"})
    assert {e["entity"]: e["token_configured"] for e in entities} == {"alias_a": False, "alias_b": False, "third": True}
    assert not third.is_error and alias.is_error


def test_a_failed_assignment_leaves_the_other_entity_working_for_a_keepalive_ping(tmp_path: Path, monkeypatch, capsys):
    real = server_mod._assign
    monkeypatch.setattr(server_mod, "_assign", lambda n, v: (_ for _ in ()).throw(OSError()) if n == "MERCURY_TOKEN_ACME_MAIN" else real(n, v))
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN={TOKEN}\nMERCURY_TOKEN_ACME_OPS={OTHER}\n")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"accounts": [], "page": {"nextPage": None}})

    factory = lambda token, base: MercuryClient(token, api_base=FAKE_API_BASE, transport=httpx.MockTransport(handler))  # noqa: E731
    code = keepalive_mod.main(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], client_factory=factory)
    out = capsys.readouterr().out.splitlines()
    assert code == 1 and seen == [f"Bearer {OTHER}"]
    assert out[0].endswith("FAIL acme_main no token configured (MERCURY_TOKEN_ACME_MAIN unset)") and out[1].endswith("OK acme_ops HTTP 200")


# ---------------------------------------------------------------------------
# File-wide failures, mode and owner, held diagnostics (M4)
# ---------------------------------------------------------------------------


def test_malformed_utf8_anywhere_is_one_line_and_exit_2_even_with_a_mode_warning(tmp_path: Path, capsys):
    path = env_file(tmp_path, b"# comment \xff\nMERCURY_TOKEN_ACME_MAIN=x\n", mode=0o644)
    result, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert result == 2 and lines == [f"{PROG}: --env-file is not UTF-8 text ({path})"]
    assert "MERCURY_TOKEN_ACME_MAIN" not in os.environ


def test_a_path_with_a_control_character_prints_on_one_line(tmp_path: Path, capsys):
    odd = tmp_path / ("odd" + chr(10) + "name" + chr(0x1B) + ".env")
    odd.write_bytes(b"\xff\n")
    odd.chmod(0o600)
    result, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(odd)], capsys)
    assert result == 2 and len(lines) == 1 and "odd\\nname\\x1b.env" in lines[0]


class _Stat:
    """The real stat result with a chosen mode and owner; every other attribute is the real one."""

    def __init__(self, real: os.stat_result, mode: int, uid: int) -> None:
        self._real, self.st_mode, self.st_uid = real, 0o100000 | mode, uid

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _fake_fstat_for(path: Path, mode: int, uid: int) -> Callable[[int], Any]:
    """Patch only the env file's own descriptor (matched by device and inode); other callers see the real fstat."""
    target, real = os.stat(path), os.fstat

    def fstat(fd: int) -> Any:
        info = real(fd)
        if (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino):
            return _Stat(info, mode, uid)
        return info

    return fstat


@pytest.mark.parametrize(
    ("mode", "other_owner", "expected"),
    [(0o644, False, ["mode"]), (0o610, False, ["mode"]), (0o600, False, []), (0o400, False, []),
     (0o600, True, ["owner"]), (0o644, True, ["mode", "owner"])],
)
def test_mode_and_owner_are_checked_on_the_open_descriptor(mode: int, other_owner: bool, expected: list[str], tmp_path: Path, monkeypatch, capsys):
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN={TOKEN}\n")
    uid = os.geteuid() + (1 if other_owner else 0)
    monkeypatch.setattr(server_mod.os, "fstat", _fake_fstat_for(path, mode, uid))
    monkeypatch.setattr(server_mod, "_posix", lambda: True)
    _, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    mode_line = f"{PROG}: warning: --env-file {path} has group or other permission bits set (mode {mode:04o}); restrict it to its owner, for example chmod 600"
    owner_line = f"{PROG}: warning: --env-file {path} is owned by another user; use a private copy owned by the user that runs this server"
    assert lines == [{"mode": mode_line, "owner": owner_line}[k] for k in expected]


def test_no_mode_or_owner_check_off_posix(tmp_path: Path, monkeypatch, capsys):
    path = env_file(tmp_path, f"MERCURY_TOKEN_ACME_MAIN={TOKEN}\n", mode=0o644)
    monkeypatch.setattr(server_mod.os, "fstat", _fake_fstat_for(path, 0o666, os.geteuid() + 1))
    monkeypatch.setattr(server_mod, "_posix", lambda: False)
    _, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys)
    assert lines == []


PARSE_WARNING = 'MERCURY_TOKEN_ACME_MAIN="never closed\nMERCURY_TOKEN_ACME_OPS={OTHER}\nMERCURY_FOO=1\n'.format(OTHER=OTHER)


@pytest.mark.parametrize("keepalive", [False, True])
def test_parser_diagnostics_wait_for_the_registry_and_the_api_base(keepalive: bool, tmp_path: Path, monkeypatch, capsys, caplog):
    prog = "mercury-multiorg-mcp-keepalive" if keepalive else PROG
    path = env_file(tmp_path, PARSE_WARNING, mode=0o644)
    caplog.set_level(logging.WARNING)
    # A later unusable registry: one safe line, exit 2, no held warning.
    result, lines = startup(["--entities", str(tmp_path / "missing.yaml"), "--env-file", str(path)], capsys, prog=prog, keepalive=keepalive)
    assert result == 2 and lines == [f"{prog}: Entity registry file not found: {tmp_path / 'missing.yaml'}"]
    # An invalid API base, separately: the same.
    os.environ.pop("MERCURY_TOKEN_ACME_OPS", None)
    result, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path), "--api-base", "http://api.mercury.com"],
                            capsys, prog=prog, keepalive=keepalive)
    assert result == 2 and len(lines) == 1 and "https" in lines[0]
    assert "could not parse" not in caplog.text  # python-dotenv's own log record never reached a handler
    # A valid configuration: the held warnings print, the parser's names the starting line of the malformed record.
    os.environ.pop("MERCURY_TOKEN_ACME_OPS", None)
    result, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys, prog=prog, keepalive=keepalive)
    assert isinstance(result, tuple) and "MERCURY_FOO" not in "".join(lines)
    assert lines == [
        f"{prog}: warning: --env-file {path} has group or other permission bits set (mode 0644); restrict it to its owner, for example chmod 600",
        f"{prog}: {IGNORED_PREFIX}1 key",
        f"{prog}: warning: --env-file: python-dotenv could not parse statement starting at line 1",
    ]


def test_a_control_character_in_the_registry_path_is_safe_in_the_banner_and_in_errors(tmp_path: Path, monkeypatch, capsys):
    odd_dir = tmp_path / ("reg" + chr(0x1B) + "dir")
    odd_dir.mkdir()
    reg = registry_file(odd_dir)
    monkeypatch.setattr(server_mod.MCPServer, "run", lambda self, transport="stdio", **kw: None)
    assert server_mod.main(["--entities", str(reg)]) == 0
    err = capsys.readouterr().err
    banner = [line for line in err.splitlines() if "entities from" in line]
    assert len(banner) == 1 and "reg\\x1bdir" in banner[0] and chr(0x1B) not in err
    assert server_mod.main(["--entities", str(odd_dir / "missing.yaml")]) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "reg\\x1bdir" in err and chr(0x1B) not in err


def test_keepalive_names_the_documents_key_without_a_hint(tmp_path: Path, capsys):
    path = env_file(tmp_path, "MERCURY_ALLOW_DOCUMENTS=1\nMERCURY_API_BASE=https://api-sandbox.mercury.com\n")
    _, lines = startup(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)], capsys, prog="k", keepalive=True)
    assert lines == [f"k: {IGNORED_PREFIX}MERCURY_ALLOW_DOCUMENTS and MERCURY_API_BASE (use --api-base or the real environment)"]


def test_main_still_takes_the_documents_gate_from_the_real_environment_only(tmp_path: Path, monkeypatch, capsys):
    built: list[bool] = []
    monkeypatch.setattr(server_mod, "build_server", lambda registry, **kw: built.append(kw["allow_documents"]) or server_mod.MCPServer(name="x"))
    monkeypatch.setattr(server_mod.MCPServer, "run", lambda self, transport="stdio", **kw: None)
    path = env_file(tmp_path, "MERCURY_ALLOW_DOCUMENTS=1\n")
    server_mod.main(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)])
    monkeypatch.setenv("MERCURY_ALLOW_DOCUMENTS", "1")
    server_mod.main(["--entities", str(EXAMPLE_REGISTRY), "--env-file", str(path)])
    assert built == [False, True]


# ---------------------------------------------------------------------------
# Help text and docs
# ---------------------------------------------------------------------------


def test_help_text_of_both_clis(capsys):
    expected = (
        "Load token bindings (MERCURY_TOKEN_*) and the optional registry path (MERCURY_ENTITIES_FILE) from this dotenv "
        "file before resolving tokens. Values are literal (no ${VAR} expansion) and existing environment variables win. "
        "Other keys are ignored with a warning. Without this flag no dotenv file is read."
    )
    for parser in (server_mod._parse_args, keepalive_mod._parse_args):
        with pytest.raises(SystemExit):
            parser(["--help"])
        shown = " ".join(capsys.readouterr().out.split())
        assert expected in shown
        if parser is server_mod._parse_args:
            assert "MERCURY_ALLOW_DOCUMENTS=1 in the real environment is equivalent (an --env-file cannot set it)." in shown


def test_docs_describe_the_env_file_rules():
    assert (
        "Load `MERCURY_TOKEN_*` lines and optionally `MERCURY_ENTITIES_FILE` from this dotenv file before resolving tokens. "
        "Values are literal: dotenv quoting applies and `${VAR}` is not expanded. Existing environment variables win, even when empty."
    ) in README
    assert "`PYTHON_DOTENV_DISABLED` in the environment still turns the file off." in README
    assert "Keep the file private: owned by the user that runs the server, with no group or other permission bits (for example `chmod 600`)." in README
    assert "(real environment only; an `--env-file` cannot set it)" in README
    assert "A private dotenv file passed with `--env-file /private/path/mercury.env` avoids client-specific placeholder expansion." in README
    assert "or with `MERCURY_ALLOW_DOCUMENTS` set to a true value in its own environment" in " ".join(server_mod.INSTRUCTIONS.split())
    assert "Use an absolute path or ~/ ; ${HOME} is not expanded." in ENV_EXAMPLE
    assert "# an --env-file ignores them, with a warning." in ENV_EXAMPLE
    data = json.loads(SERVER_JSON.read_text(encoding="utf-8"))["packages"][0]
    args = {a["name"]: a["description"] for a in data["packageArguments"]}
    env = {e["name"]: e["description"] for e in data["environmentVariables"]}
    assert args["--env-file"].startswith("Optional private dotenv file. Only its MERCURY_TOKEN_* lines and MERCURY_ENTITIES_FILE are applied")
    assert env["MERCURY_API_BASE"].endswith("Read from the real environment only; an --env-file cannot set it.")
    assert env["MERCURY_ALLOW_DOCUMENTS"].endswith("Read from the real environment only; an --env-file cannot set it.")
    assert "`PYTHON_DOTENV_DISABLED` set to `1`, `true`, `t`, `yes` or `y` in any case turns the file off, while `0` leaves it on" in KEEPALIVE_DOC
