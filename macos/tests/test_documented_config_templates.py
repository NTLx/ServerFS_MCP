from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = (
    ROOT / "site/src/content/docs/docs/configuration.md",
    ROOT / "site/src/content/docs/zh-cn/docs/configuration.md",
)
TITLES = {
    "Reader template",
    "Editor template",
    "Repository template",
    "Agent Workspace template",
}


def _templates(path: Path) -> dict[str, dict]:
    text = path.read_text(encoding="utf-8")
    blocks = re.findall(r'\x60\x60\x60toml title="([^"]+)"\n(.*?)\n\x60\x60\x60', text, re.DOTALL)
    templates = {}
    for title, body in blocks:
        canonical = title.removesuffix(" 模板") + " template" if title.endswith(" 模板") else title
        if canonical in TITLES:
            assert canonical not in templates, f"Duplicate template: {canonical}"
            templates[canonical] = tomllib.loads(body)
    return templates


def test_bilingual_starting_templates_are_valid_and_policy_equivalent() -> None:
    english, chinese = (_templates(path) for path in DOCS)

    assert set(english) == TITLES
    assert chinese == english

    for title, document in english.items():
        workdirs = document["workdirs"]
        assert len(workdirs) == 1
        assert workdirs[0]["path"].startswith("/")
        assert workdirs[0]["path"] != "/"

        if title == "Reader template":
            assert workdirs[0]["read_only"] is True
            assert "agent" not in document
            assert "repo_ops_enabled" not in workdirs[0]
        elif title == "Editor template":
            assert workdirs[0]["read_only"] is False
            assert "agent" not in document
            assert "repo_ops_enabled" not in workdirs[0]
        elif title == "Repository template":
            assert workdirs[0]["read_only"] is False
            assert workdirs[0]["repo_ops_enabled"] is True
            assert "agent" not in document
        else:
            assert workdirs[0]["read_only"] is False
            assert workdirs[0]["agent_mode"] == "workspace-write"
            assert workdirs[0]["agent_runtimes"] == ["codex"]
            assert document["agent"]["enabled"] is True
            assert document["agent"]["codex"]["enabled"] is True
