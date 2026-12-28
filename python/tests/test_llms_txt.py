"""llms.txt is handed to strangers' AIs: it must match the code, hold no secret
and stay small enough to paste anywhere."""
import re
from pathlib import Path

import llms_txt
import mcp_server
import script_docs
import script_sandbox

ROOT = Path(llms_txt.__file__).resolve().parent.parent
TEXT = llms_txt.build()


def test_the_committed_file_is_what_the_code_says():
    assert (ROOT / "llms.txt").read_text("utf-8") == TEXT, "run: python python/llms_txt.py --write"


def test_every_tool_and_field_is_in_it():
    for t in mcp_server.TOOLS:
        assert f"`{t.name}`" in TEXT
    for name in script_docs.FIELD_DOCS:
        assert f"- `{name}` " in TEXT
    assert "Claude Code, Claude Desktop, ChatGPT and Codex" in TEXT
    assert not re.findall(r"\{[a-z_]+\}", TEXT)          # no unfilled slot


def test_its_examples_run():
    code = re.findall(r"```python\n(.*?)```", TEXT, re.S)
    assert len(code) == len(llms_txt.SHOWN_EXAMPLES)
    assert all(not script_sandbox.validate(c) for c in code)


def test_no_token_path_or_person():
    assert set(re.findall(r"Bearer ([^\"'`)\s]+)", TEXT)) == {llms_txt.TOKEN}
    assert not re.search(r"(?i)\b[a-z]:[\\/]|/users/|/home/|appdata|kt_\w|\b[\w.]+@[\w.]+\.\w", TEXT)


def test_it_follows_the_llms_txt_format():
    assert TEXT.startswith("# Krypt Trader\n\n> ")
    outside = re.sub(r"```.*?```", "", TEXT, flags=re.S)  # comments in code are not headings
    assert len(re.findall(r"^# ", outside, re.M)) == 1
    first, *sections = re.split(r"^## ", outside, flags=re.M)
    assert sections
    for s in sections:                                    # H2 is only for link lists
        lines = [ln for ln in s.splitlines()[1:] if ln]
        assert lines and all(re.match(r"- \[.+\]\(https://.+\): ", ln) for ln in lines)


def test_the_pages_it_names_exist():
    nav = (ROOT / "src/components/nav.ts").read_text("utf-8")
    listed = re.search(r"^Pages: (.+)\.$", TEXT, re.M)[1]
    names = re.split(r"; |, | and ", re.sub(r" \([^)]*\)", "", listed))
    for n in names:
        assert f"label: '{n}'" in nav, n


def test_the_buttons_it_names_exist():
    # Help names the same buttons, so counting it would hide a renamed one.
    ui = "".join(p.read_text("utf-8") for p in (ROOT / "src").rglob("*.tsx") if p.name != "Guide.tsx")
    for button in ("Copy the message", "Make one with AI", "Add this strategy", "Test it", "Run my strategies",
                   "Any other AI app", "Repair", "Enable the MCP server", "Run checks", "Set up Autopilot"):
        assert button in TEXT and button in ui, button
