"""v0.1.9 (MER-07, quick parts): statuses, nesting, numbers, digits, Retry-After, classify, report correctness.

Upstream bodies are written as raw JSON bytes: a Python float used to build a
fixture can erase a cent before the test starts. Money tokens in both result
forms are read with a decimal-aware decoder.
"""

from __future__ import annotations

import _pydecimal
import contextlib
import decimal
import hashlib
import io
import json
import math
import re
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pydantic_core
import pytest
from mcp import Client
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata

from mercury_multiorg_mcp import classify as classify_mod
from mercury_multiorg_mcp import client as client_mod
from mercury_multiorg_mcp import keepalive as keepalive_mod
from mercury_multiorg_mcp import server as server_mod
from mercury_multiorg_mcp.classify import (
    TOTAL_NOT_EXACT,
    _year_of,
    classify,
    summarize,
    to_cents,
    unclassified_amount_not_exact,
)
from mercury_multiorg_mcp.client import MercuryClient
from mercury_multiorg_mcp.errors import ExactValueError, MercuryAPIError
from mercury_multiorg_mcp.exact import ExactReal
from mercury_multiorg_mcp.projections import project_event, url_fingerprint
from mercury_multiorg_mcp.registry import Registry
from mercury_multiorg_mcp.server import build_server

from .conftest import EXAMPLE_REGISTRY, FAKE_API_BASE, FAKE_PDF, FAKE_TOKEN_MAIN, FakeMercury, load_fixture
from .test_external_review_v012 import _CALLS
from .test_tools import _error_text

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
TOOLS_DOC = " ".join((ROOT / "docs" / "tools.md").read_text(encoding="utf-8").split())
README = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())


# ---------------------------------------------------------------------------
# Helpers: raw JSON bodies, a tracking stream, an in-process server
# ---------------------------------------------------------------------------


def q(text: str) -> str:
    return json.dumps(text)


def obj(**members: str) -> str:
    """A JSON object from already-encoded member texts, in order."""
    return "{" + ", ".join(f"{q(k)}: {v}" for k, v in members.items()) + "}"


def page(key: str, rows: list[str], next_page: str | None = None) -> str:
    nxt = q(next_page) if next_page else "null"
    return f'{{{q(key)}: [{", ".join(rows)}], "page": {{"nextPage": {nxt}, "previousPage": null}}}}'


def pay(amount: str, *, id: str | None = "", cid: str | None = None, name: str | None = None, kind: str = "outgoingPayment",
        status: str = "sent", posted: str | None = "2026-03-01T00:00:00Z", **extra: str) -> str:
    """A transaction row; ``amount`` and ``extra`` values are JSON texts. ``id=None`` omits the id."""
    members: dict[str, str] = {}
    if id is not None:
        members["id"] = q(id)
    members["kind"] = q(kind)
    members["status"] = q(status)
    if posted is not None:
        members["postedAt"] = q(posted)
    members["amount"] = amount
    if cid is not None:
        members["counterpartyId"] = q(cid)
    if name is not None:
        members["counterpartyName"] = q(name)
    members.update(extra)
    return obj(**members)


def body(text: str, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, content=text.encode("utf-8"), headers={"Content-Type": "application/json", **headers})


def decode(text: str) -> Any:
    """Rows as the client's own decoder produces them (exact reals), for producer-level tests."""
    return json.loads(text, parse_float=client_mod._exact_real, parse_constant=client_mod._reject_constant)


def rows(*texts: str) -> list[dict[str, Any]]:
    return decode("[" + ", ".join(texts) + "]")


async def _no_sleep(_: float) -> None:
    return None


def raw_client(handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> MercuryClient:
    return MercuryClient(FAKE_TOKEN_MAIN, api_base=FAKE_API_BASE, transport=httpx.MockTransport(handler), sleep=_no_sleep, **kw)


@contextlib.asynccontextmanager
async def serve(handler: Callable[[httpx.Request], httpx.Response], *, allow_documents: bool = False) -> AsyncIterator[Client]:
    def factory(token: str) -> MercuryClient:
        return MercuryClient(token, api_base=FAKE_API_BASE, transport=httpx.MockTransport(handler), sleep=_no_sleep)

    server = build_server(
        Registry.from_path(EXAMPLE_REGISTRY), api_base=FAKE_API_BASE, client_factory=factory, allow_documents=allow_documents
    )
    async with Client(server) as client:
        yield client


def report_handler(txn_rows: list[str], recipient_rows: list[str] = ()) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/transactions":
            return body(page("transactions", txn_rows))
        if request.url.path == "/api/v1/recipients":
            return body(page("recipients", list(recipient_rows)))
        return body('{"message": "no route"}', 404)

    return handler


async def report(client: Client, threshold: float = 10) -> Any:
    return await client.call_tool("reportable_totals", {"entity": "acme_main", "year": 2026, "threshold": threshold})


def both_forms(res: Any) -> tuple[Any, Any]:
    """(text block, structuredContent), each decoded with reals as Decimal; the structured form as the SDK writes it."""
    text = json.loads(res.content[0].text, parse_float=Decimal)
    structured = json.loads(pydantic_core.to_json(res.structured_content), parse_float=Decimal)
    return text, structured


def ordered(value: Any) -> Any:
    """Dicts as ordered pairs, so equality also checks recursive key order."""
    if isinstance(value, dict):
        return [(k, ordered(v)) for k, v in value.items()]
    if isinstance(value, list):
        return [ordered(v) for v in value]
    return value


def agreed(res: Any) -> Any:
    assert not res.is_error, _error_text(res)
    text, structured = both_forms(res)
    assert ordered(text) == ordered(structured)
    return text


TOOL_TOTAL_ERROR = f"Error executing tool reportable_totals: [acme_main] {TOTAL_NOT_EXACT}"


class TrackingStream(httpx.AsyncByteStream):
    """A response body that records reads and closing."""

    def __init__(self, data: bytes) -> None:
        self.data, self.reads, self.closed = data, 0, False

    async def __aiter__(self):
        self.reads += 1
        yield self.data

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Status: only 2xx is success; a redirect is never followed
# ---------------------------------------------------------------------------


class Redirecting:
    """Answers every request with one status, a Location on a second loopback host, and a tracked body."""

    def __init__(self, status: int = 302, content_type: str = "application/json", data: bytes = b'{"accounts": []}') -> None:
        self.status, self.content_type, self.data = status, content_type, data
        self.requests: list[httpx.Request] = []
        self.streams: list[TrackingStream] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        stream = TrackingStream(self.data)
        self.streams.append(stream)
        headers = {"Location": "http://127.0.0.2:9/elsewhere", "Content-Type": self.content_type}
        return httpx.Response(self.status, headers=headers, stream=stream)

    def assert_refused_unread(self) -> None:
        assert len(self.requests) == 1  # no request follows the redirect, to either host
        assert self.streams[0].reads == 0 and self.streams[0].closed is True


async def test_302_on_get_is_refused_with_the_redirect_hint_unread_and_closed():
    upstream = Redirecting()
    async with raw_client(upstream) as c:
        with pytest.raises(MercuryAPIError) as info:
            await c.get_organization()
    assert str(info.value) == "Mercury returned HTTP 302 for GET /organization: redirect, not followed"
    assert info.value.status_code == 302
    upstream.assert_refused_unread()


async def test_302_typed_pdf_with_a_pdf_body_is_refused_on_download():
    upstream = Redirecting(content_type="application/pdf", data=FAKE_PDF)
    async with raw_client(upstream) as c:
        with pytest.raises(MercuryAPIError) as info:
            await c.get_statement_pdf("s1")
    assert str(info.value) == "Mercury returned HTTP 302 for GET /statements/{id}/pdf: redirect, not followed"
    assert info.value.status_code == 302
    upstream.assert_refused_unread()


async def test_302_on_the_invoice_pdf_id_path_does_not_try_the_slug():
    upstream = Redirecting(content_type="application/pdf", data=FAKE_PDF)
    async with raw_client(upstream) as c:
        with pytest.raises(MercuryAPIError) as info:
            await c.get_invoice_pdf("inv1")
    assert info.value.status_code == 302 and "redirect, not followed" in str(info.value)
    upstream.assert_refused_unread()  # the 404-only slug fallback never runs


async def _keepalive_lines(upstream: Redirecting) -> tuple[int, list[str]]:
    out = io.StringIO()
    code = await keepalive_mod._run(Registry.from_path(EXAMPLE_REGISTRY), lambda token, base: raw_client(upstream), FAKE_API_BASE, out)
    return code, out.getvalue().splitlines()


async def test_302_on_ping_is_refused_and_the_keepalive_prints_the_status(env_tokens):
    upstream = Redirecting()
    async with raw_client(upstream) as c:
        with pytest.raises(MercuryAPIError) as info:
            await c.ping()
    assert info.value.status_code == 302 and str(info.value).endswith(": redirect, not followed")
    upstream.assert_refused_unread()

    keepalive_upstream = Redirecting()
    code, lines = await _keepalive_lines(keepalive_upstream)
    assert code == 1
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z FAIL acme_main HTTP 302", lines[0])
    keepalive_upstream.assert_refused_unread()


async def test_307_reaching_the_application_names_307_in_the_tool_error_and_keepalive_line(env_tokens):
    upstream = Redirecting(status=307)
    async with serve(upstream) as client:
        res = await client.call_tool("list_accounts", {"entity": "acme_main"})
    assert _error_text(res) == (
        "Error executing tool list_accounts: [acme_main] Mercury returned HTTP 307 for GET /accounts: redirect, not followed"
    )
    upstream.assert_refused_unread()
    _, lines = await _keepalive_lines(Redirecting(status=307))
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z FAIL acme_main HTTP 307", lines[0])


async def test_any_2xx_succeeds_and_other_statuses_fail():
    async with raw_client(lambda r: body('{"organization": {"id": "o1"}}', status=299)) as c:
        assert (await c.get_organization())["id"] == "o1"
    async with raw_client(lambda r: httpx.Response(199, content=b"{}")) as c:
        with pytest.raises(MercuryAPIError, match=r"^Mercury returned HTTP 199 for GET /organization$"):
            await c.get_organization()
    async with raw_client(lambda r: body("{}", status=401)) as c:
        with pytest.raises(MercuryAPIError, match="token rejected"):
            await c.get_organization()
    async with raw_client(lambda r: body("{}", status=404)) as c:
        with pytest.raises(MercuryAPIError, match=": not found$"):
            await c.get_organization()


# ---------------------------------------------------------------------------
# Nesting: the parser's error and the awaited operation's backstop
# ---------------------------------------------------------------------------


def _raise_recursion(*args: Any, **kwargs: Any) -> Any:
    raise RecursionError("maximum recursion depth exceeded")


async def test_parser_depth_failure_is_a_fixed_client_error(monkeypatch):
    monkeypatch.setattr(client_mod, "json", SimpleNamespace(loads=_raise_recursion))
    async with raw_client(lambda r: body('{"organization": {}}')) as c:
        with pytest.raises(MercuryAPIError) as info:
            await c.get_organization()
    assert str(info.value) == "GET /organization returned JSON nested too deeply to parse"
    assert info.value.__suppress_context__ is True


async def test_parser_depth_failure_through_the_tool_has_no_traceback(env_tokens, monkeypatch, caplog):
    monkeypatch.setattr(client_mod, "json", SimpleNamespace(loads=_raise_recursion))
    async with serve(lambda r: body('{"organization": {}}')) as client:
        res = await client.call_tool("get_org", {"entity": "acme_main"})
    assert _error_text(res) == "Error executing tool get_org: [acme_main] GET /organization returned JSON nested too deeply to parse"
    assert "Traceback" not in caplog.text


async def test_a_really_deep_body_is_the_same_fixed_error():
    async with raw_client(lambda r: body("[" * 200_000 + "]" * 200_000)) as c:
        with pytest.raises(MercuryAPIError, match="returned JSON nested too deeply to parse"):
            await c._get("/organization")


async def test_depth_failure_in_the_duplicate_comparison_is_the_awaited_operation_error(env_tokens, monkeypatch, caplog):
    monkeypatch.setattr(client_mod, "_same_json", _raise_recursion)
    row = '{"id": "a1", "name": "Ops"}'
    async with serve(lambda r: body(page("accounts", [row, row]))) as client:
        res = await client.call_tool("list_accounts", {"entity": "acme_main"})
    assert _error_text(res) == "Error executing tool list_accounts: [acme_main] the response was nested too deeply to process"
    assert "Traceback" not in caplog.text


# ---------------------------------------------------------------------------
# Numbers: non-finite and out-of-range reals are refused; exact values kept
# ---------------------------------------------------------------------------

NOT_FINITE = "GET /organization returned a number that is not finite (NaN, Infinity or out of range)"


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
@pytest.mark.anyio
async def test_non_finite_numbers_anywhere_in_a_body_are_refused(token: str, env_tokens):
    text = '{"organization": {"id": "o1", "unprojected": {"deep": [%s]}}}' % token
    async with raw_client(lambda r: body(text)) as c:
        with pytest.raises(MercuryAPIError) as info:
            await c.get_organization()
    assert str(info.value) == NOT_FINITE and info.value.__suppress_context__ is True
    async with serve(lambda r: body(text)) as client:
        res = await client.call_tool("get_org", {"entity": "acme_main"})
    assert _error_text(res) == f"Error executing tool get_org: [acme_main] {NOT_FINITE}"


async def test_finite_numbers_integers_and_quoted_strings_keep_their_types():
    text = '{"organization": {"a": 1e308, "b": 7, "c": 123456789012345678901234567890, "d": "NaN", "e": [0.5, 2]}}'
    async with raw_client(lambda r: body(text)) as c:
        org = await c.get_organization()
    assert type(org["a"]) is float and org["a"] == 1e308
    assert type(org["b"]) is int and type(org["c"]) is int and org["c"] == 123456789012345678901234567890
    assert org["d"] == "NaN" and [type(v) for v in org["e"]] == [float, int]


@pytest.mark.parametrize("token", ["1e-9999999999999999999", "-1e-9999999999999999999", "0e99999999999999999999"])
@pytest.mark.parametrize("ambient_traps", [True, False])
@pytest.mark.anyio
async def test_reals_beyond_the_exact_decimal_limits_are_refused(token: str, ambient_traps: bool):
    text = '{"organization": {"id": "o1", "dropped": {"x": %s}}}' % token
    with decimal.localcontext() as ctx:
        ctx.traps[decimal.InvalidOperation] = ambient_traps
        async with raw_client(lambda r: body(text)) as c:
            with pytest.raises(MercuryAPIError) as info:
                await c.get_organization()
    assert str(info.value) == NOT_FINITE


def test_the_locked_decimal_constructor_is_the_c_implementation():
    import _decimal

    assert client_mod._DECIMAL is decimal and decimal.Decimal is _decimal.Decimal


async def test_a_constructor_local_value_error_maps_to_the_fixed_number_error(monkeypatch):
    def refuse(token: str) -> Decimal:
        raise ValueError("exceeds the limit for integer string conversion")

    stand_in = SimpleNamespace(
        Decimal=refuse, localcontext=decimal.localcontext, Context=decimal.Context, InvalidOperation=decimal.InvalidOperation
    )
    monkeypatch.setattr(client_mod, "_DECIMAL", stand_in)
    async with raw_client(lambda r: body('{"organization": {"x": 1.5}}')) as c:
        with pytest.raises(MercuryAPIError) as info:
            await c.get_organization()
    assert str(info.value) == NOT_FINITE


@pytest.mark.parametrize("ambient_traps", [True, False])
@pytest.mark.anyio
async def test_with_the_python_decimal_fallback_selected_the_policy_follows_the_constructor(monkeypatch, ambient_traps: bool):
    monkeypatch.setattr(client_mod, "_DECIMAL", _pydecimal)
    with _pydecimal.localcontext() as ctx:
        ctx.traps[_pydecimal.InvalidOperation] = ambient_traps
        literals = '{"organization": {"a": 1e-9999999999999999999, "b": -1e-9999999999999999999, "c": 0e99999999999999999999}}'
        async with raw_client(lambda r: body(literals)) as c:
            data = await c._get_json("/organization")
        assert all(isinstance(v, ExactReal) for v in data["organization"].values())  # constructible here
        huge = '{"organization": {"a": 1e%s}}' % ("9" * 4301)
        async with raw_client(lambda r: body(huge)) as c:
            with pytest.raises(MercuryAPIError) as info:
                await c.get_organization()
        assert str(info.value) == NOT_FINITE  # the fallback's ValueError, mapped


async def test_tiny_reals_keep_their_sign_and_a_nonzero_exact_value():
    async with raw_client(lambda r: body('{"organization": {"p": 1e-400, "n": -1e-400}}')) as c:
        org = (await c._get_json("/organization"))["organization"]
    assert org["p"] == 0.0 and math.copysign(1, org["p"]) == 1 and org["p"].exact == Decimal("1E-400")
    assert org["n"] == 0.0 and math.copysign(1, org["n"]) == -1 and org["n"].exact == Decimal("-1E-400")


async def test_shifted_spellings_of_one_value_are_duplicates_and_different_values_conflict():
    same = page("accounts", ['{"id": "a1", "x": 1e-400}', '{"id": "a1", "x": 0.1e-399}', '{"id": "a1", "x": 10e-401}'])
    async with raw_client(lambda r: body(same)) as c:
        got = await c.list_accounts()
    assert len(got) == 1 and got.duplicates_dropped == 2
    differ = page("accounts", ['{"id": "a1", "x": 1e-400}', '{"id": "a1", "x": 2e-400}'])
    async with raw_client(lambda r: body(differ)) as c:
        with pytest.raises(MercuryAPIError, match="conflicting duplicate rows"):
            await c.list_accounts()


def _assert_plain_numbers(value: Any, where: str) -> None:
    """Every number is exactly an int or a float (booleans aside); nothing private leaks."""
    stack = [(value, where)]
    while stack:
        node, path = stack.pop()
        if isinstance(node, dict):
            stack.extend((v, f"{path}.{k}") for k, v in node.items())
        elif isinstance(node, list):
            stack.extend((v, f"{path}[{i}]") for i, v in enumerate(node))
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            assert type(node) in (int, float), path


def _strict_json(text: str) -> Any:
    def refuse(name: str) -> Any:
        raise AssertionError(f"non-standard JSON constant {name}")

    return json.loads(text, parse_constant=refuse)


async def test_every_tool_result_holds_plain_numbers_before_and_after_sdk_conversion(mcp_client: Client, fake_api: FakeMercury, monkeypatch):
    seen: list[Any] = []
    original = FuncMetadata.convert_result

    def spy(self: FuncMetadata, result: Any) -> Any:
        seen.append(result)
        return original(self, result)

    monkeypatch.setattr(FuncMetadata, "convert_result", spy)
    calls = {**{name: {"entity": "acme_main", **args} for name, args in _CALLS.items()}, "list_entities": {}, "server_info": {}}
    assert len(calls) == 24
    for name, args in calls.items():
        fake_api.transactions = load_fixture("transactions_1099_2026.json")["transactions"] if name == "reportable_totals" else None
        seen.clear()
        res = await mcp_client.call_tool(name, args)
        assert not res.is_error, (name, _error_text(res))
        assert len(seen) == 1 and isinstance(seen[0], dict), name
        _assert_plain_numbers(seen[0], f"{name}:dict")
        _assert_plain_numbers(_strict_json(res.content[0].text), f"{name}:text")
        _assert_plain_numbers(res.structured_content, f"{name}:structured")


async def test_direct_client_returns_hold_plain_floats_throughout():
    real = '"unprojected": {"deep": [2.5, {"x": 3.25}], "n": 4}'

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/api/v1/accounts":
            if request.url.params.get("start_after"):
                return body(page("accounts", ['{"id": "a1", "availableBalance": 1.5}', '{"id": "a2", "availableBalance": 1234.5678901234567890123, %s}' % real]))
            return body(page("accounts", ['{"id": "a1", "availableBalance": 1.5}'], next_page="a1"))
        if p == "/api/v1/organization":
            return body('{"organization": {"id": "o1", %s}}' % real)
        if p == "/api/v1/cards/c1":
            return body('{"id": "c1", "spendLimit": {"amountCents": 1.5}, %s}' % real)
        if p == "/api/v1/ar/invoices/i1":
            return body('{"id": "i1", "amount": 10.25, "lineItems": [{"unitPrice": 0.1}], %s}' % real)
        if p == "/api/v1/credit":
            return body('{"accounts": [{"id": "cr1", "currentBalance": -0.5, %s}]}' % real)
        if p == "/api/v1/ar/invoices/i1/attachments":
            return body('{"attachments": [{"id": "f1", "size": 1.5, %s}]}' % real)
        if p == "/api/v1/treasury/t1/transactions":
            if request.url.params.get("cursor"):
                return body('{"transactions": [{"id": "tt2", "amount": 0.3, %s}], "cursor": null}' % real)
            return body('{"transactions": [{"id": "tt1", "amount": 0.2}, {"id": "tt1", "amount": 0.2}], "cursor": 1}')
        return body("{}", 404)

    async with raw_client(handler) as c:
        accounts = await c.list_accounts()
        results = {
            "id_cursor": accounts,
            "single_org": await c.get_organization(),
            "single_card": await c.get_card("c1"),
            "single_invoice": await c.get_invoice("i1"),
            "nonpaginated_credit": await c.list_credit_accounts(),
            "nonpaginated_attachments": await c.list_invoice_attachments("i1"),
            "integer_cursor": await c.list_treasury_transactions("t1", limit=None),
        }
    for label, value in results.items():
        _assert_plain_numbers(value, label)
    assert type(accounts).__name__ == "RowList" and accounts.duplicates_dropped == 1
    assert accounts[1]["availableBalance"] == float("1234.5678901234567890123")  # a wire real's float is float(token)
    assert type(results["integer_cursor"]).__name__ == "RowList" and results["integer_cursor"].duplicates_dropped == 1


# ---------------------------------------------------------------------------
# Content-Length at the reader boundary; years; Retry-After
# ---------------------------------------------------------------------------


async def _read(declared: bytes | None, data: bytes, max_bytes: int = 50) -> tuple[Any, TrackingStream]:
    stream = TrackingStream(data)
    headers = [] if declared is None else [(b"Content-Length", declared)]
    resp = httpx.Response(200, headers=headers, stream=stream)
    async with raw_client(lambda r: body("{}")) as c:
        try:
            return await c._read_body(resp, max_bytes, "GET /x", "/x"), stream
        except MercuryAPIError as exc:
            return exc, stream


@pytest.mark.parametrize(
    ("declared", "refused"),
    [(b"49", False), (b"50", False), (b"51", True), (b"0000051", True), (b"000050", False), (b"0", False),
     (b"1" + b"0" * 4300, True)],
)
@pytest.mark.anyio
async def test_declared_length_is_compared_as_ascii_digits(declared: bytes, refused: bool):
    out, stream = await _read(declared, b"x" * 10)
    if refused:
        assert isinstance(out, MercuryAPIError) and str(out) == "GET /x declares a length above the 50-byte limit"
        assert stream.reads == 0 and stream.closed is True  # refused before any read
        assert declared.decode() not in str(out)
    else:
        assert out == b"x" * 10 and stream.closed is True


@pytest.mark.parametrize("declared", ["\u0665\u0661", "\u2075\u00b9", "\u0669\u0669\u0669", "+51", "51, 51", ""])
@pytest.mark.anyio
async def test_non_ascii_or_malformed_lengths_are_ignored_and_the_stream_cap_applies(declared: str):
    raw = declared.encode("utf-8")
    out, stream = await _read(raw, b"x" * 10)
    assert out == b"x" * 10  # small body succeeds with the header ignored
    out, stream = await _read(raw, b"x" * 100)
    assert isinstance(out, MercuryAPIError) and str(out) == "GET /x exceeded the 50-byte limit while downloading"
    assert stream.closed is True


def test_year_needs_four_ascii_digits():
    assert _year_of("2026-03-01T00:00:00Z") == 2026
    assert _year_of("\u00b2\u2070\u00b2\u2076-03-01") is None  # superscript digits
    assert _year_of("\u0662\u0660\u0662\u0666-03-01") is None  # Arabic-Indic digits, which int() would convert


@pytest.mark.parametrize(
    ("header", "expected"),
    [("-5", 0.0), ("-inf", 0.0), ("0", 0.0), ("inf", 60.0), ("1e9", 60.0), ("61", 60.0), ("30", 30.0)],
)
@pytest.mark.parametrize("attempt", [0, 1, 2, 3])
def test_retry_after_is_clamped_to_zero_through_sixty(header: str, expected: float, attempt: int, monkeypatch):
    monkeypatch.setattr(client_mod.random, "uniform", lambda a, b: 0.125)
    assert MercuryClient._backoff_seconds(httpx.Response(429, headers={"Retry-After": header}), attempt) == expected


@pytest.mark.parametrize("header", ["nan", "NaN", "Wed, 21 Oct 2026 07:28:00 GMT"])
@pytest.mark.parametrize("attempt", [0, 1, 2, 3])
def test_nan_and_dates_take_the_finite_fallback(header: str, attempt: int, monkeypatch):
    monkeypatch.setattr(client_mod.random, "uniform", lambda a, b: 0.125)
    assert MercuryClient._backoff_seconds(httpx.Response(429, headers={"Retry-After": header}), attempt) == min(0.5 * 2**attempt, 16) + 0.125


async def test_the_retry_path_sleeps_the_clamped_values(monkeypatch):
    monkeypatch.setattr(client_mod.random, "uniform", lambda a, b: 0.125)
    values = iter(["-5", "inf", "nan", "30"])
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nxt = next(values, None)
        if nxt is None:
            return body('{"organization": {"id": "o1"}}')
        return httpx.Response(429, headers={"Retry-After": nxt})

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    client = MercuryClient(FAKE_TOKEN_MAIN, api_base=FAKE_API_BASE, transport=httpx.MockTransport(handler), sleep=sleep, max_retries=4)
    async with client:
        assert (await client.get_organization())["id"] == "o1"
    assert slept == [0.0, 60.0, 0.5 * 2**2 + 0.125, 30.0]


# ---------------------------------------------------------------------------
# Classify: non-string kind and status, non-finite amounts, order of checks
# ---------------------------------------------------------------------------


def test_classifier_labels_for_malformed_rows():
    base = {"postedAt": "2026-03-01T00:00:00Z", "status": "sent", "amount": -5}
    assert classify({**base, "kind": ["outgoingPayment"]}).label == "unknown_kind"
    assert classify({**base, "kind": "outgoingPayment", "status": ["sent"]}).label == "not_settled:None"
    for amount in ("NaN", "Infinity", "sNaN", "-Infinity"):
        assert classify({**base, "kind": "outgoingPayment", "amount": amount}).label == "amount_missing"
        assert to_cents(amount) is None
    assert classify({**base, "kind": "wireFee", "amount": "NaN"}).label == "bank_fee"  # excluded kind first


async def test_malformed_rows_land_in_unclassified_or_excluded_through_the_tool(env_tokens):
    txns = [
        pay("-5", id="k1", kind="x", **{}).replace('"kind": "x"', '"kind": ["outgoingPayment"]'),
        pay("-6", id="s1").replace('"status": "sent"', '"status": ["sent"]'),
        pay('"NaN"', id="n1"),
        pay('"Infinity"', id="n2"),
        pay('"sNaN"', id="n3"),
        pay('"NaN"', id="o1", posted="2025-12-31T00:00:00Z"),
        pay('"NaN"', id="f1", kind="wireFee"),
        pay("-12.34", id="v1", cid="p1", name="Northwind"),
    ]
    async with serve(report_handler(txns)) as client:
        data = agreed(await report(client))
    by_id = {row["id"]: row for row in data["unclassified"]}
    assert by_id["k1"]["reason"] == "kind None is not in the classification table" and by_id["k1"]["amount"] == -5
    assert [by_id[i]["amount"] for i in ("n1", "n2", "n3")] == ["NaN", "Infinity", "sNaN"]
    assert {by_id[i]["reason"] for i in ("n1", "n2", "n3")} == {"transaction has no usable amount"}
    assert data["totals"]["unclassified_count"] == 4
    ex = data["excluded_summary"]
    assert ex["not_settled:None"] == {"count": 1, "amount": Decimal("-6.0")}
    assert ex["outside_year"] == {"count": 1, "amount": Decimal("0.0")}
    assert ex["bank_fee"] == {"count": 1, "amount": Decimal("0.0")}
    assert data["totals"]["reportable_total"] == Decimal("12.34") and data["recipients"][0]["total"] == Decimal("12.34")


# ---------------------------------------------------------------------------
# Source numeric truth (B3): a nonzero number whose float is zero is true
# ---------------------------------------------------------------------------


async def test_posted_at_tiny_number_is_a_present_unusable_date(env_tokens):
    tiny = pay("-12", id="t1", cid="p1", posted=None, postedAt="1e-400", createdAt=q("2026-03-01T00:00:00Z"))
    async with serve(report_handler([tiny])) as client:
        data = agreed(await report(client))
    assert data["excluded_summary"]["outside_year"] == {"count": 1, "amount": Decimal("-12.0")}
    assert data["totals"]["reportable_total"] == Decimal("0.0") and data["recipients"] == []
    zero = pay("-12", id="t1", cid="p1", posted=None, postedAt="0", createdAt=q("2026-03-01T00:00:00Z"))
    async with serve(report_handler([zero])) as client:
        data = agreed(await report(client))
    assert data["totals"]["reportable_total"] == Decimal("12.0") and data["date_basis"]["fallback_to_createdAt_count"] == 1


@pytest.mark.parametrize(
    ("extra", "method"),
    [
        ({"details": '{"electronicRoutingInfo": 1e-400}'}, "ach"),
        ({"details": '{"electronicRoutingInfo": 0}'}, "unknown"),
        ({"checkNumber": "1e-400"}, "check"),
        ({"checkNumber": "0"}, "unknown"),
        ({"checkNumber": "0.0"}, "unknown"),
    ],
)
@pytest.mark.anyio
async def test_method_branches_follow_source_numeric_truth(extra: dict[str, str], method: str, env_tokens):
    async with serve(report_handler([pay("-12", id="t1", cid="p1", **extra)])) as client:
        data = agreed(await report(client))
    assert list(data["recipients"][0]["by_method"]) == [method]


# ---------------------------------------------------------------------------
# Webhooks and raw-value guards
# ---------------------------------------------------------------------------


async def test_url_fingerprint_is_null_when_the_url_cannot_be_hashed(env_tokens):
    supplementary = "https://hooks.example/\U0001f600"
    hooks = [
        '{"id": "w1", "status": "active"}',
        '{"id": "w2", "status": "active", "url": ""}',
        '{"id": "w3", "status": "active", "url": 42}',
        '{"id": "w4", "status": "active", "url": "https://hooks.example/\\ud800"}',
        '{"id": "w5", "status": "active", "url": "https://hooks.example/p"}',
        '{"id": "w6", "status": "active", "url": %s}' % json.dumps(supplementary),
    ]
    async with serve(lambda r: body(page("webhooks", hooks))) as client:
        res = await client.call_tool("list_webhooks", {"entity": "acme_main"})
    data = agreed(res)
    fp = {h["id"]: h["url_fingerprint"] for h in data["webhooks"]}
    assert all("url_fingerprint" in h for h in data["webhooks"])
    assert fp["w1"] is fp["w2"] is fp["w3"] is fp["w4"] is None
    assert fp["w5"] == hashlib.sha256(b"https://hooks.example/p").hexdigest()[:8]
    assert fp["w6"] == hashlib.sha256(supplementary.encode("utf-8")).hexdigest()[:8]
    assert "hooks.example" not in res.content[0].text
    assert url_fingerprint(json.loads('"https://x.example/\\ud800"')) is None


class CountingList(list):
    """A list stand-in that counts text conversions."""

    conversions = 0

    def __str__(self) -> str:
        CountingList.conversions += 1
        return "counted"

    __repr__ = __str__

    def __format__(self, spec: str) -> str:
        CountingList.conversions += 1
        return "counted"


def test_container_amount_and_resource_type_are_never_converted_to_text():
    CountingList.conversions = 0
    report_out = summarize([{"id": "t1", "kind": "outgoingPayment", "status": "sent", "postedAt": "2026-03-01", "amount": CountingList([1])}],
                           year=2026, threshold=10)
    assert report_out["unclassified"][0]["reason"] == "transaction has no usable amount"
    assert report_out["unclassified"][0]["amount"] is None
    assert to_cents(CountingList()) is None
    discarded = project_event({"id": "e1", "resourceType": CountingList(), "mergePatch": {"amount": 1}, "previousValues": None})
    assert discarded["mergePatch"] is None and discarded["previousValues"] is None and discarded["patchOmitted"] is True
    quiet = project_event({"id": "e2", "resourceType": CountingList(), "mergePatch": None})
    assert quiet["mergePatch"] is None and quiet["previousValues"] is None and "patchOmitted" not in quiet
    assert CountingList.conversions == 0


def test_deeply_nested_amount_and_resource_type_raise_nothing():
    deep: list[Any] = []
    for _ in range(100_000):
        deep = [deep]
    out = summarize([{"id": "t1", "kind": "outgoingPayment", "status": "sent", "postedAt": "2026-03-01", "amount": deep}], year=2026, threshold=10)
    assert out["unclassified"][0]["reason"] == "transaction has no usable amount"
    event = project_event({"id": "e1", "resourceType": deep, "mergePatch": {"x": 1}})
    assert event["mergePatch"] is None and event["patchOmitted"] is True


# ---------------------------------------------------------------------------
# D16 outcome table, from raw JSON bytes
# ---------------------------------------------------------------------------


async def test_two_large_payments_total_exactly(env_tokens):
    txns = [pay("-6e25", id="t1", cid="p1"), pay("-6e25", id="t2", cid="p1")]
    async with serve(report_handler(txns)) as client:
        data = agreed(await report(client))
    assert data["recipients"][0]["total"] == Decimal("1.2E+26")
    assert data["totals"]["reportable_total"] == Decimal("1.2E+26")


async def test_five_signed_exclusions_keep_the_cent(env_tokens):
    amounts = ["9e25", "9e25", "0.01", "-9e25", "-9e25"]
    txns = [pay(a, id=f"o{i}", posted="2025-12-31T00:00:00Z") for i, a in enumerate(amounts)]
    async with serve(report_handler(txns)) as client:
        data = agreed(await report(client))
    assert data["excluded_summary"]["outside_year"] == {"count": 5, "amount": Decimal("0.01")}


async def test_two_signed_exclusions_a_cent_apart_keep_the_cent(env_tokens):
    txns = [pay("-100000000000000.01", id="a", posted="2025-12-31T00:00:00Z"), pay("100000000000000.02", id="b", posted="2025-12-31T00:00:00Z")]
    async with serve(report_handler(txns)) as client:
        data = agreed(await report(client))
    assert data["excluded_summary"]["outside_year"] == {"count": 2, "amount": Decimal("0.01")}


async def test_a_payee_total_a_float_cannot_carry_withholds_the_report(env_tokens):
    txns = [pay("-100000000000000", id="a", cid="p1"), pay("-0.01", id="b", cid="p1")]
    with pytest.raises(ExactValueError) as info:
        summarize(rows(*txns), year=2026, threshold=10)
    assert str(info.value) == TOTAL_NOT_EXACT
    async with serve(report_handler(txns)) as client:
        res = await report(client)
    assert _error_text(res) == TOOL_TOTAL_ERROR
    assert res.structured_content is None and len(res.content) == 1  # no partial report


def _money_values(monkeypatch) -> list[Decimal]:
    """Record every value the money conversion sees, in order."""
    seen: list[Decimal] = []
    original = classify_mod._money

    def spy(value: Decimal) -> float:
        seen.append(value)
        return original(value)

    monkeypatch.setattr(classify_mod, "_money", spy)
    return seen


async def test_the_upper_bound_alone_withholds_the_report(env_tokens, monkeypatch):
    txns = [pay("-100000000000000", id="a", cid="p1"), pay("-0.01", id="b", cid="p2", kind="other")]
    seen = _money_values(monkeypatch)
    with pytest.raises(ExactValueError, match=re.escape(TOTAL_NOT_EXACT)):
        summarize(rows(*txns), year=2026, threshold=10)
    assert seen[-1] == Decimal("100000000000000.01")  # the upper bound, after both components passed
    assert Decimal("100000000000000.00") in seen and Decimal("0.01") in seen
    for one in txns:
        summarize(rows(one), year=2026, threshold=10)  # each component alone emits
    async with serve(report_handler(txns)) as client:
        assert _error_text(await report(client)) == TOOL_TOTAL_ERROR


async def test_clean_cents_half_up_and_the_precision_boundary(env_tokens):
    txns = [pay("-0.29", id="a", cid="p1"), pay('"-1.005"', id="b", cid="p2"), pay("-1e26", id="c", cid="p3")]
    async with serve(report_handler(txns)) as client:
        data = agreed(await report(client))
    totals = {r["counterparty_id"]: r["total"] for r in data["recipients"]}
    assert totals == {"p1": Decimal("0.29"), "p2": Decimal("1.01")}
    assert data["unclassified"][0]["reason"] == "transaction has no usable amount"
    assert data["unclassified"][0]["amount"] == Decimal("-1E+26")


async def test_a_copied_unclassified_amount_that_would_change_withholds_the_report(env_tokens):
    txns = [pay("-100000000000000.01", id="u1", kind="mysteryKind")]
    with pytest.raises(ExactValueError) as info:
        summarize(rows(*txns), year=2026, threshold=10)
    assert str(info.value) == unclassified_amount_not_exact(0) == "result withheld: unclassified[0].amount cannot be returned exactly"
    async with serve(report_handler(txns)) as client:
        res = await report(client)
    assert _error_text(res) == "Error executing tool reportable_totals: [acme_main] result withheld: unclassified[0].amount cannot be returned exactly"


def test_a_copied_amount_at_a_nonzero_index_names_its_index():
    with pytest.raises(ExactValueError) as info:
        summarize(rows(pay("-5", id="u0", kind="mysteryKind"), pay("-100000000000000.01", id="u1", kind="mysteryKind")), year=2026, threshold=10)
    assert str(info.value) == "result withheld: unclassified[1].amount cannot be returned exactly"


async def test_exact_numbers_decide_duplicates(env_tokens):
    same = page("transactions", [pay("9007199254740993", id="t1"), pay("9007199254740993.0", id="t1")])
    async with serve(lambda r: body(same)) as client:
        data = agreed(await client.call_tool("list_transactions", {"entity": "acme_main"}))
    assert data["duplicates_dropped"] == 1 and data["count"] == 1
    differ = page("transactions", [pay("9007199254740992.0", id="t1"), pay("9007199254740993.0", id="t1")])
    async with serve(lambda r: body(differ)) as client:
        assert "conflicting duplicate rows" in _error_text(await client.call_tool("list_transactions", {"entity": "acme_main"}))


def _two_pages(first: str, second: str) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("start_after"):
            return body(page("transactions", [second, pay("-1", id="t9")]))
        return body(page("transactions", [first], next_page="t1"))

    return handler


@pytest.mark.parametrize(("left", "right"), [("true", "1"), ("1", "true")])
@pytest.mark.anyio
async def test_true_against_one_is_a_conflict_within_a_page_and_across_pages(left: str, right: str):
    a = pay("-1", id="t1", meta='{"tags": [%s]}' % left)
    b = pay("-1", id="t1", meta='{"tags": [%s]}' % right)
    async with raw_client(lambda r: body(page("transactions", [a, b]))) as c:
        with pytest.raises(MercuryAPIError, match="conflicting duplicate rows"):
            await c.list_transactions(limit=None)
    async with raw_client(_two_pages(a, b)) as c:
        with pytest.raises(MercuryAPIError, match="conflicting duplicate rows"):
            await c.list_transactions(limit=None)


async def test_reordered_members_stay_duplicates_and_reordered_arrays_conflict():
    a = pay("-1", id="t1", meta='{"a": 1, "b": [1, 1.0]}')
    b = pay("-1", id="t1").replace('"amount": -1', '"amount": -1.0, "meta": {"b": [1.0, 1], "a": 1}')
    async with raw_client(_two_pages(a, b)) as c:
        got = await c.list_transactions(limit=None)
    assert got.duplicates_dropped == 1
    x = pay("-1", id="t1", meta="[1, 2]")
    y = pay("-1", id="t1", meta="[2, 1]")
    async with raw_client(lambda r: body(page("transactions", [x, y]))) as c:
        with pytest.raises(MercuryAPIError, match="conflicting duplicate rows"):
            await c.list_transactions(limit=None)


def test_caller_decimal_context_cannot_change_a_report():
    txns = rows(pay("-9000", id="a", cid="p1"), pay("-9000", id="b", cid="p1"), pay('"-1.005"', id="c", cid="p1"))
    with decimal.localcontext() as ctx:
        ctx.Emax = 3
        ctx.traps[decimal.Inexact] = True
        ctx.traps[decimal.Rounded] = True
        out = summarize(txns, year=2026, threshold=10)
    assert out["recipients"][0]["total"] == 18001.01 and out["totals"]["reportable_total"] == 18001.01
    clean = rows(pay("-0.29", id="a", cid="p1"))
    with decimal.localcontext() as ctx:
        ctx.Emax = 3
        assert summarize(clean, year=2026, threshold=10) == summarize(clean, year=2026, threshold=10)


async def test_caller_decimal_context_cannot_change_a_report_through_the_tool(env_tokens):
    txns = [pay("-9000", id="a", cid="p1"), pay("-9000", id="b", cid="p1"), pay('"-1.005"', id="c", cid="p1")]
    with decimal.localcontext() as ctx:
        ctx.Emax = 3
        ctx.traps[decimal.Inexact] = True
        ctx.traps[decimal.Rounded] = True
        async with serve(report_handler(txns)) as client:
            data = agreed(await report(client))
    assert data["recipients"][0]["total"] == Decimal("18001.01") and data["totals"]["reportable_total"] == Decimal("18001.01")


# ---------------------------------------------------------------------------
# D16 (a), (b), (c): anonymous payees, sibling names, tax-document joins
# ---------------------------------------------------------------------------

_ANONYMOUS_PAIRS = [(None, None), ("null", '"None"'), ("1", '"1"'), ('""', '""')]


@pytest.mark.parametrize(("left", "right"), _ANONYMOUS_PAIRS)
@pytest.mark.parametrize("kind", ["outgoingPayment", "other"])
def test_each_anonymous_payment_is_its_own_group(left: str | None, right: str | None, kind: str):
    def row(id_text: str | None, amount: str) -> str:
        text = pay(amount, id=None, kind=kind)
        return text if id_text is None else text.replace("{", '{"id": %s, ' % id_text, 1)

    out = summarize(rows(row(left, "-6"), row(right, "-7")), year=2026, threshold=10)
    if kind == "outgoingPayment":
        groups = out["recipients"]
        assert [(g["grouping"], g["payment_count"], g["total"], g["flagged"]) for g in groups] == [
            ("transaction", 1, 7.0, False), ("transaction", 1, 6.0, False)
        ]
        assert all(g["possible_same_payee"] == [] and g["flagged_for_review"] is False for g in groups)
        assert out["totals"]["reportable_total"] == 13.0 and out["totals"]["flagged_count"] == 0
    else:
        groups = out["needs_review"]["unlabeled_debits"]
        assert [(g["count"], g["total"], g["would_flag"], g["would_flag_merged"]) for g in groups] == [(1, 7.0, False, False), (1, 6.0, False, False)]
        expected_ids = {None: [], "null": [], "1": [], '""': [], '"None"': ["None"], '"1"': ["1"]}
        assert [g["sample_transaction_ids"] for g in groups] == [expected_ids[right], expected_ids[left]]
        assert out["totals"]["needs_review_total"] == 13.0


def _recipients(*pairs: tuple[str, str]) -> dict[str, dict[str, Any]]:
    return {rid: {"id": rid, "name": name} for rid, name in pairs}


def test_a_genuine_placeholder_name_matches_in_both_sibling_passes():
    placeholder = classify_mod.PLACEHOLDER
    payments = rows(pay("-6", id="a", cid="p1"), pay("-7", id="b", cid="p2"))
    out = summarize(payments, year=2026, threshold=10, recipients_by_id=_recipients(("p1", placeholder), ("p2", placeholder)))
    by = {r["counterparty_id"]: r for r in out["recipients"]}
    assert by["p1"]["possible_same_payee"] == ["p2"] and by["p2"]["possible_same_payee"] == ["p1"]
    assert by["p1"]["name_merged_total"] == by["p2"]["name_merged_total"] == 13.0
    assert by["p1"]["flagged_for_review"] is True and by["p1"]["display_name"] == placeholder
    review = summarize(rows(pay("-6", id="a", cid="q1", name=placeholder, kind="other"), pay("-7", id="b", cid="q2", name=placeholder, kind="other")),
                       year=2026, threshold=10)["needs_review"]["unlabeled_debits"]
    assert sorted(e["possible_same_payee"] for e in review) == [["q1"], ["q2"]]
    assert {e["name_merged_total"] for e in review} == {13.0} and all(e["would_flag_merged"] for e in review)
    assert sorted(e["sample_transaction_ids"] for e in review) == [["a"], ["b"]]


def test_each_bucket_uses_its_own_display_source():
    registry = _recipients(("p1", "Acme LLC"), ("p2", "Acme LLC"))
    paid = rows(pay("-6", id="a", cid="p1", name="Acme East"), pay("-7", id="b", cid="p2", name="Acme West"))
    recipients = {r["counterparty_id"]: r for r in summarize(paid, year=2026, threshold=10, recipients_by_id=registry)["recipients"]}
    assert recipients["p1"]["possible_same_payee"] == ["p2"] and recipients["p1"]["name_merged_total"] == 13.0
    assert recipients["p1"]["display_name"] == "Acme LLC" and recipients["p1"]["grouping"] == "counterparty_id"
    assert "sample_transaction_ids" not in recipients["p1"]
    debits = rows(pay("-6", id="c", cid="p1", name="Acme East", kind="other"), pay("-7", id="d", cid="p2", name="Acme West", kind="other"))
    review = summarize(debits, year=2026, threshold=10, recipients_by_id=registry)["needs_review"]["unlabeled_debits"]
    assert {e["display_name"] for e in review} == {"Acme East", "Acme West"}
    assert all(e["possible_same_payee"] == [] for e in review) and {tuple(e["sample_transaction_ids"]) for e in review} == {("c",), ("d",)}


def test_blank_names_name_groups_and_other_buckets_give_no_siblings():
    blank = summarize(rows(pay("-6", id="a", cid="p1"), pay("-7", id="b", cid="p2")), year=2026, threshold=10,
                      recipients_by_id=_recipients(("p1", "   "), ("p2", "   ")))
    assert all(r["possible_same_payee"] == [] for r in blank["recipients"])
    assert {r["display_name"] for r in blank["recipients"]} == {"   "}  # displayed text unchanged
    mixed = summarize(rows(pay("-6", id="a", name="Acme"), pay("-7", id="b", cid="p2", name="Acme")), year=2026, threshold=10)
    assert all(r["possible_same_payee"] == [] for r in mixed["recipients"])
    buckets = summarize(rows(pay("-6", id="a", cid="p1", name="Acme", kind="externalTransfer"), pay("-7", id="b", cid="p2", name="Acme", kind="other")),
                        year=2026, threshold=10)["needs_review"]
    assert all(e["possible_same_payee"] == [] for entries in buckets.values() for e in entries)


def _tax_handler(recipients: list[str], attachments: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/recipients":
            return body(page("recipients", recipients))
        if request.url.path == "/api/v1/recipients/attachments":
            return body(page("attachments", attachments))
        return body("{}", 404)

    return handler


async def _tax_docs(recipients: list[str], attachments: list[str]) -> dict[str, Any]:
    async with serve(_tax_handler(recipients, attachments)) as client:
        return agreed(await client.call_tool("list_tax_docs", {"entity": "acme_main"}))


async def test_tax_documents_link_only_through_usable_ids(env_tokens):
    empty = await _tax_docs(['{"id": "", "name": "one"}', '{"id": "", "name": "two"}'], ['{"id": "d1", "recipientId": "", "fileName": "w9.pdf"}'])
    assert empty["documents"][0]["recipientName"] is None and empty["recipients_with_docs"] == 0
    assert [r["name"] for r in empty["recipients_without_docs"]] == ["one", "two"]
    missing = await _tax_docs(['{"name": "one"}', '{"name": "two"}'], ['{"id": "d1", "fileName": "w9.pdf"}'])
    assert missing["documents"][0]["recipientName"] is None and len(missing["recipients_without_docs"]) == 2
    orphan = await _tax_docs(['{"id": "r1", "name": null}'], ['{"id": "d1", "recipientId": "zzz"}', '{"id": "d2", "recipientId": "r1"}'])
    assert [d["recipientName"] for d in orphan["documents"]] == [None, None] and orphan["document_count"] == 2
    assert orphan["recipients_with_docs"] == 1 and orphan["recipients_without_docs"] == []
    twice = await _tax_docs(['{"id": "r1", "name": "one"}'], ['{"id": "d1", "recipientId": "r1"}', '{"id": "d2", "recipientId": "r1"}'])
    assert twice["recipients_with_docs"] == 1 and [d["recipientName"] for d in twice["documents"]] == ["one", "one"]
    control = await _tax_docs(['{"id": "r1", "name": "one"}', '{"id": "r2", "name": "two"}'], ['{"id": "d1", "recipientId": "r1"}'])
    assert control["recipients_with_docs"] == 1 and [r["id"] for r in control["recipients_without_docs"]] == ["r2"]


async def test_report_recipient_index_uses_the_usable_id_predicate(env_tokens, monkeypatch):
    seen: list[set[str]] = []
    original = server_mod.summarize

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(set(kwargs["recipients_by_id"]))
        return original(*args, **kwargs)

    monkeypatch.setattr(server_mod, "summarize", spy)
    recipients = ['{"id": "", "name": "blank"}', '{"name": "missing"}', '{"id": "r1", "name": "one"}']
    async with serve(report_handler([pay("-1", id="t1", cid="r1")], recipients)) as client:
        agreed(await report(client))
    assert seen == [{"r1"}]


# ---------------------------------------------------------------------------
# D16 (e): refusal witnesses per reachable money failure, and the trace
# ---------------------------------------------------------------------------

BIG, CENT = "-100000000000000", "-0.01"


@pytest.mark.parametrize(
    ("label", "txns"),
    [
        ("payee total", [pay(BIG, id="a", cid="p1", details='{"electronicRoutingInfo": {}}'), pay(CENT, id="b", cid="p1", checkNumber=q("1")), pay(CENT, id="c", cid="p2")]),
        ("method subtotal", [pay(BIG, id="a", cid="p1", checkNumber=q("1")), pay(CENT, id="b", cid="p1", checkNumber=q("2")), pay(CENT, id="c", cid="p1")]),
        ("sibling total", [pay(BIG, id="a", cid="p1", name="Acme"), pay(CENT, id="b", cid="p2", name="Acme"), pay(CENT, id="c", cid="p3", name="Zed")]),
        ("reportable total", [pay(BIG, id="a", cid="p1"), pay(CENT, id="b", cid="p2"), pay(CENT, id="c", cid="p3", kind="other")]),
        ("review group total", [pay(BIG, id="a", cid="q1", kind="other"), pay(CENT, id="b", cid="q1", kind="other"), pay(CENT, id="c", cid="q2", kind="other")]),
        ("review sibling total", [pay(BIG, id="a", cid="q1", name="Acme", kind="other"), pay(CENT, id="b", cid="q2", name="Acme", kind="other"), pay(CENT, id="c", cid="q3", name="Zed", kind="other")]),
        ("review total", [pay(BIG, id="a", cid="q1", kind="other"), pay(CENT, id="b", cid="q2", kind="externalTransfer"), pay(CENT, id="c", cid="p1")]),
        ("excluded amount", [pay(BIG, id="a", posted="2025-12-31T00:00:00Z"), pay(CENT, id="b", posted="2025-12-31T00:00:00Z")]),
    ],
)
def test_each_reachable_money_failure_withholds_the_report(label: str, txns: list[str], monkeypatch):
    seen = _money_values(monkeypatch)
    with pytest.raises(ExactValueError) as info:
        summarize(rows(*txns), year=2026, threshold=10)
    assert str(info.value) == TOTAL_NOT_EXACT, label
    assert seen[-1] in (Decimal("100000000000000.01"), Decimal("-100000000000000.01")), label
    # Every other money value in the fixture is representable: the failure is this field's own.
    assert all(Decimal(repr(float(v))) == v for v in seen[:-1]), label


def test_the_money_conversion_refuses_an_unrepresentable_decimal_and_accepts_the_maximum_threshold():
    with pytest.raises(ExactValueError) as info:
        classify_mod._money(Decimal("100000000000000.01"))
    assert str(info.value) == TOTAL_NOT_EXACT
    assert classify_mod._money(Decimal("1000000000.00")) == 1e9
    assert summarize([], year=2026, threshold=classify_mod.MAX_THRESHOLD)["threshold"] == 1e9


class Traced(float):
    """A float the money conversion produced."""


_MONEY_PATHS = (
    ("recipients", "*", "total"), ("recipients", "*", "name_merged_total"), ("recipients", "*", "by_method", "*", "total"),
    ("needs_review", "*", "*", "total"), ("needs_review", "*", "*", "name_merged_total"), ("needs_review", "*", "*", "by_kind", "*", "total"),
    ("totals", "reportable_total"), ("totals", "needs_review_total"), ("totals", "reportable_total_upper_bound"),
    ("excluded_summary", "*", "amount"), ("threshold",),
)


def _at(value: Any, path: tuple[str, ...]) -> list[Any]:
    if not path:
        return [value]
    head, rest = path[0], path[1:]
    if head == "*":
        children = value.values() if isinstance(value, dict) else value
        return [leaf for child in children for leaf in _at(child, rest)]
    return _at(value[head], rest)


def test_every_emitted_money_field_comes_from_the_checked_conversion(monkeypatch):
    original = classify_mod._money
    monkeypatch.setattr(classify_mod, "_money", lambda value: Traced(original(value)))
    txns = rows(
        pay("-6", id="a", cid="p1", name="Acme"), pay("-7", id="b", cid="p2", name="Acme"), pay("-3", id="c", name="Solo"),
        pay("-4", id="d", cid="q1", name="Ops", kind="externalTransfer"), pay("-5", id="e", cid="q2", name="Ops", kind="externalTransfer"),
        pay("-2", id="f", cid="q3", kind="other"), pay("-1", id="g", posted="2025-12-31T00:00:00Z"), pay("-1", id="h", kind="wireFee"),
    )
    out = summarize(txns, year=2026, threshold=10)
    leaves = [leaf for path in _MONEY_PATHS for leaf in _at(out, path)]
    assert len(leaves) == 24  # 3 payees x 3, 3 review groups x 3, 3 totals, 2 exclusions, the threshold
    assert all(type(leaf) is Traced for leaf in leaves)


# ---------------------------------------------------------------------------
# Docs
# ---------------------------------------------------------------------------


def test_docs_describe_the_new_errors_numbers_and_report_rules():
    assert "The application rejects every non-2xx response it is handed and never follows a redirect" in TOOLS_DOC
    assert "`Mercury returned HTTP 307 for GET /accounts: redirect, not followed`" in TOOLS_DOC
    assert "returned a number that is not finite (NaN, Infinity or out of range)" in TOOLS_DOC
    assert "the response was nested too deeply to process" in TOOLS_DOC
    assert "A declared length above a cap is refused before reading, without quoting the header." in TOOLS_DOC
    assert "JSON reals come back as floats; a real with more significant digits than a float holds comes back as the nearest float." in TOOLS_DOC
    assert "`1.00499999999999999` arrives as `1.005`, an effective threshold of 1.01" in TOOLS_DOC
    assert "result withheld: a report total cannot be represented exactly in cents" in TOOLS_DOC
    assert "result withheld: unclassified[<i>].amount cannot be returned exactly" in TOOLS_DOC
    assert "A genuine name spelled `(unknown counterparty)` matches like any other" in TOOLS_DOC
    assert "`url_fingerprint` is null when the URL is absent, empty, not a string or cannot be encoded as UTF-8" in TOOLS_DOC
    assert "The 32 MiB cap applies per JSON response and the 10 MiB cap per PDF response" in TOOLS_DOC
    assert "The report computes on the exact source amounts" in README
    assert "A document and a recipient link only through a matching non-empty string id" in README
