"""v0.1.9 (MER-04): README guidance for agentic clients (docs only).

A docs test cannot show that a sandbox works; checking each denial with a
harmless stand-in secret stays a deployment step for each user.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = (ROOT / "README.md").read_text(encoding="utf-8")
README = " ".join(RAW.split())

CLIENT_SECTIONS = {
    "### Claude Code (`.mcp.json`)": (
        "Claude Code can run shell commands for the model. With the `${VAR}` form below, the token must be in Claude "
        "Code's own environment, and commands it starts with that environment can read it. If the model has those tools, "
        'follow "Agentic clients" above and use an env file the server can read and the agent cannot.'
    ),
    "### Claude Desktop (`claude_desktop_config.json`)": (
        "If the model in this client can read files or run commands through other MCP servers, keep the env file where "
        'those tools cannot read it (see "Agentic clients" above).'
    ),
    "### Codex CLI (`~/.codex/config.toml`)": (
        "Codex can run shell commands for the model: keep the env file where those commands cannot read it, and keep "
        'tokens out of this config file, where they would sit as plaintext (see "Agentic clients" above).'
    ),
}
AGENT_MODE = 'In agent mode the model here can run commands and read files: keep the env file where they cannot read it (see "Agentic clients" above).'
for heading in (
    "### Cursor / Windsurf legacy Cascade (`mcp.json`)",
    "### VS Code (`.vscode/mcp.json`)",
    "### Gemini CLI (`~/.gemini/settings.json` or `.gemini/settings.json`)",
):
    CLIENT_SECTIONS[heading] = AGENT_MODE


def _section(heading: str) -> str:
    start = RAW.index(heading)
    following = re.search(r"\n#{2,3} ", RAW[start + len(heading):])
    end = start + len(heading) + following.start() if following else len(RAW)
    return " ".join(RAW[start:end].split())


def test_agentic_clients_is_the_first_client_subsection():
    section_start = RAW.index("## Works with local stdio MCP clients")
    agentic = RAW.index("### Agentic clients")
    assert section_start < agentic < RAW.index("### Claude Code (`.mcp.json`)")
    assert not re.search(r"\n### ", RAW[section_start:agentic])


def test_the_four_rules_and_the_boundary_paragraph():
    section = _section("### Agentic clients")
    for lead in (
        "**Start the server with credentials the agent cannot reach.**",
        "**Deny the agent access**",
        "**Keep `--allow-documents` off**",
        "**Replace the token if you suspect exposure.**",
    ):
        assert lead in section, lead
    assert (
        "A launcher, an env file with mode 600 or a separate config file isolates nothing from an agent that runs "
        "commands as your user. The token is separated from the agent only when the agent's tools run in a sandbox, or "
        "as another user, that cannot read these files or the server process, while the server can still read its own inputs."
    ) in section
    assert "Mercury does not require an IP allowlist for Read Only tokens" in section


def test_the_launcher_example_turns_tracing_off_checks_the_lookup_and_execs_an_absolute_path():
    block = re.search(r"### Agentic clients.*?```sh\n(.*?)```", RAW, re.S).group(1).splitlines()
    lookup = next(i for i, line in enumerate(block) if "secret-reader" in line)
    assert block.index("set +x") < lookup and block.index("set -eu") < lookup
    assert block[lookup + 1] == "case \"$MERCURY_TOKEN_ACME_MAIN\" in '') exit 1 ;; esac"
    assert block[-1].startswith("exec /private/path/venv/bin/mercury-multiorg-mcp ")
    assert "mercury-multiorg-mcp@" not in "\n".join(block)  # no version pin in the launcher


def test_each_client_section_carries_its_reminder():
    for heading, reminder in CLIENT_SECTIONS.items():
        assert reminder in _section(heading), heading


def test_configure_step_and_tokens_paragraph_point_to_the_agentic_section():
    assert "(no IP allowlist required)" not in README
    assert (
        "**Read Only** token. Mercury does not require an IP allowlist for Read Only tokens, so someone who copies a "
        'usable token may be able to read that organization\'s data from another network (see "Agentic clients" below).'
    ) in README
    assert 'If the model in your client can run commands or read files, that is not enough; see "Agentic clients" below.' in README
