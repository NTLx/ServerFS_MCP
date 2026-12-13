"""Deterministic regressions for the static documentation-site audit."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import tomllib
from v026_site_static_acceptance import audit


def make_site(root: Path, *, english: str = "") -> Path:
    root.mkdir()
    (root / "zh-cn").mkdir()
    (root / "guide").mkdir()
    (root / "assets").mkdir()
    icon = '<link rel="icon" href="/ServerFS_MCP/assets/favicon.svg">'
    (root / "index.html").write_text(
        '<html lang="en">' + icon + '<h1>Home</h1><a href="zh-cn/">中文</a>'
        '<a href="guide/#start">Guide</a>'
        '<link rel="stylesheet" href="/ServerFS_MCP/assets/site.css">'
        '<script src="assets/site.js"></script>' + english + "</html>",
        encoding="utf-8",
    )
    (root / "zh-cn/index.html").write_text(
        '<html lang="zh-CN">' + icon + '<h1>首页</h1><a href="../">English</a></html>',
        encoding="utf-8",
    )
    (root / "guide/index.html").write_text(
        '<html lang="en">' + icon + '<h1 id="start">Guide</h1></html>', encoding="utf-8"
    )
    (root / "404.html").write_text(
        '<html lang="en">' + icon + "<h1>Not found</h1></html>", encoding="utf-8"
    )
    (root / "assets/favicon.svg").write_text("<svg/>", encoding="utf-8")
    (root / "assets/site.css").write_text("body{margin:0}", encoding="utf-8")
    (root / "assets/site.js").write_text("void 0", encoding="utf-8")
    return root


def test_static_audit_internal_references(tmp_path: Path) -> None:
    result = audit(
        make_site(
            tmp_path / "dist", english='<a href="https://example.org/">external</a>'
        )
    )
    assert result["status"] == "PASS"
    assert result["page_count"] == 4
    assert result["counts"]["local_link_verified"] == 3
    assert result["counts"]["local_anchor_verified"] == 1
    assert result["counts"]["external_reference_unchecked"] == 1
    assert not result["browser_rendering_verified"]
    assert not result["external_links_verified"]


@pytest.mark.parametrize(
    ("markup", "category"),
    [
        ('<a href="missing/">broken</a>', "missing_link"),
        ("<h1>Duplicate title</h1>", "invalid_h1_count"),
        ('<a href="guide/#missing">broken</a>', "missing_anchor"),
        ('<img src="assets/missing.svg">', "missing_asset"),
        ('<a href="/outside/">outside</a>', "outside_project_base"),
        ('<a href="/ServerFS_MCP/%2e%2e/outside.html">outside</a>', "outside_build"),
        ('<script src="https://example.org/script.js"></script>', "external_script"),
        ('<script src="data:text/javascript,void%200"></script>', "non_http_script"),
        ('<a href="javascript:void(0)">unsafe</a>', "javascript_url"),
    ],
)
def test_static_audit_rejects_broken_or_unapproved_references(
    tmp_path: Path, markup: str, category: str
) -> None:
    result = audit(make_site(tmp_path / "dist", english=markup))
    assert result["status"] == "FAIL"
    assert result["failure_counts"] == {category: 1}
    assert result["failed_pages"] == ["index.html"]


def test_static_audit_requires_heading_and_favicon(tmp_path: Path) -> None:
    root = make_site(tmp_path / "dist")
    (root / "404.html").write_text('<html lang="en">Not found</html>', encoding="utf-8")
    result = audit(root)
    assert result["status"] == "FAIL"
    assert result["failure_counts"] == {"invalid_h1_count": 1, "missing_favicon": 1}
    assert result["failed_pages"] == ["404.html"]


def test_static_audit_requires_bilingual_routes(tmp_path: Path) -> None:
    root = make_site(tmp_path / "dist")
    (root / "zh-cn/index.html").unlink()
    (root / "404.html").unlink()
    result = audit(root)
    assert result["status"] == "FAIL"
    assert result["failure_counts"]["required_page_missing"] == 2


def test_static_audit_rejects_external_html_symlink(tmp_path: Path) -> None:
    root = make_site(tmp_path / "dist")
    external = tmp_path / "external.html"
    external.write_text("<html></html>", encoding="utf-8")
    try:
        (root / "outside.html").symlink_to(external)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    with pytest.raises(ValueError, match="outside build output"):
        audit(root)


@pytest.mark.parametrize("language", ["bash", "sh", "toml", "json"])
def test_current_website_examples_parse(language: str) -> None:
    """Check copyable fenced examples without running the documented commands."""
    bash = shutil.which("bash")
    if language in {"bash", "sh"} and bash is None:
        pytest.skip("Shell syntax check requires Bash")
    source = Path(__file__).resolve().parents[2] / "site/src/content/docs"
    pattern = re.compile(
        r"^```([a-z]+)(?:[ \t]+[^\n]*)?[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL
    )
    checked = 0
    for path in sorted(source.rglob("*.md")):
        for kind, snippet in pattern.findall(path.read_text(encoding="utf-8")):
            if kind != language:
                continue
            checked += 1
            if language in {"bash", "sh"}:
                result = subprocess.run(
                    [bash, "--noprofile", "--norc", "-n"],
                    input=snippet,
                    text=True,
                    capture_output=True,
                    env={**os.environ, "BASH_ENV": "", "ENV": ""},
                    check=False,
                )
                assert result.returncode == 0, f"{path}: {result.stderr}"
            else:
                try:
                    (tomllib.loads if language == "toml" else json.loads)(snippet)
                except ValueError as exc:
                    pytest.fail(f"{path}: invalid {language} example: {exc}")
    assert checked > 0
