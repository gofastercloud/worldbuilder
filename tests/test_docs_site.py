"""Deterministic structural tests for the WorldBuilder docs landing page (#45)."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
INDEX_HTML = DOCS / "index.html"
STYLES_CSS = DOCS / "styles.css"
APP_JS = DOCS / "app.js"


class _TagCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None], int]] = []
        self._stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._stack.append(tag)
        self.tags.append((tag, dict(attrs), len(self._stack)))

    def handle_endtag(self, tag: str) -> None:
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx] == tag:
                del self._stack[idx:]
                break


def _extract_media_block(css: str, query: str) -> str:
    idx = css.find(query)
    assert idx != -1, f"Missing media block: {query}"
    start = css.index("{", idx)
    depth = 0
    for pos in range(start, len(css)):
        if css[pos] == "{":
            depth += 1
        elif css[pos] == "}":
            depth -= 1
            if depth == 0:
                return css[start + 1 : pos]
    raise AssertionError(f"Unclosed media block: {query}")


def _extract_rule_body(css_block: str, selector: str) -> str:
    pattern = re.compile(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", re.MULTILINE)
    matches = pattern.findall(css_block)
    assert matches, f"Missing CSS rule for {selector}"
    return "\n".join(matches)


def test_pillars_render_four_editorial_sections_without_card_chrome() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    pillars_match = re.search(r'<section[^>]*id="pillars"[^>]*>(.*?)</section>', html, re.DOTALL)
    assert pillars_match is not None
    pillars_html = pillars_match.group(1)

    for expected_title in (
        "Truth &amp; Memory Chains",
        "The Magic Gate",
        "Physics-First Generation",
        "Zero Runtime Dependencies",
    ):
        assert expected_title in pillars_html

    indices = re.findall(r'<span class="pillar-index">(\d{2})</span>', pillars_html)
    assert indices == ["01", "02", "03", "04"]
    assert 'class="card' not in pillars_html

    grid_rule = _extract_rule_body(css, ".pillars-grid")
    assert "border-top: 1px solid var(--hairline)" in grid_rule
    assert "border-left: 1px solid var(--hairline)" in grid_rule


def test_agents_section_provides_accessible_tabs_and_copy_ledger() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = APP_JS.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    agents_match = re.search(r'<section[^>]*id="agents"[^>]*>(.*?)</section>', html, re.DOTALL)
    assert agents_match is not None
    agents_html = agents_match.group(1)

    collector = _TagCollector()
    collector.feed(agents_html)

    tabs = [attrs for tag, attrs, _ in collector.tags if tag == "button" and attrs.get("role") == "tab"]
    assert len(tabs) == 3
    assert [attrs.get("data-agent") for attrs in tabs] == ["agy", "claude", "codex"]
    for attrs in tabs:
        assert attrs.get("aria-controls") == "agent-panel"
        assert attrs.get("id")
        assert attrs.get("aria-selected") in {"true", "false"}

    assert "Antigravity (Gemini)" in agents_html
    assert "Claude Code &amp; Cowork" in agents_html
    assert "Codex / ChatGPT" in agents_html
    assert 'role="tabpanel"' in agents_html

    # Keyboard arrow navigation + clipboard copy with live status feedback
    for expected_key in ("ArrowRight", "ArrowLeft", "Home", "End"):
        assert expected_key in js
    assert "copyCommand" in js
    assert "aria-live" in js
    assert "Copied!" in js

    active_tab_rule = _extract_rule_body(css, ".agent-tab.active")
    assert "var(--brass)" in active_tab_rule
    assert "#C8A96E" in css


def test_mobile_agent_tabs_keep_active_underline_aligned_with_hairline() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    mobile = _extract_media_block(css, "@media (max-width: 720px)")

    mobile_tabs_rule = _extract_rule_body(mobile, ".agent-tabs")
    assert "flex-wrap: nowrap" in mobile_tabs_rule
    assert "overflow-x: auto" in mobile_tabs_rule
    assert "scrollbar-width: none" in mobile_tabs_rule

    mobile_tab_rule = _extract_rule_body(mobile, ".agent-tab")
    assert "margin-bottom: 0" in mobile_tab_rule


def test_skills_index_has_fifteen_numbered_entries_and_mobile_stacking() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = APP_JS.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    assert '<ol class="skills-index" id="skills-grid"></ol>' in html

    skills_block = re.search(r"const SKILLS = \[(.*?)\];", js, re.DOTALL)
    assert skills_block is not None
    entries = re.findall(r"\['([a-z0-9-]+)',\s*'([^']+)'\]", skills_block.group(1))
    assert len(entries) == 15
    assert "padStart(2, '0')" in js

    mobile = _extract_media_block(css, "@media (max-width: 720px)")
    mobile_skill_rule = _extract_rule_body(mobile, ".skill-item")
    assert "grid-template-columns: 36px minmax(0, 1fr)" in mobile_skill_rule
