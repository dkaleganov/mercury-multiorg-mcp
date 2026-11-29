"""v0.1.9 (MER-02): the API transport uses no proxy, CA or key-log setting from the environment.

Each transport case runs in a fresh interpreter whose environment starts
with every proxy, proxy-bypass, CA and key-log variable removed, so the
cached TLS context and the environment start cold. Each case pairs the
candidate with a control showing that the same setting is live for a stock
``httpx.AsyncClient``; a CA-only check never stands in for routing.
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import ssl
import subprocess
import sys
import textwrap
import urllib.request
from pathlib import Path
from typing import Any

import certifi
import httpx
import pytest

from mercury_multiorg_mcp import keepalive as keepalive_mod
from mercury_multiorg_mcp import server as server_mod
from mercury_multiorg_mcp.client import SYSTEM_PROXY_LABEL, MercuryClient, ignored_environment, tls_context

from .conftest import EXAMPLE_REGISTRY, FAKE_TOKEN_MAIN

ROOT = Path(__file__).resolve().parent.parent
README = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")
KEEPALIVE_DOC = " ".join((ROOT / "docs" / "keepalive.md").read_text(encoding="utf-8").split())

_PROXY_NAMES = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
_TLS_NAMES = {"SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"}


def _cold_env(**extra: str) -> dict[str, str]:
    """The inherited environment minus every proxy, bypass, CA and key-log variable (any case), plus ``extra``."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in _PROXY_NAMES and k.upper() not in _TLS_NAMES and k.upper() != "PYTHONPATH"
    }
    env["PYTHONNOUSERSITE"] = "1"
    env.update(extra)
    return env


def _run(script: str, env: dict[str, str], cwd: Path, *, isolated: bool = True) -> dict[str, Any]:
    """Run ``script`` in a fresh interpreter and return the JSON object it prints last."""
    argv = [sys.executable, *(["-I"] if isolated else []), "-c", _PRELUDE + textwrap.dedent(script)]
    proc = subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


# Loopback listeners shared by the subprocess scripts. A listener records each
# accepted connection, the first request line (or that a TLS handshake began),
# and whether an Authorization header arrived; then it sends its fixed reply.
_PRELUDE = textwrap.dedent(
    '''
    import asyncio, json, os, socket, ssl, sys, threading

    FAKE_TOKEN = "secret-token:mercury_test_fake_main_ABCDEFGH1234"
    ACCOUNTS = b'{"accounts":[],"page":{"nextPage":null,"previousPage":null}}'
    OK_JSON = (b"HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\nConnection: close\\r\\n"
               b"Content-Length: " + str(len(ACCOUNTS)).encode() + b"\\r\\n\\r\\n" + ACCOUNTS)
    BAD_GATEWAY = b"HTTP/1.1 502 Bad Gateway\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n"

    class Listener:
        def __init__(self, reply=None, tls=None):
            self.sock = socket.socket()
            self.sock.bind(("127.0.0.1", 0))
            self.sock.listen(32)
            self.port = self.sock.getsockname()[1]
            self.reply, self.tls = reply, tls
            self.connections, self.first, self.authorization = 0, [], 0
            threading.Thread(target=self._loop, daemon=True).start()

        def _loop(self):
            while True:
                try:
                    conn, _ = self.sock.accept()
                except OSError:
                    return
                self.connections += 1
                conn.settimeout(5)
                try:
                    if self.tls is not None:
                        try:
                            self.tls.wrap_socket(conn, server_side=True).close()
                            self.first.append("tls-handshake-completed")
                        except (ssl.SSLError, OSError):
                            self.first.append("tls-handshake-attempted")
                        continue
                    data = conn.recv(65536)
                    if data[:1] == b"\\x16":
                        self.first.append("tls-client-hello")
                    else:
                        self.first.append(data.split(b"\\r\\n", 1)[0].decode("latin-1"))
                        if b"authorization:" in data.lower():
                            self.authorization += 1
                    if self.reply:
                        conn.sendall(self.reply)
                except OSError:
                    pass
                finally:
                    conn.close()

    def emit(obj):
        print(json.dumps(obj))
    '''
)


# ---------------------------------------------------------------------------
# Proxy routing, one case per setting
# ---------------------------------------------------------------------------

_ROUTING = '''
import httpx
from mercury_multiorg_mcp.client import MercuryClient, MercuryAPIError

SCHEME = sys.argv[1] if len(sys.argv) > 1 else os.environ["CASE_SCHEME"]
observer = Listener(reply=BAD_GATEWAY)
direct = Listener(reply=OK_JSON if SCHEME == "http" else None)
os.environ[os.environ["CASE_NAME"]] = f"http://127.0.0.1:{observer.port}"

async def control():
    async with httpx.AsyncClient(timeout=5) as c:  # stock defaults: trust_env=True
        try:
            await c.get(f"{SCHEME}://127.0.0.1:{direct.port}/control")
        except httpx.HTTPError as exc:
            return type(exc).__name__
        return "response"

async def candidate():
    client = MercuryClient(FAKE_TOKEN, api_base=f"{SCHEME}://127.0.0.1:{direct.port}", max_retries=0, timeout=5)
    shape = {"mounts": len(client._http._mounts), "trust_env": client._http.trust_env}
    async with client:
        try:
            await client.list_accounts()
            shape["outcome"] = "ok"
        except MercuryAPIError:
            shape["outcome"] = "api_error"
    return shape

control_outcome = asyncio.run(control())
after_control = (observer.connections, direct.connections)
shape = asyncio.run(candidate())
emit({
    "control_outcome": control_outcome,
    "control_observer": after_control[0],
    "control_direct": after_control[1],
    "candidate": shape,
    "candidate_observer": observer.connections - after_control[0],
    "candidate_direct": direct.connections - after_control[1],
    "candidate_direct_first": direct.first[after_control[1]:],
    "observer_authorization": observer.authorization,
})
'''


@pytest.mark.parametrize(
    ("name", "scheme"),
    [("HTTP_PROXY", "http"), ("HTTPS_PROXY", "https"), ("Https_Proxy", "https"), ("ALL_PROXY", "http")],
)
def test_proxy_variable_is_live_for_httpx_and_unused_by_the_client(name: str, scheme: str, tmp_path: Path):
    out = _run(_ROUTING, _cold_env(CASE_NAME=name, CASE_SCHEME=scheme), tmp_path)
    # Control: the stock client sends this destination to the observer, not to the direct listener.
    assert out["control_observer"] == 1 and out["control_direct"] == 0, out
    # Candidate: direct to its own loopback listener, nothing at the observer.
    assert out["candidate"]["mounts"] == 0 and out["candidate"]["trust_env"] is False
    assert out["candidate_observer"] == 0 and out["observer_authorization"] == 0, out
    assert out["candidate_direct"] >= 1, out
    if scheme == "http":
        assert out["candidate"]["outcome"] == "ok"
        assert out["candidate_direct_first"][0].startswith("GET /api/v1/accounts")
    else:
        # The direct HTTPS attempt is witnessed by its ClientHello; the listener is not a TLS peer.
        assert out["candidate_direct_first"][0] == "tls-client-hello"
        assert out["candidate"]["outcome"] == "api_error"


_SYSTEM_PROXIES = '''
import httpx
import httpx._utils
from mercury_multiorg_mcp.client import MercuryClient

observer = Listener(reply=BAD_GATEWAY)
direct = Listener(reply=OK_JSON)
resolved = {"http": f"http://127.0.0.1:{observer.port}", "https": f"http://127.0.0.1:{observer.port}"}
httpx._utils.getproxies = lambda: dict(resolved)  # httpx's own discovery seam

async def run():
    stock = httpx.AsyncClient(timeout=5)
    stock_mounts = len(stock._mounts)
    async with stock:
        await stock.get(f"http://127.0.0.1:{direct.port}/control")
    seen = (observer.connections, direct.connections)
    client = MercuryClient(FAKE_TOKEN, api_base=f"http://127.0.0.1:{direct.port}", max_retries=0, timeout=5)
    mounts = len(client._http._mounts)
    async with client:
        await client.list_accounts()
    return stock_mounts, seen, mounts

stock_mounts, seen, mounts = asyncio.run(run())
emit({"stock_mounts": stock_mounts, "control_observer": seen[0], "control_direct": seen[1], "candidate_mounts": mounts,
      "candidate_observer": observer.connections - seen[0], "candidate_direct": direct.connections - seen[1]})
'''


def test_system_proxy_map_is_used_by_httpx_and_ignored_by_the_client(tmp_path: Path):
    out = _run(_SYSTEM_PROXIES, _cold_env(), tmp_path)
    assert out["stock_mounts"] >= 2 and out["control_observer"] == 1 and out["control_direct"] == 0, out
    assert out["candidate_mounts"] == 0 and out["candidate_observer"] == 0 and out["candidate_direct"] == 1, out


# ---------------------------------------------------------------------------
# CA file and CA directory
# ---------------------------------------------------------------------------


def _certificates(tmp_path: Path) -> dict[str, Path]:
    """A throwaway test root and a loopback leaf it signs, written to ``tmp_path`` (never committed)."""
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import ipaddress

    now = datetime.datetime.now(datetime.timezone.utc)

    def name(cn: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    root_key = ec.generate_private_key(ec.SECP256R1())
    root = (
        x509.CertificateBuilder()
        .subject_name(name("mercury-multiorg-mcp test root (throwaway)"))
        .issuer_name(name("mercury-multiorg-mcp test root (throwaway)"))
        .public_key(root_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(root_key.public_key()), critical=False)
        .sign(root_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(name("localhost"))
        .issuer_name(root.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()), critical=False
        )
        .sign(root_key, hashes.SHA256())
    )
    paths = {"root": tmp_path / "test-root.pem", "leaf": tmp_path / "leaf.pem", "key": tmp_path / "leaf-key.pem"}
    paths["root"].write_bytes(root.public_bytes(serialization.Encoding.PEM))
    paths["leaf"].write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    paths["key"].write_bytes(
        leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return paths


_SPY = '''
import certifi
CALLS = {"load_verify_locations": [], "load_default_certs": 0, "set_default_verify_paths": 0}
_orig_lvl = ssl.SSLContext.load_verify_locations
_orig_ldc = ssl.SSLContext.load_default_certs
_orig_sdvp = ssl.SSLContext.set_default_verify_paths

def install_spy():
    def lvl(self, cafile=None, capath=None, cadata=None):
        CALLS["load_verify_locations"].append({"cafile": cafile, "capath": capath, "cadata": cadata is not None})
        return _orig_lvl(self, cafile, capath, cadata)
    def ldc(self, *a, **k):
        CALLS["load_default_certs"] += 1
        return _orig_ldc(self, *a, **k)
    def sdvp(self):
        CALLS["set_default_verify_paths"] += 1
        return _orig_sdvp(self)
    ssl.SSLContext.load_verify_locations = lvl
    ssl.SSLContext.load_default_certs = ldc
    ssl.SSLContext.set_default_verify_paths = sdvp

def certifi_anchors():
    ref = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    _orig_lvl(ref, certifi.where())
    return set(ref.get_ca_certs(binary_form=True))

def candidate_report(test_root_der):
    from mercury_multiorg_mcp.client import MercuryClient
    install_spy()
    client = MercuryClient(FAKE_TOKEN, api_base="https://127.0.0.1:9")  # constructed only; no request is sent
    ctx = client._http._transport._pool._ssl_context
    anchors = set(ctx.get_ca_certs(binary_form=True))
    return {
        "anchors_equal_certifi": anchors == certifi_anchors(),
        "holds_test_root": test_root_der in anchors,
        "calls": CALLS,
        "certifi_where": certifi.where(),
        "verify_mode_required": ctx.verify_mode == ssl.CERT_REQUIRED,
        "check_hostname": ctx.check_hostname,
    }
'''


def _assert_candidate_trust(report: dict[str, Any]) -> None:
    assert report["anchors_equal_certifi"] is True and report["holds_test_root"] is False
    assert report["calls"]["load_verify_locations"] == [
        {"cafile": report["certifi_where"], "capath": None, "cadata": False}
    ]
    assert report["calls"]["load_default_certs"] == 0 and report["calls"]["set_default_verify_paths"] == 0
    assert report["verify_mode_required"] is True and report["check_hostname"] is True


def test_ssl_cert_file_is_live_for_httpx_and_unused_by_the_client(tmp_path: Path):
    certs = _certificates(tmp_path)
    script = _SPY + '''
import httpx
root_der = ssl.PEM_cert_to_DER_cert(open(os.environ["SSL_CERT_FILE"]).read())
stock = httpx.AsyncClient()
control_loaded = root_der in stock._transport._pool._ssl_context.get_ca_certs(binary_form=True)
emit({"control_loaded": control_loaded, "candidate": candidate_report(root_der)})
'''
    out = _run(script, _cold_env(SSL_CERT_FILE=str(certs["root"])), tmp_path)
    assert out["control_loaded"] is True
    _assert_candidate_trust(out["candidate"])


def test_ssl_cert_dir_is_live_for_httpx_and_unused_by_the_client(tmp_path: Path):
    certs = _certificates(tmp_path)
    cert_dir = tmp_path / "certdir"
    cert_dir.mkdir()
    # Name the only certificate by its subject hash when the OpenSSL CLI can compute it.
    openssl = shutil.which("openssl")
    name = "test-root.pem"
    if openssl:
        hashed = subprocess.run([openssl, "x509", "-hash", "-noout", "-in", str(certs["root"])], capture_output=True, text=True)
        if hashed.returncode == 0 and hashed.stdout.strip():
            name = hashed.stdout.strip() + ".0"
    shutil.copy(certs["root"], cert_dir / name)
    script = _SPY + '''
import httpx
seen = []
_orig_cdc = ssl.create_default_context
def cdc(*a, **k):
    seen.append({"cafile": k.get("cafile"), "capath": k.get("capath")})
    return _orig_cdc(*a, **k)
ssl.create_default_context = cdc
httpx.AsyncClient()
ssl.create_default_context = _orig_cdc
root_der = ssl.PEM_cert_to_DER_cert(open(os.environ["CASE_ROOT"]).read())
emit({"control_calls": seen, "candidate": candidate_report(root_der)})
'''
    out = _run(script, _cold_env(SSL_CERT_DIR=str(cert_dir), CASE_ROOT=str(certs["root"])), tmp_path)
    # Control: the stock call uses exactly this capath (directory certificates load on demand).
    assert out["control_calls"] == [{"cafile": None, "capath": str(cert_dir)}]
    _assert_candidate_trust(out["candidate"])


def test_missing_ssl_cert_file_no_longer_stops_client_construction(tmp_path: Path):
    script = '''
import httpx
from mercury_multiorg_mcp.client import MercuryClient
try:
    httpx.AsyncClient()
    control = "constructed"
except FileNotFoundError:
    control = "FileNotFoundError"
MercuryClient(FAKE_TOKEN, api_base="https://127.0.0.1:9")
emit({"control": control, "candidate": "constructed"})
'''
    out = _run(script, _cold_env(SSL_CERT_FILE=str(tmp_path / "absent" / "ca.pem")), tmp_path)
    assert out == {"control": "FileNotFoundError", "candidate": "constructed"}


# ---------------------------------------------------------------------------
# Key log, with environment processing on
# ---------------------------------------------------------------------------

_KEYLOG = '''
from mercury_multiorg_mcp.client import MercuryClient, MercuryAPIError
path = os.environ["SSLKEYLOGFILE"]
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.load_cert_chain(os.environ["CASE_LEAF"], os.environ["CASE_KEY"])
peer = Listener(tls=tls)

async def attempt():
    client = MercuryClient(FAKE_TOKEN, api_base=f"https://127.0.0.1:{peer.port}", max_retries=0, timeout=5)
    async with client:
        try:
            await client.list_accounts()
            return "ok"
        except MercuryAPIError:
            return "api_error"

outcome = asyncio.run(attempt())
before = open(path, "rb").read() if os.path.exists(path) else None
candidate = {"outcome": outcome, "peer_connections": peer.connections, "exists": os.path.exists(path),
             "bytes": None if before is None else before.decode("latin-1")}
os.environ["SSLKEYLOGFILE"] = os.environ["CASE_CONTROL"]
try:
    ssl.create_default_context()
    control = {"exists": os.path.exists(os.environ["CASE_CONTROL"]), "error": None}
except OSError as exc:
    control = {"exists": False, "error": type(exc).__name__}
emit({"ignore_environment": sys.flags.ignore_environment, "candidate": candidate, "control": control})
'''


def _keylog_case(tmp_path: Path, keylog: Path, control: Path) -> dict[str, Any]:
    certs = _certificates(tmp_path)
    env = _cold_env(
        SSLKEYLOGFILE=str(keylog), CASE_LEAF=str(certs["leaf"]), CASE_KEY=str(certs["key"]), CASE_CONTROL=str(control)
    )
    work = tmp_path / "cwd"
    work.mkdir()
    return _run(_KEYLOG, env, work, isolated=False)


def test_keylog_new_path_stays_absent_after_a_tls_attempt(tmp_path: Path):
    out = _keylog_case(tmp_path, tmp_path / "keys.log", tmp_path / "control.log")
    assert out["ignore_environment"] == 0  # environment processing on
    assert out["candidate"]["peer_connections"] >= 1 and out["candidate"]["outcome"] == "api_error"
    assert out["candidate"]["exists"] is False
    assert out["control"] == {"exists": True, "error": None}  # the stock helper writes the control file


def test_keylog_path_with_missing_parent_does_not_stop_the_client(tmp_path: Path):
    out = _keylog_case(tmp_path, tmp_path / "absent" / "keys.log", tmp_path / "absent-too" / "control.log")
    assert out["candidate"]["exists"] is False and out["candidate"]["peer_connections"] >= 1
    assert out["control"]["error"] == "FileNotFoundError"  # the stock helper fails on the same kind of path


def test_keylog_existing_file_keeps_its_bytes(tmp_path: Path):
    keylog = tmp_path / "sentinel.log"
    keylog.write_bytes(b"sentinel-bytes\n")
    out = _keylog_case(tmp_path, keylog, tmp_path / "control.log")
    assert out["candidate"]["bytes"] == "sentinel-bytes\n" and out["candidate"]["peer_connections"] >= 1
    assert out["control"] == {"exists": True, "error": None}


# ---------------------------------------------------------------------------
# The startup diagnostic
# ---------------------------------------------------------------------------


@pytest.fixture
def clean_diagnostic_env(monkeypatch: pytest.MonkeyPatch):
    for key in list(os.environ):
        if key.upper() in _PROXY_NAMES or key.upper() in _TLS_NAMES:
            monkeypatch.delenv(key)
    state: dict[str, Any] = {"proxies": {}}

    def fake_getproxies() -> dict[str, str]:
        if isinstance(state["proxies"], Exception):
            raise state["proxies"]
        return dict(state["proxies"])

    monkeypatch.setattr(urllib.request, "getproxies", fake_getproxies)
    return state


@pytest.mark.parametrize("name", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"])
def test_ignored_environment_names_each_setting_alone(name: str, clean_diagnostic_env, monkeypatch):
    monkeypatch.setenv(name, "http://user:hunter2@127.0.0.1:9")
    assert ignored_environment() == [name]


@pytest.mark.parametrize(("spelled", "label"), [("http_proxy", "HTTP_PROXY"), ("Https_Proxy", "HTTPS_PROXY"), ("all_proxy", "ALL_PROXY")])
def test_ignored_environment_matches_proxy_names_in_any_case(spelled: str, label: str, clean_diagnostic_env, monkeypatch):
    monkeypatch.setenv(spelled, "http://127.0.0.1:9")
    assert ignored_environment() == [label]


@pytest.mark.skipif(os.name == "nt", reason="Windows environment names are case-insensitive")
def test_ignored_environment_matches_ca_and_keylog_names_exactly_on_posix(clean_diagnostic_env, monkeypatch):
    for name in ("ssl_cert_file", "Ssl_Cert_Dir", "sslkeylogfile"):
        monkeypatch.setenv(name, "/tmp/x")
    assert ignored_environment() == []


def test_ignored_environment_skips_empty_values_and_no_proxy_alone(clean_diagnostic_env, monkeypatch):
    for name in ("HTTP_PROXY", "https_proxy", "SSL_CERT_FILE", "SSLKEYLOGFILE"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("NO_PROXY", "api.mercury.com")
    clean_diagnostic_env["proxies"] = {"no": "api.mercury.com"}
    assert ignored_environment() == []


def test_ignored_environment_reports_system_settings_only_without_proxy_variables(clean_diagnostic_env, monkeypatch):
    clean_diagnostic_env["proxies"] = {"https": "http://proxy.example:3128"}
    assert ignored_environment() == [SYSTEM_PROXY_LABEL]
    clean_diagnostic_env["proxies"] = {"ftp": "http://proxy.example:3128"}
    assert ignored_environment() == []
    clean_diagnostic_env["proxies"] = OSError("lookup failed")
    assert ignored_environment() == []


def test_ignored_environment_all_at_once_in_order(clean_diagnostic_env, monkeypatch):
    clean_diagnostic_env["proxies"] = {"https": "http://proxy.example:3128"}
    for name in ("SSLKEYLOGFILE", "SSL_CERT_DIR", "SSL_CERT_FILE", "all_proxy", "HTTPS_PROXY", "Http_Proxy", "NO_PROXY"):
        monkeypatch.setenv(name, "http://user:hunter2@127.0.0.1:9")
    found = ignored_environment()
    assert found == ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"]
    assert not any("hunter2" in label for label in found)


def _expected_warning(prog: str) -> str:
    return (
        f"{prog}: warning: found HTTPS_PROXY, SSL_CERT_FILE; this release does not use proxy, CA or key-log settings "
        "from the environment, connects to the API host directly and verifies TLS with the certifi CA bundle"
    )


def test_server_cli_prints_one_environment_warning_without_values(clean_diagnostic_env, monkeypatch, capsys):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:hunter2@127.0.0.1:9")
    monkeypatch.setenv("SSL_CERT_FILE", "/private/path/hunter2-ca.pem")
    monkeypatch.setattr(server_mod.MCPServer, "run", lambda self, transport="stdio", **kw: None)
    assert server_mod.main(["--entities", str(EXAMPLE_REGISTRY)]) == 0
    out, err = capsys.readouterr()
    lines = [line for line in err.splitlines() if "warning: found" in line]
    assert lines == [_expected_warning("mercury-multiorg-mcp")]
    assert "hunter2" not in out and "hunter2" not in err


def test_keepalive_cli_prints_one_environment_warning_without_values(clean_diagnostic_env, monkeypatch, capsys):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:hunter2@127.0.0.1:9")
    monkeypatch.setenv("SSL_CERT_FILE", "/private/path/hunter2-ca.pem")
    monkeypatch.setenv("MERCURY_TOKEN_ACME_MAIN", FAKE_TOKEN_MAIN)
    monkeypatch.delenv("MERCURY_TOKEN_ACME_OPS", raising=False)

    def factory(token: str, base: str) -> MercuryClient:
        return MercuryClient(token, api_base=base, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))

    assert keepalive_mod.main(["--entities", str(EXAMPLE_REGISTRY)], client_factory=factory) == 1  # acme_ops has no token
    out, err = capsys.readouterr()
    lines = [line for line in err.splitlines() if "warning: found" in line]
    assert lines == [_expected_warning("mercury-multiorg-mcp-keepalive")]
    assert "hunter2" not in out and "hunter2" not in err


def test_cli_prints_no_environment_warning_when_nothing_is_set(clean_diagnostic_env, monkeypatch, capsys):
    monkeypatch.setattr(server_mod.MCPServer, "run", lambda self, transport="stdio", **kw: None)
    assert server_mod.main(["--entities", str(EXAMPLE_REGISTRY)]) == 0
    assert "warning: found" not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# TLS defaults and documentation
# ---------------------------------------------------------------------------

_TLS_ATTRIBUTES = (
    "protocol",
    "verify_mode",
    "check_hostname",
    "verify_flags",
    "options",
    "minimum_version",
    "maximum_version",
    "post_handshake_auth",
    "hostname_checks_common_name",
    "security_level",
    "keylog_filename",
)


def test_tls_context_matches_the_stock_default_context(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    ours = tls_context()
    stock = ssl.create_default_context(cafile=certifi.where())
    differing = [a for a in _TLS_ATTRIBUTES if getattr(ours, a) != getattr(stock, a)]
    assert differing == []
    assert ours.get_ciphers() == stock.get_ciphers()
    assert set(ours.get_ca_certs(binary_form=True)) == set(stock.get_ca_certs(binary_form=True))
    assert ours.keylog_filename is None
    assert tls_context() is ours  # built once per process
    print(f"TLS defaults equal on {sys.implementation.name} {sys.version.split()[0]} with {ssl.OPENSSL_VERSION}: "
          f"{', '.join(_TLS_ATTRIBUTES)}, ciphers, DER anchors")


def test_docs_describe_the_direct_transport():
    assert (
        "The API transport connects to that host directly and verifies HTTPS peers with the certifi CA bundle. "
        "It does not use proxy settings (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, system proxy settings) or the "
        "`SSL_CERT_FILE`, `SSL_CERT_DIR` and `SSLKEYLOGFILE` variables, and it never writes TLS session keys."
    ) in README
    assert "so `MERCURY_API_BASE` alone can send the token only to a Mercury host or to a service on this machine" in README
    assert "A network that requires a proxy or a private CA cannot reach Mercury through this release." in README
    assert "An inherited environment variable alone can never redirect" not in README
    assert "an env var alone can never redirect" not in ENV_EXAMPLE
    assert "# Proxy and CA settings (HTTPS_PROXY, SSL_CERT_FILE and similar) are not\n# used: the client connects to the Mercury API host directly." in ENV_EXAMPLE
    assert "the keepalive connects to the API host directly" in KEEPALIVE_DOC
