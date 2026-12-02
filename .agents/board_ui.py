#!/usr/bin/env python3
"""Local multi-project Kanban CLI and web UI for groundhog-agency.

Reads `~/.agency/board.db` and `~/.agency/repos.json` (via sibling `board.py`) to
render a compact terminal Kanban summary (`--cli`) or serve a zero-dependency,
loopback-only (`127.0.0.1`) HTML/CSS/JS Kanban board (`--serve`).

Stdlib only (Python 3.9+).
"""

from __future__ import annotations

import argparse
import html
import importlib.util
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent

BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
POLL_INTERVAL_SECONDS = 5
PID_FILENAME = "board.pid"
LOG_FILENAME = "board.log"

COLUMNS: tuple[tuple[str, str], ...] = (
    ("ready", "Ready"),
    ("in_progress", "In Progress"),
    ("review", "In Review / CI"),
    ("needs_human", "Needs Human"),
    ("done", "Done"),
)

COLUMN_ALIASES: dict[str, str] = {
    "ready": "ready",
    "in_progress": "in_progress",
    "review": "review",
    "shipped": "review",
    "in_review": "review",
    "needs_human": "needs_human",
    "merged": "done",
    "done": "done",
}

_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_PR_NUMBER_RE = re.compile(r"/pull/(\d+)(?:$|[/?#])")
_CSP_HEADER = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

_board_mod: ModuleType | None = None


def _load_board() -> ModuleType:
    global _board_mod
    if _board_mod is not None:
        return _board_mod
    name = "board_for_board_ui"
    existing = sys.modules.get(name)
    if existing is not None:
        _board_mod = existing
        return existing
    spec = importlib.util.spec_from_file_location(name, HERE / "board.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    _board_mod = mod
    return mod


def escape_html(value: Any) -> str:
    """Strictly HTML-escape untrusted text for safe markup interpolation."""
    return html.escape(str(value), quote=True)


def safe_github_url(url: str) -> str:
    """Allow only clean `https://github.com/...` URLs; reject all other schemes."""
    cleaned = (url or "").strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or parsed.netloc.lower() not in {"github.com", "www.github.com"}:
        return ""
    if not parsed.path or parsed.path == "/":
        return ""
    return cleaned


def issue_url_for(repo_slug: str, ticket: int) -> str:
    """Build a GitHub issue URL when `repo_slug` is a valid `owner/repo` slug."""
    slug = (repo_slug or "").strip()
    if ticket <= 0 or not _GITHUB_SLUG_RE.fullmatch(slug):
        return ""
    return f"https://github.com/{slug}/issues/{ticket}"


def normalise_column(raw: str) -> str:
    key = (raw or "").strip().lower()
    return COLUMN_ALIASES.get(key, "ready")


def normalise_harness_filter(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned or cleaned == "all":
        return None
    return cleaned


def normalise_repo_filter(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == "all":
        return None
    return cleaned


def format_relative_age(ts: str, now: datetime | None = None) -> tuple[str, int | None]:
    """Return human-readable relative age (`5m ago`) and elapsed seconds."""
    cleaned = (ts or "").strip()
    if not cleaned:
        return ("—", None)
    parsed: datetime | None = None
    try:
        iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        parsed = datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return ("—", None)

    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    delta = max(0, int((ref - parsed).total_seconds()))
    if delta < 60:
        return ("just now", delta)
    if delta < 3600:
        return (f"{delta // 60}m ago", delta)
    if delta < 86400:
        return (f"{delta // 3600}h ago", delta)
    return (f"{delta // 86400}d ago", delta)


def _pr_label(pr_url: str) -> str:
    m = _PR_NUMBER_RE.search(pr_url)
    return f"PR #{m.group(1)}" if m else "PR"


def load_board_state(
    *,
    agency_dir: Path | str | None = None,
    repo: str | None = None,
    harness: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Load multi-repo board snapshot from `~/.agency/board.db` and `repos.json`."""
    board = _load_board()
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    repo_filter = normalise_repo_filter(repo)
    harness_filter = normalise_harness_filter(harness)

    repos_by_slug: dict[str, dict[str, Any]] = {}
    with suppress(Exception):
        for item in board.load_repos(agency_dir=agency_dir):
            slug = str(item.get("slug") or "").strip()
            if not slug:
                continue
            repos_by_slug[slug] = {
                "slug": slug,
                "path": str(item.get("path") or ""),
                "policy": str(item.get("policy") or "unknown"),
                "registered_at": str(item.get("registered_at") or ""),
                "last_synced_at": str(item.get("last_synced_at") or ""),
            }

    cards: list[dict[str, Any]] = []
    harnesses_seen: set[str] = set()
    root = board.agency_home(agency_dir)
    db_path = root / "board.db"
    if db_path.exists():
        conn: sqlite3.Connection | None = None
        try:
            conn = board.open_db(agency_dir=agency_dir)
            assert conn is not None
            conn.row_factory = sqlite3.Row
            for row in conn.execute(
                "SELECT slug, path, policy, registered_at, last_synced_at FROM repos ORDER BY slug ASC"
            ).fetchall():
                slug = str(row["slug"] or "").strip()
                if not slug:
                    continue
                existing = repos_by_slug.get(slug, {})
                repos_by_slug[slug] = {
                    "slug": slug,
                    "path": str(row["path"] or existing.get("path") or ""),
                    "policy": str(row["policy"] or existing.get("policy") or "unknown"),
                    "registered_at": str(row["registered_at"] or existing.get("registered_at") or ""),
                    "last_synced_at": str(row["last_synced_at"] or existing.get("last_synced_at") or ""),
                }

            ticket_rows = conn.execute(
                """
                SELECT repo_slug, ticket, title, "column", last_event, harness,
                       model, attempt, turns, pr_url, updated_at
                FROM tickets
                ORDER BY updated_at DESC, repo_slug ASC, ticket DESC
                """
            ).fetchall()
            for row in ticket_rows:
                slug = str(row["repo_slug"] or "").strip()
                if slug and slug not in repos_by_slug:
                    repos_by_slug[slug] = {
                        "slug": slug,
                        "path": "",
                        "policy": "unknown",
                        "registered_at": "",
                        "last_synced_at": "",
                    }
                ticket_num = int(row["ticket"])
                card_harness = str(row["harness"] or "unknown").strip().lower() or "unknown"
                if card_harness and card_harness != "unknown":
                    harnesses_seen.add(card_harness)
                if repo_filter is not None and slug.lower() != repo_filter.lower():
                    continue
                if harness_filter is not None and card_harness != harness_filter:
                    continue
                raw_col = str(row["column"] or "ready")
                col_id = normalise_column(raw_col)
                updated_at = str(row["updated_at"] or "")
                age, age_seconds = format_relative_age(updated_at, now=ref_now)
                cards.append(
                    {
                        "repo_slug": slug,
                        "ticket": ticket_num,
                        "title": str(row["title"] or ""),
                        "column": col_id,
                        "raw_column": raw_col,
                        "last_event": str(row["last_event"] or ""),
                        "harness": card_harness,
                        "model": str(row["model"] or ""),
                        "attempt": int(row["attempt"] or 0),
                        "turns": int(row["turns"] or 0),
                        "issue_url": issue_url_for(slug, ticket_num),
                        "pr_url": safe_github_url(str(row["pr_url"] or "")),
                        "updated_at": updated_at,
                        "age": age,
                        "age_seconds": age_seconds,
                    }
                )
        except (sqlite3.Error, OSError):
            pass
        finally:
            if conn is not None:
                conn.close()

    by_col: dict[str, list[dict[str, Any]]] = {col_id: [] for col_id, _ in COLUMNS}
    for card in cards:
        by_col[card["column"]].append(card)

    columns_payload: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for col_id, col_label in COLUMNS:
        col_cards = by_col[col_id]
        counts[col_id] = len(col_cards)
        columns_payload.append(
            {
                "id": col_id,
                "label": col_label,
                "count": len(col_cards),
                "cards": col_cards,
            }
        )
    counts["total"] = len(cards)

    repos_list = [repos_by_slug[k] for k in sorted(repos_by_slug)]
    return {
        "generated_at": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "poll_interval_seconds": POLL_INTERVAL_SECONDS,
        "filters": {
            "repo": repo_filter,
            "harness": harness_filter,
        },
        "repos": repos_list,
        "harnesses": sorted(harnesses_seen),
        "columns": columns_payload,
        "counts": counts,
        "tickets": cards,
    }


def render_card_html(card: dict[str, Any]) -> str:
    """Render a single ticket card as strictly HTML-escaped markup."""
    repo_slug = escape_html(card.get("repo_slug") or "")
    ticket_num = int(card.get("ticket") or 0)
    raw_title = str(card.get("title") or "").strip() or f"Ticket #{ticket_num}"
    title = escape_html(raw_title)
    harness_raw = str(card.get("harness") or "unknown").strip().lower()
    harness_cls = re.sub(r"[^a-z0-9_-]", "", harness_raw) or "unknown"
    harness = escape_html(harness_raw or "unknown")
    model = escape_html(card.get("model") or "")
    attempt = int(card.get("attempt") or 0)
    turns = int(card.get("turns") or 0)
    age = escape_html(card.get("age") or "—")

    issue_url = safe_github_url(str(card.get("issue_url") or ""))
    pr_url = safe_github_url(str(card.get("pr_url") or ""))

    if issue_url:
        title_html = (
            f'<a class="card-title-link" href="{escape_html(issue_url)}" '
            f'target="_blank" rel="noopener noreferrer">'
            f'<span class="ticket-id">#{ticket_num}</span> {title}</a>'
        )
    else:
        title_html = (
            f'<span class="card-title-text"><span class="ticket-id">#{ticket_num}</span> {title}</span>'
        )

    meta_parts: list[str] = []
    if model:
        meta_parts.append(f'<span class="meta-item meta-model">{model}</span>')
    meta_parts.append(f'<span class="meta-item">att {attempt}</span>')
    meta_parts.append(f'<span class="meta-item">{turns}t</span>')

    link_parts: list[str] = []
    if issue_url:
        link_parts.append(
            f'<a class="card-link" href="{escape_html(issue_url)}" '
            f'target="_blank" rel="noopener noreferrer">Issue #{ticket_num}</a>'
        )
    if pr_url:
        link_parts.append(
            f'<a class="card-link card-link-pr" href="{escape_html(pr_url)}" '
            f'target="_blank" rel="noopener noreferrer">{escape_html(_pr_label(pr_url))}</a>'
        )

    return (
        '<article class="card">'
        '<div class="card-top">'
        f'<span class="repo-badge">{repo_slug}</span>'
        f'<span class="harness-pill harness-{harness_cls}">{harness}</span>'
        "</div>"
        f'<h3 class="card-title">{title_html}</h3>'
        f'<div class="card-meta">{"".join(meta_parts)}</div>'
        '<div class="card-foot">'
        f'<span class="card-age">{age}</span>'
        f'<span class="card-links">{"".join(link_parts)}</span>'
        "</div>"
        "</article>"
    )


def format_cli_board(state: dict[str, Any]) -> str:
    """Format a compact terminal Kanban summary grouped by column."""
    counts = state.get("counts") or {}
    repos = state.get("repos") or []
    filters = state.get("filters") or {}
    columns = state.get("columns") or []

    summary_bits = [f"{col['label']} {col['count']}" for col in columns]
    lines: list[str] = [
        f"groundhog-agency board | {len(repos)} repos | {counts.get('total', 0)} tickets"
        f" ({' · '.join(summary_bits)})",
        f"Filters: repo={filters.get('repo') or 'all'}  harness={filters.get('harness') or 'all'}",
    ]
    if repos:
        repo_names = ", ".join(str(r.get("slug") or "") for r in repos if r.get("slug"))
        if repo_names:
            lines.append(f"Repos: {repo_names}")

    for col in columns:
        lines.append("")
        lines.append(f"{col['label']} ({col['count']})")
        col_cards = col.get("cards") or []
        if not col_cards:
            lines.append("  (none)")
            continue
        for card in col_cards:
            slug = str(card.get("repo_slug") or "")
            ticket_num = int(card.get("ticket") or 0)
            title = str(card.get("title") or "").strip() or f"Ticket #{ticket_num}"
            harness = str(card.get("harness") or "unknown")
            model = str(card.get("model") or "").strip()
            attempt = int(card.get("attempt") or 0)
            turns = int(card.get("turns") or 0)
            age = str(card.get("age") or "—")
            pr_url = str(card.get("pr_url") or "")

            details: list[str] = [harness]
            if model:
                details.append(model)
            if attempt or turns:
                details.append(f"att {attempt}")
                details.append(f"{turns}t")
            details.append(age)
            detail_str = " · ".join(details)
            suffix = f"  PR: {pr_url}" if pr_url else ""
            lines.append(f"  [{slug}] #{ticket_num} {title}  ({detail_str}){suffix}")

    return "\n".join(lines)


BOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>groundhog-agency · Board</title>
<style>
  :root {
    --canvas: #f6f5f2;
    --surface: #ffffff;
    --track: #eeece6;
    --border: #dfddd6;
    --border-strong: #c8c5bc;
    --ink: #18181b;
    --ink-muted: #52525b;
    --link: #1d4ed8;
    --col-ready: #64748b;
    --col-progress: #b45309;
    --col-review: #1d4ed8;
    --col-human: #c2410c;
    --col-done: #15803d;
    --font-sans: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    --font-mono: ui-monospace, "SFMono-Regular", Menlo, Monaco, Consolas, monospace;
  }

  * { box-sizing: border-box; }

  html, body {
    margin: 0;
    padding: 0;
    background: var(--canvas);
    color: var(--ink);
    font-family: var(--font-sans);
    font-size: 13px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
  }

  .topbar {
    position: sticky;
    top: 0;
    z-index: 20;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 9px 16px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
  }

  .brand {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }

  .brand-title {
    margin: 0;
    font-size: 15px;
    font-weight: 700;
    letter-spacing: -0.015em;
    color: var(--ink);
    white-space: nowrap;
  }

  .brand-sub {
    color: var(--ink-muted);
    font-weight: 500;
  }

  .live-status {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    color: var(--ink-muted);
    font-family: var(--font-mono);
    font-size: 13px;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .live-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--col-done);
    display: inline-block;
  }

  .live-dot.error {
    background: var(--col-human);
  }

  .summary-strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 5px;
  }

  .summary-chip {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 7px;
    border: 1px solid var(--border);
    border-radius: 4px;
    background: var(--canvas);
    color: var(--ink);
    font-size: 13px;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .summary-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex-shrink: 0;
  }

  .summary-count {
    font-family: var(--font-mono);
    font-weight: 600;
  }

  .controls {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 7px;
  }

  .control-label {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    color: var(--ink-muted);
    font-size: 13px;
    min-width: 0;
  }

  select, button {
    font-family: var(--font-sans);
    font-size: 13px;
    color: var(--ink);
    background: var(--surface);
    border: 1px solid var(--border-strong);
    border-radius: 4px;
    padding: 4px 8px;
    line-height: 1.3;
    max-width: 170px;
  }

  select:focus-visible, button:focus-visible, a:focus-visible {
    outline: 2px solid var(--link);
    outline-offset: 1px;
  }

  button.refresh-btn {
    cursor: pointer;
    font-weight: 600;
    background: var(--ink);
    color: #ffffff;
    border-color: var(--ink);
    padding: 5px 12px;
  }

  button.refresh-btn:hover {
    background: #27272a;
  }

  button.refresh-btn:disabled {
    opacity: 0.6;
    cursor: wait;
  }

  .board-wrap {
    padding: 16px 18px 28px;
    overflow-x: auto;
  }

  .board-grid {
    display: grid;
    grid-template-columns: repeat(5, minmax(236px, 1fr));
    gap: 12px;
    align-items: start;
  }

  .column {
    background: var(--track);
    border: 1px solid var(--border);
    border-radius: 6px;
    min-height: 180px;
    display: flex;
    flex-direction: column;
  }

  .column-head {
    padding: 10px 12px;
    border-bottom: 1px solid var(--border);
    border-top: 3px solid var(--col-ready);
    border-radius: 5px 5px 0 0;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }

  .column[data-col="ready"] .column-head { border-top-color: var(--col-ready); }
  .column[data-col="in_progress"] .column-head { border-top-color: var(--col-progress); }
  .column[data-col="review"] .column-head { border-top-color: var(--col-review); }
  .column[data-col="needs_human"] .column-head { border-top-color: var(--col-human); }
  .column[data-col="done"] .column-head { border-top-color: var(--col-done); }

  .column-title {
    margin: 0;
    font-size: 13px;
    font-weight: 700;
    color: var(--ink);
    letter-spacing: 0.01em;
  }

  .column-count {
    font-family: var(--font-mono);
    font-size: 13px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    color: var(--ink-muted);
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 1px 7px;
  }

  .column-body {
    padding: 10px;
    display: flex;
    flex-direction: column;
    gap: 9px;
  }

  .empty-col {
    padding: 18px 8px;
    text-align: center;
    color: var(--ink-muted);
    font-size: 13px;
    border: 1px dashed var(--border-strong);
    border-radius: 4px;
    background: rgba(255, 255, 255, 0.45);
  }

  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 5px;
    padding: 10px 11px;
    display: flex;
    flex-direction: column;
    gap: 7px;
  }

  .card:hover {
    border-color: var(--border-strong);
  }

  .card-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }

  .repo-badge {
    font-family: var(--font-mono);
    font-size: 13px;
    color: var(--ink-muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    min-width: 0;
  }

  .harness-pill {
    font-family: var(--font-mono);
    font-size: 13px;
    font-weight: 600;
    padding: 1px 7px;
    border-radius: 4px;
    border: 1px solid #bfdbfe;
    background: #eff6ff;
    color: #1e40af;
    flex-shrink: 0;
  }

  .harness-unknown {
    background: #f4f4f5;
    color: #3f3f46;
    border-color: #e4e4e7;
  }

  .card-title {
    margin: 0;
    font-size: 14px;
    font-weight: 600;
    line-height: 1.35;
    color: var(--ink);
    word-break: break-word;
  }

  .card-title-link {
    color: var(--ink);
    text-decoration: none;
  }

  .card-title-link:hover {
    color: var(--link);
    text-decoration: underline;
  }

  .ticket-id {
    font-family: var(--font-mono);
    color: var(--ink-muted);
    font-weight: 600;
  }

  .card-meta {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 5px 8px;
    font-family: var(--font-mono);
    font-size: 13px;
    font-variant-numeric: tabular-nums;
    color: var(--ink-muted);
  }

  .meta-model {
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .card-foot {
    padding-top: 6px;
    border-top: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-size: 13px;
  }

  .card-age {
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
    color: var(--ink-muted);
    white-space: nowrap;
  }

  .card-links {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    white-space: nowrap;
  }

  .card-link {
    color: var(--link);
    font-weight: 600;
    text-decoration: none;
  }

  .card-link:hover {
    text-decoration: underline;
  }

  .error-banner {
    display: none;
    margin: 12px 18px 0;
    padding: 9px 12px;
    border: 1px solid #fdba74;
    background: #fff7ed;
    color: #9a3412;
    border-radius: 5px;
    font-size: 13px;
  }

  .error-banner.visible {
    display: block;
  }

  @media (max-width: 768px) {
    .topbar {
      padding: 10px 12px;
      gap: 8px;
    }
    .brand {
      width: 100%;
      justify-content: space-between;
      flex-wrap: wrap;
    }
    .summary-strip {
      width: 100%;
    }
    .controls {
      width: 100%;
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 8px;
    }
    .control-label {
      display: flex;
      flex-direction: column;
      align-items: stretch;
      gap: 3px;
      min-width: 0;
    }
    .controls select {
      width: 100%;
      min-width: 0;
      max-width: 100%;
    }
    .controls .refresh-btn {
      grid-column: 1 / -1;
      width: 100%;
      max-width: none;
    }
    .board-wrap {
      padding: 12px;
      overflow-x: hidden;
    }
    .board-grid {
      grid-template-columns: minmax(0, 1fr);
      gap: 12px;
    }
    .column {
      min-height: auto;
      min-width: 0;
    }
    .card {
      min-width: 0;
    }
  }
</style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <h1 class="brand-title">groundhog-agency <span class="brand-sub">/ Board</span></h1>
      <span class="live-status" id="live-status" aria-live="polite">
        <span class="live-dot" id="live-dot"></span>
        <span id="live-text">polling 5s</span>
      </span>
    </div>

    <div class="summary-strip" id="summary-strip" aria-label="Column summary counts">
      <span class="summary-chip"><span class="summary-dot" style="background:var(--col-ready)"></span>Ready <span class="summary-count" data-count="ready">0</span></span>
      <span class="summary-chip"><span class="summary-dot" style="background:var(--col-progress)"></span>In Progress <span class="summary-count" data-count="in_progress">0</span></span>
      <span class="summary-chip"><span class="summary-dot" style="background:var(--col-review)"></span>In Review / CI <span class="summary-count" data-count="review">0</span></span>
      <span class="summary-chip"><span class="summary-dot" style="background:var(--col-human)"></span>Needs Human <span class="summary-count" data-count="needs_human">0</span></span>
      <span class="summary-chip"><span class="summary-dot" style="background:var(--col-done)"></span>Done <span class="summary-count" data-count="done">0</span></span>
    </div>

    <div class="controls">
      <label class="control-label">
        Repo
        <select id="repo-filter" aria-label="Filter by repository">
          <option value="">All repos</option>
        </select>
      </label>
      <label class="control-label">
        Harness
        <select id="harness-filter" aria-label="Filter by harness">
          <option value="">All harnesses</option>
        </select>
      </label>
      <button type="button" class="refresh-btn" id="refresh-btn">Refresh</button>
    </div>
  </header>

  <div class="error-banner" id="error-banner" role="alert"></div>

  <main class="board-wrap">
    <section class="board-grid" id="board-grid" aria-label="Kanban columns">
      <div class="column" data-col="ready"><div class="column-head"><h2 class="column-title">Ready</h2><span class="column-count">0</span></div><div class="column-body"><div class="empty-col">No tickets</div></div></div>
      <div class="column" data-col="in_progress"><div class="column-head"><h2 class="column-title">In Progress</h2><span class="column-count">0</span></div><div class="column-body"><div class="empty-col">No tickets</div></div></div>
      <div class="column" data-col="review"><div class="column-head"><h2 class="column-title">In Review / CI</h2><span class="column-count">0</span></div><div class="column-body"><div class="empty-col">No tickets</div></div></div>
      <div class="column" data-col="needs_human"><div class="column-head"><h2 class="column-title">Needs Human</h2><span class="column-count">0</span></div><div class="column-body"><div class="empty-col">No tickets</div></div></div>
      <div class="column" data-col="done"><div class="column-head"><h2 class="column-title">Done</h2><span class="column-count">0</span></div><div class="column-body"><div class="empty-col">No tickets</div></div></div>
    </section>
  </main>

<script>
(function () {
  "use strict";

  const POLL_INTERVAL_MS = 5000;
  const repoSelect = document.getElementById("repo-filter");
  const harnessSelect = document.getElementById("harness-filter");
  const refreshBtn = document.getElementById("refresh-btn");
  const boardGrid = document.getElementById("board-grid");
  const liveDot = document.getElementById("live-dot");
  const liveText = document.getElementById("live-text");
  const errorBanner = document.getElementById("error-banner");

  function escHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeUrl(value) {
    if (typeof value !== "string") return "";
    const trimmed = value.trim();
    if (!/^https:\/\/(?:www\.)?github\.com\/[^\s]+$/i.test(trimmed)) return "";
    return trimmed;
  }

  function prLabel(url) {
    const m = /\/pull\/(\d+)(?:$|[/?#])/.exec(url);
    return m ? "PR #" + m[1] : "PR";
  }

  function renderCard(card) {
    const slug = escHtml(card.repo_slug || "");
    const num = Number(card.ticket) || 0;
    const rawTitle = (card.title || "").trim() || ("Ticket #" + num);
    const title = escHtml(rawTitle);
    const rawHarness = String(card.harness || "unknown").toLowerCase();
    const hClass = rawHarness.replace(/[^a-z0-9_-]/g, "") || "unknown";
    const harness = escHtml(rawHarness);
    const model = escHtml(card.model || "");
    const attempt = Number(card.attempt) || 0;
    const turns = Number(card.turns) || 0;
    const age = escHtml(card.age || "—");
    const issueUrl = safeUrl(card.issue_url || "");
    const prUrl = safeUrl(card.pr_url || "");

    const titleHtml = issueUrl
      ? '<a class="card-title-link" href="' + escHtml(issueUrl) + '" target="_blank" rel="noopener noreferrer"><span class="ticket-id">#' + num + "</span> " + title + "</a>"
      : '<span class="card-title-text"><span class="ticket-id">#' + num + "</span> " + title + "</span>";

    const meta = [];
    if (model) meta.push('<span class="meta-item meta-model">' + model + "</span>");
    meta.push('<span class="meta-item">att ' + attempt + "</span>");
    meta.push('<span class="meta-item">' + turns + "t</span>");

    const links = [];
    if (issueUrl) {
      links.push('<a class="card-link" href="' + escHtml(issueUrl) + '" target="_blank" rel="noopener noreferrer">Issue #' + num + "</a>");
    }
    if (prUrl) {
      links.push('<a class="card-link card-link-pr" href="' + escHtml(prUrl) + '" target="_blank" rel="noopener noreferrer">' + escHtml(prLabel(prUrl)) + "</a>");
    }

    return (
      '<article class="card">' +
      '<div class="card-top">' +
      '<span class="repo-badge" title="' + slug + '">' + slug + "</span>" +
      '<span class="harness-pill harness-' + hClass + '">' + harness + "</span>" +
      "</div>" +
      '<h3 class="card-title">' + titleHtml + "</h3>" +
      '<div class="card-meta">' + meta.join("") + "</div>" +
      '<div class="card-foot">' +
      '<span class="card-age">' + age + "</span>" +
      '<span class="card-links">' + links.join("") + "</span>" +
      "</div>" +
      "</article>"
    );
  }

  function syncRepoOptions(repos) {
    const current = repoSelect.value;
    const slugs = (repos || []).map(function (r) { return String(r.slug || ""); }).filter(Boolean);
    const existing = Array.from(repoSelect.options).slice(1).map(function (o) { return o.value; });
    if (existing.length === slugs.length && existing.every(function (v, i) { return v === slugs[i]; })) {
      return;
    }
    repoSelect.innerHTML = '<option value="">All repos</option>';
    slugs.forEach(function (slug) {
      const opt = document.createElement("option");
      opt.value = slug;
      opt.textContent = slug;
      repoSelect.appendChild(opt);
    });
    repoSelect.value = slugs.includes(current) ? current : "";
  }

  function syncHarnessOptions(harnesses) {
    const current = harnessSelect.value;
    const labels = (harnesses || []).map(function (h) { return String(h || ""); }).filter(Boolean);
    const existing = Array.from(harnessSelect.options).slice(1).map(function (o) { return o.value; });
    if (existing.length === labels.length && existing.every(function (v, i) { return v === labels[i]; })) {
      return;
    }
    harnessSelect.innerHTML = '<option value="">All harnesses</option>';
    labels.forEach(function (label) {
      const opt = document.createElement("option");
      opt.value = label;
      opt.textContent = label;
      harnessSelect.appendChild(opt);
    });
    harnessSelect.value = labels.includes(current) ? current : "";
  }

  function renderBoard(data) {
    syncRepoOptions(data.repos || []);
    syncHarnessOptions(data.harnesses || []);
    const counts = data.counts || {};
    document.querySelectorAll("[data-count]").forEach(function (el) {
      const key = el.getAttribute("data-count");
      el.textContent = String(counts[key] || 0);
    });

    const cols = data.columns || [];
    boardGrid.innerHTML = cols.map(function (col) {
      const id = escHtml(col.id || "");
      const label = escHtml(col.label || "");
      const count = Number(col.count) || 0;
      const cards = col.cards || [];
      const body = cards.length
        ? cards.map(renderCard).join("")
        : '<div class="empty-col">No tickets</div>';
      return (
        '<div class="column" data-col="' + id + '">' +
        '<div class="column-head">' +
        '<h2 class="column-title">' + label + "</h2>" +
        '<span class="column-count">' + count + "</span>" +
        "</div>" +
        '<div class="column-body">' + body + "</div>" +
        "</div>"
      );
    }).join("");

    liveDot.classList.remove("error");
    const ts = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    liveText.textContent = "updated " + ts + " · 5s";
    errorBanner.classList.remove("visible");
    errorBanner.textContent = "";
  }

  let inflight = false;
  async function refresh() {
    if (inflight) return;
    inflight = true;
    refreshBtn.disabled = true;
    try {
      const params = new URLSearchParams();
      if (repoSelect.value) params.set("repo", repoSelect.value);
      if (harnessSelect.value) params.set("harness", harnessSelect.value);
      const qs = params.toString();
      const resp = await fetch("/api/board" + (qs ? "?" + qs : ""), { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      renderBoard(data);
    } catch (err) {
      liveDot.classList.add("error");
      liveText.textContent = "poll failed";
      errorBanner.textContent = "Unable to refresh board state: " + String(err);
      errorBanner.classList.add("visible");
    } finally {
      inflight = false;
      refreshBtn.disabled = false;
    }
  }

  repoSelect.addEventListener("change", refresh);
  harnessSelect.addEventListener("change", refresh);
  refreshBtn.addEventListener("click", refresh);

  refresh();
  window.setInterval(refresh, POLL_INTERVAL_MS);
})();
</script>
</body>
</html>
"""


class _BoardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        agency_dir: Path | str | None = None,
    ) -> None:
        self.agency_dir = agency_dir
        super().__init__(server_address, handler_cls)


class _BoardRequestHandler(BaseHTTPRequestHandler):
    server: _BoardHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path in {"/", "/index.html"}:
            self._send_bytes(
                200,
                "text/html; charset=utf-8",
                BOARD_HTML.encode("utf-8"),
                extra_headers={"Content-Security-Policy": _CSP_HEADER},
            )
            return
        if path == "/api/board":
            qs = parse_qs(parsed.query, keep_blank_values=False)
            repo = qs.get("repo", [None])[0]
            harness = qs.get("harness", [None])[0]
            state = load_board_state(
                agency_dir=self.server.agency_dir,
                repo=repo,
                harness=harness,
            )
            body = json.dumps(state, separators=(",", ":")).encode("utf-8")
            self._send_bytes(200, "application/json; charset=utf-8", body)
            return
        self._send_bytes(
            404,
            "application/json; charset=utf-8",
            b'{"error":"not_found"}',
        )


def create_server(
    port: int = DEFAULT_PORT,
    *,
    agency_dir: Path | str | None = None,
) -> ThreadingHTTPServer:
    """Create a loopback-only (`127.0.0.1`) HTTP server for the Kanban board."""
    if not isinstance(port, int) or isinstance(port, bool) or not (0 <= port <= 65535):
        raise ValueError(f"invalid port: {port!r}")
    return _BoardHTTPServer((BIND_HOST, port), _BoardRequestHandler, agency_dir=agency_dir)


def serve_board(
    port: int = DEFAULT_PORT,
    *,
    agency_dir: Path | str | None = None,
) -> int:
    """Serve the local Kanban UI strictly on `127.0.0.1:<port>` until interrupted."""
    server = create_server(port=port, agency_dir=agency_dir)
    actual_port = server.server_address[1]
    print(f"groundhog-agency board listening on http://{BIND_HOST}:{actual_port}/ (Ctrl-C to stop)")
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _resolve_agency_dir(agency_dir: Path | str | None = None) -> Path:
    board = _load_board()
    if agency_dir is not None:
        return Path(agency_dir).expanduser().resolve()
    return Path(board.agency_home())


def _ensure_safe_dir(directory: Path) -> Path:
    if directory.is_symlink():
        raise ValueError(f"refusing symlinked agency directory: {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(directory, 0o700)
    return directory


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_port_listening(port: int, host: str = BIND_HOST, timeout: float = 0.25) -> bool:
    if port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_pid_state(agency_dir: Path) -> dict[str, Any] | None:
    pid_path = agency_dir / PID_FILENAME
    if pid_path.is_symlink() or not pid_path.is_file():
        return None
    try:
        data = json.loads(pid_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    port = data.get("port")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        return None
    return data


def _write_pid_state(agency_dir: Path, state: dict[str, Any]) -> Path:
    safe_dir = _ensure_safe_dir(agency_dir)
    pid_path = safe_dir / PID_FILENAME
    if pid_path.is_symlink():
        raise ValueError(f"refusing symlinked PID file: {pid_path}")
    fd, tmp_name = tempfile.mkstemp(prefix=".board-pid-", suffix=".tmp", dir=str(safe_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.write("\n")
        with suppress(OSError):
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, pid_path)
    except OSError:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise
    return pid_path


def _remove_pid_state(agency_dir: Path) -> None:
    pid_path = agency_dir / PID_FILENAME
    if not pid_path.is_symlink() and pid_path.exists():
        with suppress(OSError):
            pid_path.unlink()


def daemon_status(*, agency_dir: Path | str | None = None) -> dict[str, Any]:
    """Return status of the background Kanban board daemon, pruning stale PID files."""
    resolved_dir = _resolve_agency_dir(agency_dir)
    log_path = resolved_dir / LOG_FILENAME
    state = _read_pid_state(resolved_dir)
    if state is None:
        return {"running": False, "pid": None, "port": None, "url": "", "log": str(log_path)}
    pid = int(state["pid"])
    port = int(state["port"])
    if _is_pid_alive(pid) and _is_port_listening(port):
        return {
            "running": True,
            "pid": pid,
            "port": port,
            "url": f"http://{BIND_HOST}:{port}/",
            "started_at": str(state.get("started_at") or ""),
            "log": str(log_path),
        }
    _remove_pid_state(resolved_dir)
    return {"running": False, "pid": None, "port": None, "url": "", "log": str(log_path)}


def start_daemon(
    port: int = DEFAULT_PORT,
    *,
    agency_dir: Path | str | None = None,
    wait_timeout: float = 4.0,
) -> dict[str, Any]:
    """Start the Kanban board web UI as a detached background daemon on `127.0.0.1`."""
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        raise ValueError(f"invalid daemon port: {port!r}")
    resolved_dir = _ensure_safe_dir(_resolve_agency_dir(agency_dir))
    current = daemon_status(agency_dir=resolved_dir)
    if current["running"]:
        return {**current, "already_running": True}

    if _is_port_listening(port):
        raise RuntimeError(f"port {port} on {BIND_HOST} is already in use by another process")

    log_path = resolved_dir / LOG_FILENAME
    if log_path.is_symlink():
        raise ValueError(f"refusing symlinked log file: {log_path}")

    cmd = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "up",
        "--foreground",
        "--port",
        str(port),
        "--agency-dir",
        str(resolved_dir),
    ]
    with log_path.open("a", encoding="utf-8") as log_fh:
        with suppress(OSError):
            os.chmod(log_path, 0o600)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
            close_fds=True,
        )

    deadline = time.monotonic() + max(0.2, wait_timeout)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"board daemon exited early (code {proc.returncode}); see {log_path}")
        if _is_port_listening(port, timeout=0.15):
            state: dict[str, Any] = {
                "pid": proc.pid,
                "port": port,
                "host": BIND_HOST,
                "url": f"http://{BIND_HOST}:{port}/",
                "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            _write_pid_state(resolved_dir, state)
            return {
                "running": True,
                "already_running": False,
                "pid": proc.pid,
                "port": port,
                "url": state["url"],
                "started_at": state["started_at"],
                "log": str(log_path),
            }
        time.sleep(0.05)

    with suppress(OSError):
        proc.terminate()
    raise RuntimeError(f"board daemon did not bind {BIND_HOST}:{port} within {wait_timeout:.1f}s")


def stop_daemon(
    *,
    agency_dir: Path | str | None = None,
    wait_timeout: float = 3.0,
) -> dict[str, Any]:
    """Stop the background Kanban board daemon if running."""
    resolved_dir = _resolve_agency_dir(agency_dir)
    state = _read_pid_state(resolved_dir)
    if state is None:
        return {"stopped": False, "was_running": False, "pid": None}
    pid = int(state["pid"])
    if not _is_pid_alive(pid):
        _remove_pid_state(resolved_dir)
        return {"stopped": False, "was_running": False, "pid": pid}

    with suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + max(0.2, wait_timeout)
    while time.monotonic() < deadline and _is_pid_alive(pid):
        time.sleep(0.05)
    if _is_pid_alive(pid):
        with suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        time.sleep(0.05)
    _remove_pid_state(resolved_dir)
    return {"stopped": True, "was_running": True, "pid": pid}


def restart_daemon(
    port: int = DEFAULT_PORT,
    *,
    agency_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Restart the background Kanban board daemon."""
    stop_daemon(agency_dir=agency_dir)
    return start_daemon(port=port, agency_dir=agency_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agency-board",
        description="Local multi-project Kanban CLI and background loopback daemon for groundhog-agency.",
    )
    parser.add_argument("--agency-dir", default=None, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd")

    p_cli = sub.add_parser("cli", help="Print compact terminal Kanban summary (default)")
    p_cli.add_argument("--repo", default=None, help="filter by repository slug (owner/repo)")
    p_cli.add_argument(
        "--harness",
        default=None,
        help="filter by runtime/harness label",
    )
    p_cli.add_argument("--agency-dir", default=None, help=argparse.SUPPRESS)

    p_up = sub.add_parser(
        "up",
        aliases=["start", "serve"],
        help="Start the local 127.0.0.1 Kanban web UI (background daemon by default)",
    )
    p_up.add_argument("--port", type=int, default=DEFAULT_PORT, help="loopback port (default: 8765)")
    p_up.add_argument(
        "--foreground",
        action="store_true",
        help="run attached in the foreground instead of daemonising",
    )
    p_up.add_argument("--agency-dir", default=None, help=argparse.SUPPRESS)

    p_down = sub.add_parser("down", aliases=["stop"], help="Stop the background Kanban daemon")
    p_down.add_argument("--agency-dir", default=None, help=argparse.SUPPRESS)

    p_restart = sub.add_parser("restart", help="Restart the background Kanban daemon")
    p_restart.add_argument("--port", type=int, default=DEFAULT_PORT, help="loopback port (default: 8765)")
    p_restart.add_argument("--agency-dir", default=None, help=argparse.SUPPRESS)

    p_status = sub.add_parser("status", help="Show background Kanban daemon status")
    p_status.add_argument("--agency-dir", default=None, help=argparse.SUPPRESS)

    sub.add_parser("sync", help="Run ops.py sync --all across all registered repos")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.cmd or "cli"
    agency_dir = getattr(args, "agency_dir", None)
    try:
        if cmd == "cli":
            state = load_board_state(
                agency_dir=agency_dir,
                repo=getattr(args, "repo", None),
                harness=getattr(args, "harness", None),
            )
            print(format_cli_board(state))
            return 0
        if cmd in {"up", "start", "serve"}:
            if args.foreground:
                return serve_board(port=args.port, agency_dir=agency_dir)
            info = start_daemon(port=args.port, agency_dir=agency_dir)
            note = "already running" if info.get("already_running") else "started"
            print(f"groundhog-agency board {note}: {info['url']} (pid {info['pid']}, log {info['log']})")
            return 0
        if cmd in {"down", "stop"}:
            info = stop_daemon(agency_dir=agency_dir)
            if info["stopped"]:
                print(f"groundhog-agency board stopped (pid {info['pid']})")
            else:
                print("groundhog-agency board is not running")
            return 0
        if cmd == "restart":
            info = restart_daemon(port=args.port, agency_dir=agency_dir)
            print(f"groundhog-agency board restarted: {info['url']} (pid {info['pid']})")
            return 0
        if cmd == "status":
            info = daemon_status(agency_dir=agency_dir)
            if info["running"]:
                print(f"running: {info['url']} (pid {info['pid']}, log {info['log']})")
                return 0
            print("stopped")
            return 1
        if cmd == "sync":
            ops_path = HERE / "ops.py"
            if not ops_path.is_file():
                raise RuntimeError(f"ops.py not found next to {Path(__file__).name}")
            proc = subprocess.run([sys.executable, "-I", str(ops_path), "sync", "--all"], check=False)
            return int(proc.returncode)
    except (RuntimeError, ValueError) as exc:
        print(f"agency-board: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
