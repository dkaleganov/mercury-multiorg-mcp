"""v0.1.9 (MER-01, MER-08): the CA bundle floor and the refreshed lock entries.

The client's trust store must be the certifi bundle, without the distrusted
"emSign ECC Root CA - G3" root, and the declared dependency must keep older
bundles out of new installations.
"""

from __future__ import annotations

import re
import ssl
import tomllib
from pathlib import Path

import certifi
import pytest

from mercury_multiorg_mcp.client import MercuryClient

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
LOCK = ROOT / "uv.lock"

CERTIFI_FLOOR = "2026.10.19"
DISTRUSTED_ROOT_CN = "emSign ECC Root CA - G3"
FAKE_TOKEN = "secret-token:mercury_test_fake_main_ABCDEFGH1234"

_CA_ENV = ("SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE")


def _version_tuple(text: str) -> tuple[int, ...]:
    """``"2026.07.22"`` -> ``(2026, 7, 22)``: certifi pads its version, so strings do not compare."""
    return tuple(int(part) for part in re.findall(r"\d+", text))


def _client_context(monkeypatch: pytest.MonkeyPatch) -> ssl.SSLContext:
    for name in _CA_ENV:
        monkeypatch.delenv(name, raising=False)
    client = MercuryClient(FAKE_TOKEN, api_base="https://api.mercury.com")  # constructed only; no request is sent
    return client._http._transport._pool._ssl_context


def _common_names(ctx: ssl.SSLContext) -> list[str]:
    names = []
    for cert in ctx.get_ca_certs():
        for rdn in cert.get("subject", ()):
            for key, value in rdn:
                if key == "commonName":
                    names.append(value)
    return names


def test_client_trust_store_is_the_certifi_bundle_without_the_distrusted_root(monkeypatch: pytest.MonkeyPatch):
    ctx = _client_context(monkeypatch)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    reference = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    reference.load_verify_locations(cafile=certifi.where())
    anchors = set(ctx.get_ca_certs(binary_form=True))
    assert anchors == set(reference.get_ca_certs(binary_form=True))
    assert DISTRUSTED_ROOT_CN not in _common_names(ctx)
    print(f"certifi {certifi.__version__}: {len(anchors)} trust anchors")  # recorded, never asserted


def test_installed_certifi_meets_the_floor():
    assert _version_tuple(certifi.__version__) >= _version_tuple(CERTIFI_FLOOR)


def test_version_tuple_compares_padded_versions_as_integers():
    assert _version_tuple("2026.07.22") == (2026, 7, 22)
    assert _version_tuple("2026.07.22") < _version_tuple("2026.10.19") <= _version_tuple("2026.11.20")


def test_pyproject_declares_the_certifi_floor():
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert f"certifi>={CERTIFI_FLOOR}" in project["dependencies"]
    assert not [d for d in project["dependencies"] if d.startswith("certifi") and "<" in d]  # no ceiling


@pytest.mark.skipif(not LOCK.is_file(), reason="uv.lock not present (sdist)")
def test_lock_pins_versions_that_fix_the_advisories():
    # The exact approved versions are a release gate (the final-lock export comparison); this
    # unit test only keeps the lock at or above the fixed versions.
    packages = {p["name"]: p["version"] for p in tomllib.loads(LOCK.read_text(encoding="utf-8"))["package"]}
    assert _version_tuple(packages["certifi"]) >= _version_tuple(CERTIFI_FLOOR)
    assert _version_tuple(packages["opentelemetry-api"]) >= (1, 45, 2)
    assert _version_tuple(packages["pyjwt"]) >= (2, 15, 0)


@pytest.mark.skipif(not LOCK.is_file(), reason="uv.lock not present (sdist)")
def test_lock_records_certifi_as_a_direct_dependency():
    lock = tomllib.loads(LOCK.read_text(encoding="utf-8"))
    own = next(p for p in lock["package"] if p["name"] == "mercury-multiorg-mcp")
    assert {"name": "certifi"} in own["dependencies"]
    assert {"name": "certifi", "specifier": f">={CERTIFI_FLOOR}"} in own["metadata"]["requires-dist"]
