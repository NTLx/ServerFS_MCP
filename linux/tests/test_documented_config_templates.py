from __future__ import annotations

import re
import tomllib
from pathlib import Path

from serverfs_mcp.native_config import parse_managed_config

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


def _template_sources(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    blocks = re.findall(r'\x60\x60\x60toml title="([^"]+)"\n(.*?)\n\x60\x60\x60', text, re.DOTALL)
    templates = {}
    for title, body in blocks:
        canonical = title.removesuffix(" 模板") + " template" if title.endswith(" 模板") else title
        if canonical in TITLES:
            assert canonical not in templates, f"Duplicate template: {canonical}"
            templates[canonical] = body
    return templates


def _templates(path: Path) -> dict[str, dict]:
    return {title: tomllib.loads(body) for title, body in _template_sources(path).items()}


def test_bilingual_starting_templates_are_valid_and_policy_equivalent() -> None:
    english_sources, chinese_sources = (_template_sources(path) for path in DOCS)
    english = {title: tomllib.loads(body) for title, body in english_sources.items()}
    chinese = {title: tomllib.loads(body) for title, body in chinese_sources.items()}

    assert set(english) == TITLES
    assert chinese == english

    for title, document in english.items():
        workdirs = document["workdirs"]
        assert len(workdirs) == 1
        assert workdirs[0]["path"].startswith("/")
        assert workdirs[0]["path"] != "/"

        # Exercise this platform's actual managed TOML parser, not only TOML syntax.
        parsed_workdirs, server = parse_managed_config(english_sources[title].encode("utf-8"))
        assert len(parsed_workdirs) == 1
        assert parsed_workdirs[0].alias == workdirs[0]["alias"]
        assert parsed_workdirs[0].read_only is workdirs[0]["read_only"]

        if title == "Reader template":
            assert workdirs[0]["read_only"] is True
            assert parsed_workdirs[0].policy.agent_mode == "disabled"
            assert parsed_workdirs[0].policy.repo_ops_enabled is False
            assert server.agent is None
            assert "agent" not in document
            assert "repo_ops_enabled" not in workdirs[0]
        elif title == "Editor template":
            assert workdirs[0]["read_only"] is False
            assert parsed_workdirs[0].policy.agent_mode == "disabled"
            assert parsed_workdirs[0].policy.repo_ops_enabled is False
            assert server.agent is None
            assert "agent" not in document
            assert "repo_ops_enabled" not in workdirs[0]
        elif title == "Repository template":
            assert workdirs[0]["read_only"] is False
            assert parsed_workdirs[0].policy.repo_ops_enabled is True
            assert parsed_workdirs[0].policy.agent_mode == "disabled"
            assert server.agent is None
            assert workdirs[0]["repo_ops_enabled"] is True
            assert "agent" not in document
        else:
            assert workdirs[0]["read_only"] is False
            assert parsed_workdirs[0].policy.agent_mode == "workspace-write"
            assert parsed_workdirs[0].policy.agent_runtimes == frozenset({"codex"})
            assert server.agent is not None and server.agent.enabled is True
            assert workdirs[0]["agent_mode"] == "workspace-write"
            assert workdirs[0]["agent_runtimes"] == ["codex"]
            assert document["agent"]["enabled"] is True
            assert document["agent"]["codex"]["enabled"] is True


def test_getting_started_pages_document_the_minimal_authenticated_path() -> None:
    english = (ROOT / "site/src/content/docs/docs/getting-started.md").read_text(
        encoding="utf-8"
    )
    chinese = (ROOT / "site/src/content/docs/zh-cn/docs/getting-started.md").read_text(
        encoding="utf-8"
    )

    for content in (english, chinese):
        assert len(content) > 1000
        assert "read_only = true" in content
        assert "initialize" in content
        assert "tools/list" in content
        assert "list_workdirs" in content
        assert "serverfs serve --config" in content
        assert "macos/deployment/macos/README.md" in content
        assert "windows/deployment/windows/native-operations.md" in content
        assert "11" in content
        for platform in ("Linux", "macOS", "Windows"):
            assert platform in content
