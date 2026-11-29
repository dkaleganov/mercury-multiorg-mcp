"""v0.1.9 (MER-05): token characters, keepalive isolation, fixed errors when a client cannot be set up.

Token literals use the suite's fake ``secret-token:mercury_test_fake_`` prefix,
which the repository's gitleaks rule does not match. Special characters are
built with ``chr()`` so the source stays ASCII.
"""

from __future__ import annotations

import asyncio
import io
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client

from mercury_multiorg_mcp import keepalive as keepalive_mod
from mercury_multiorg_mcp import server as server_mod
from mercury_multiorg_mcp.client import MercuryClient
from mercury_multiorg_mcp.errors import InvalidTokenError, MissingTokenError, sendable_token
from mercury_multiorg_mcp.registry import Registry
from mercury_multiorg_mcp.server import build_server

from .conftest import EXAMPLE_REGISTRY, FAKE_API_BASE, FakeMercury
from .test_tools import _error_text

ROOT = Path(__file__).resolve().parent.parent
README = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
KEEPALIVE_DOC = " ".join((ROOT / "docs" / "keepalive.md").read_text(encoding="utf-8").split())
TOOLS_DOC = " ".join((ROOT / "docs" / "tools.md").read_text(encoding="utf-8").split())

CANARY = "CANARY7Q"
GOOD = "secret-token:mercury_test_fake_ops_ZYXWVUTS9876"
QUOTE = chr(0x2019)  # a typographic apostrophe, as pasted from a document
BAD = f"secret-token:mercury_test_fake_main_{CANARY}{QUOTE}x"

INVALID_MESSAGE = (
    "Entity 'acme_main' has an API token this server will not send: environment variable MERCURY_TOKEN_ACME_MAIN "
    "contains a space, a control character or a non-ASCII character (for example a typographic quote). "
    "Copy the token into it again."
)
CHARACTER_WARNING = (
    "warning: entity 'acme_main': MERCURY_TOKEN_ACME_MAIN contains a space, a control character or a non-ASCII "
    "character; calls for this entity will fail until it is fixed"
)
KEEPALIVE_TOKEN_LINE = (
    "FAIL acme_main token in MERCURY_TOKEN_ACME_MAIN was not sent: it contains a space, a control character or a "
    "non-ASCII character"
)


@pytest.fixture
def registry() -> Registry:
    return Registry.from_path(EXAMPLE_REGISTRY)


@pytest.fixture
def tokens(monkeypatch: pytest.MonkeyPatch):
    def set_tokens(main: str | None, ops: str | None = GOOD) -> None:
        for name, value in (("MERCURY_TOKEN_ACME_MAIN", main), ("MERCURY_TOKEN_ACME_OPS", ops)):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)

    return set_tokens


# ---------------------------------------------------------------------------
# The send policy and its two entry points
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [f"tok{QUOTE}en", "tok en", "tok\ten", "tok\x00en", "tok\x7fen", "tok\x90en", "tok" + chr(0xA0) + "en", "tok" + chr(0x200B) + "en"],
)
def test_sendable_token_refuses_spaces_controls_and_non_ascii(bad: str):
    assert sendable_token(bad) is False


def test_sendable_token_trims_first_and_accepts_visible_ascii():
    assert sendable_token("  secret-token:mercury_test_fake_x!~{}  \n") is True
    assert sendable_token("".join(chr(c) for c in range(0x21, 0x7F))) is True


def test_a_blank_value_is_the_blank_check_not_the_character_check(registry: Registry):
    with pytest.raises(MissingTokenError):
        registry.resolve_token("acme_main", environ={"MERCURY_TOKEN_ACME_MAIN": "  \t "})


@pytest.mark.parametrize("bad", [BAD, f"secret-token:mercury_test_fake_{CANARY}\x00x", f"secret-token:mercury_test_fake_{CANARY} x"])
def test_resolve_token_raises_the_fixed_invalid_token_error(bad: str, registry: Registry):
    # NUL cannot live in the process environment, so the mapping is injected.
    with pytest.raises(InvalidTokenError) as info:
        registry.resolve_token("acme_main", environ={"MERCURY_TOKEN_ACME_MAIN": bad})
    assert str(info.value) == INVALID_MESSAGE
    assert info.value.entity == "acme_main" and info.value.token_env == "MERCURY_TOKEN_ACME_MAIN"
    assert CANARY not in str(info.value)


def test_token_status_still_means_set_and_not_blank(registry: Registry):
    assert registry.token_status("acme_main", environ={"MERCURY_TOKEN_ACME_MAIN": BAD}) is True
    assert registry.token_status("acme_main", environ={"MERCURY_TOKEN_ACME_MAIN": " "}) is False


def test_client_constructor_refuses_an_unsendable_token_with_a_fixed_message():
    for bad in (BAD, f"secret-token:mercury_test_fake_{CANARY}\tx"):
        with pytest.raises(ValueError) as info:
            MercuryClient(bad, api_base=FAKE_API_BASE)
        assert str(info.value) == "token contains a space, a control character or a non-ASCII character"
        assert CANARY not in str(info.value)


# ---------------------------------------------------------------------------
# Startup warnings
# ---------------------------------------------------------------------------


def test_character_warning_quotes_nothing_and_takes_precedence(registry: Registry):
    both = f"{CANARY}{QUOTE}no-prefix"
    assert registry.token_shape_warnings(environ={"MERCURY_TOKEN_ACME_MAIN": both}) == [CHARACTER_WARNING]
    prefix_only = "mercury_test_fake_noprefix_ABCD9876"
    assert registry.token_shape_warnings(environ={"MERCURY_TOKEN_ACME_MAIN": prefix_only}) == [
        "warning: entity 'acme_main': MERCURY_TOKEN_ACME_MAIN does not look like a Mercury API token "
        "(expected the documented 'secret-token:' prefix; value ends with ...9876)"
    ]
    assert registry.token_shape_warnings(environ={"MERCURY_TOKEN_ACME_MAIN": "ab1"}) == [
        "warning: entity 'acme_main': MERCURY_TOKEN_ACME_MAIN does not look like a Mercury API token "
        "(expected the documented 'secret-token:' prefix; value ends with ...ab1)"
    ]
    assert registry.token_shape_warnings(environ={"MERCURY_TOKEN_ACME_MAIN": GOOD, "MERCURY_TOKEN_ACME_OPS": "${OTHER}"}) == [
        "warning: entity 'acme_ops': MERCURY_TOKEN_ACME_OPS does not look like a Mercury API token "
        "(expected the documented 'secret-token:' prefix; value ends with ...HER})"
    ]


def test_server_cli_prints_one_character_warning_per_bad_entity(tokens, monkeypatch, capsys):
    tokens(BAD, ops=f"secret-token:mercury_test_fake_{CANARY} x")
    monkeypatch.setattr(server_mod.MCPServer, "run", lambda self, transport="stdio", **kw: None)
    assert server_mod.main(["--entities", str(EXAMPLE_REGISTRY)]) == 0
    out, err = capsys.readouterr()
    warnings = [line for line in err.splitlines() if "contains a space" in line]
    assert warnings == [f"mercury-multiorg-mcp: {CHARACTER_WARNING}", f"mercury-multiorg-mcp: {CHARACTER_WARNING.replace('acme_main', 'acme_ops').replace('ACME_MAIN', 'ACME_OPS')}"]
    assert CANARY not in out + err


# ---------------------------------------------------------------------------
# Server: fixed per-entity errors, the other entity keeps working
# ---------------------------------------------------------------------------


async def test_bad_token_gives_the_fixed_tool_error_and_the_other_entity_answers(tokens, registry, caplog):
    tokens(BAD)
    fake = FakeMercury()

    def factory(token: str) -> MercuryClient:
        return MercuryClient(token, api_base=FAKE_API_BASE, transport=httpx.MockTransport(fake.handler))

    caplog.set_level(logging.DEBUG)
    async with Client(build_server(registry, api_base=FAKE_API_BASE, client_factory=factory)) as client:
        bad = await client.call_tool("list_accounts", {"entity": "acme_main"})
        good = await client.call_tool("list_accounts", {"entity": "acme_ops"})
    assert _error_text(bad) == f"Error executing tool list_accounts: {INVALID_MESSAGE}"
    assert not good.is_error and good.structured_content["entity"] == "acme_ops"
    assert all(r.headers["Authorization"] == f"Bearer {GOOD}" for r in fake.requests) and fake.requests
    assert "Traceback" not in caplog.text and CANARY not in caplog.text


async def test_a_client_factory_that_raises_gives_the_fixed_set_up_error(tokens, registry, caplog):
    tokens(GOOD)

    def factory(token: str) -> MercuryClient:
        raise RuntimeError(f"factory exploded {CANARY} {token}")

    async with Client(build_server(registry, api_base=FAKE_API_BASE, client_factory=factory)) as client:
        res = await client.call_tool("list_accounts", {"entity": "acme_main"})
    assert _error_text(res) == "Error executing tool list_accounts: [acme_main] could not set up the Mercury client (RuntimeError)"
    assert CANARY not in caplog.text and "Traceback" not in caplog.text


async def test_the_default_factory_with_a_bad_token_is_the_fixed_resolver_error(tokens, registry):
    tokens(BAD)
    async with Client(build_server(registry, api_base=FAKE_API_BASE)) as client:
        res = await client.call_tool("get_org", {"entity": "acme_main"})
    assert _error_text(res) == f"Error executing tool get_org: {INVALID_MESSAGE}"


# ---------------------------------------------------------------------------
# Keepalive: each entity on its own
# ---------------------------------------------------------------------------


class Stub:
    """Records the Authorization header of every request and answers 200."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.authorization: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.authorization.append(request.headers["Authorization"])
        return httpx.Response(self.status, json={"accounts": [], "page": {"nextPage": None}})

    def factory(self, token: str, base: str) -> MercuryClient:
        return MercuryClient(token, api_base=FAKE_API_BASE, transport=httpx.MockTransport(self.handler))


def _keepalive(factory, capsys) -> tuple[int, list[str], str]:
    code = keepalive_mod.main(["--entities", str(EXAMPLE_REGISTRY)], client_factory=factory)
    out, err = capsys.readouterr()
    lines = [line.split(" ", 1)[1] for line in out.splitlines()]  # drop the timestamp
    return code, lines, out + err


def test_keepalive_bad_first_token_fails_alone_and_the_second_entity_is_pinged(tokens, capsys):
    tokens(BAD)
    stub = Stub()
    code, lines, streams = _keepalive(stub.factory, capsys)
    assert code == 1
    assert lines == [KEEPALIVE_TOKEN_LINE, "OK acme_ops HTTP 200"]
    assert stub.authorization == [f"Bearer {GOOD}"]  # one request, the second entity's token; none with the bad value
    assert "Traceback" not in streams and CANARY not in streams


def test_keepalive_bad_token_with_the_second_token_missing(tokens, capsys):
    tokens(BAD, ops=None)
    code, lines, _ = _keepalive(Stub().factory, capsys)
    assert code == 1
    assert lines == [KEEPALIVE_TOKEN_LINE, "FAIL acme_ops no token configured (MERCURY_TOKEN_ACME_OPS unset)"]


def test_keepalive_factory_failure_is_its_own_line(tokens, capsys):
    tokens("secret-token:mercury_test_fake_main_ABCDEFGH1234")
    stub = Stub()

    def factory(token: str, base: str) -> MercuryClient:
        if "main" in token:
            raise RuntimeError(f"boom {CANARY}")
        return stub.factory(token, base)

    code, lines, streams = _keepalive(factory, capsys)
    assert code == 1
    assert lines == ["FAIL acme_main could not set up the Mercury client (RuntimeError)", "OK acme_ops HTTP 200"]
    assert CANARY not in streams and "Traceback" not in streams


class Misbehaving:
    """A client stand-in whose ping or exit raises an unexpected exception."""

    def __init__(self, *, ping_error: BaseException | None = None, exit_error: BaseException | None = None) -> None:
        self.ping_error, self.exit_error = ping_error, exit_error

    async def __aenter__(self) -> Misbehaving:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self.exit_error is not None:
            raise self.exit_error

    async def ping(self) -> int:
        if self.ping_error is not None:
            raise self.ping_error
        return 200


@pytest.mark.parametrize(
    ("client", "line"),
    [
        (Misbehaving(ping_error=KeyError(CANARY)), "FAIL acme_main unexpected error (KeyError)"),
        (Misbehaving(exit_error=OSError(CANARY)), "FAIL acme_main unexpected error (OSError)"),
    ],
)
def test_keepalive_unexpected_errors_in_ping_or_exit_are_their_own_line(client: Misbehaving, line: str, tokens, capsys):
    tokens("secret-token:mercury_test_fake_main_ABCDEFGH1234")
    stub = Stub()
    factory = lambda token, base: client if "main" in token else stub.factory(token, base)  # noqa: E731
    code, lines, streams = _keepalive(factory, capsys)
    assert code == 1 and lines == [line, "OK acme_ops HTTP 200"]
    assert CANARY not in streams and "Traceback" not in streams


def test_keepalive_status_and_missing_token_lines_keep_their_text(tokens, capsys):
    tokens("secret-token:mercury_test_fake_main_ABCDEFGH1234", ops=None)
    code, lines, _ = _keepalive(Stub(status=401).factory, capsys)
    assert code == 1 and lines == ["FAIL acme_main HTTP 401", "FAIL acme_ops no token configured (MERCURY_TOKEN_ACME_OPS unset)"]
    tokens(None, ops=None)
    code, lines, _ = _keepalive(Stub().factory, capsys)
    assert code == 1 and lines == ["FAIL (no entity has a token configured; nothing to keep alive)"]


async def test_keepalive_cancellation_still_propagates(tokens, registry):
    tokens("secret-token:mercury_test_fake_main_ABCDEFGH1234")
    cancelled = Misbehaving(ping_error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await keepalive_mod._run(registry, lambda token, base: cancelled, FAKE_API_BASE, io.StringIO())
    interrupted = Misbehaving(ping_error=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        await keepalive_mod._touch("acme_main", registry, lambda token, base: interrupted, FAKE_API_BASE)


# ---------------------------------------------------------------------------
# Docs
# ---------------------------------------------------------------------------


def test_docs_describe_the_token_policy_and_keepalive_isolation():
    assert (
        "and when, after surrounding whitespace is trimmed, it contains a space, a control character or a non-ASCII "
        "character such as a pasted typographic quote. Such a token is never sent"
    ) in README
    assert "A value with both problems gets only the character warning." in README
    assert "`token_configured` means the variable is set and not blank; it does not check the token." in README
    assert "The run visits each entity in order and pings each one whose token resolves and whose client can be set up" in KEEPALIVE_DOC
    assert KEEPALIVE_TOKEN_LINE in KEEPALIVE_DOC
    assert "if no tokens exist, one aggregate failure line" in KEEPALIVE_DOC
    assert "`[<entity>] could not set up the Mercury client (<class>)`" in TOOLS_DOC
