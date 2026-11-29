"""v0.1.9: the release record (CHANGELOG section and the brief's phase entry)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
BRIEF = ROOT / "CLAUDE.md"

ADVISORIES = ("PYSEC-2026-4320", "CVE-2026-114603", "CVE-2026-126360", "PYSEC-2026-4141", "PYSEC-2026-4183")


def _section(version: str) -> str:
    match = re.search(rf"^## {re.escape(version)} \((\d{{4}}-\d{{2}}-\d{{2}})\)\n(.*?)(?=^## )", CHANGELOG, re.S | re.M)
    assert match, version
    return match.group(0)


def test_the_0_1_9_section_is_dated_ascii_only_and_names_the_advisories():
    section = _section("0.1.9")
    assert re.match(r"## 0\.1\.9 \(2026-\d{2}-\d{2}\)\n", section)
    assert all(ord(ch) < 128 for ch in section)
    for advisory in ADVISORIES:
        assert advisory in section, advisory
    assert "Changes you may notice:" in section


@pytest.mark.skipif(not BRIEF.is_file(), reason="CLAUDE.md not present (sdist)")
def test_the_brief_records_phase_entry_12():
    brief = " ".join(BRIEF.read_text(encoding="utf-8").split())
    assert "12. v0.1.9 (2026-" in brief and "a security hardening release" in brief
    for name in ("test_v019_untrusted_text.py", "test_v019_hostile_upstream.py", "test_v019_env_file.py"):
        assert name in brief, name
