#!/usr/bin/env python3
"""Central SQLite telemetry ledger and repository registry for groundhog-agency.

Manages `~/.agency/repos.json` and `~/.agency/board.db` (or `$AGENCY_HOME`) using
stdlib `sqlite3` in WAL mode with `0700` directory and `0600` file permissions,
refusing symlinked `~/.agency`, database, or registry targets.

Stdlib only (Python 3.9+). Telemetry writes are best-effort and never crash or
block callers if SQLite is locked or unavailable.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import sqlite3
import tempfile
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_BUSY_TIMEOUT_MS = 2000

VALID_EVENTS = frozenset(
    {
        "ready",
        "claimed",
        "implementing",
        "precheck_fail",
        "precheck_pass",
        "review_pass",
        "review_fail",
        "shipped",
        "needs_human",
        "merged",
    }
)

EVENT_TO_COLUMN: dict[str, str] = {
    "ready": "ready",
    "claimed": "in_progress",
    "implementing": "in_progress",
    "precheck_fail": "in_progress",
    "precheck_pass": "review",
    "review_pass": "review",
    "review_fail": "in_progress",
    "shipped": "shipped",
    "needs_human": "needs_human",
    "merged": "merged",
}

VALID_HARNESSES = frozenset({"claude", "agy", "codex", "unknown"})
_HARNESS_ALIASES: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "agy": "agy",
    "antigravity": "agy",
    "codex": "codex",
    "unknown": "unknown",
}

_GITHUB_REMOTE_PATTERNS = (
    re.compile(r"^git@github\.com:([^/]+/[^/]+?)(?:\.git)?$"),
    re.compile(r"^https?://(?:[^@]+@)?github\.com/([^/]+/[^/]+?)(?:\.git)?/?$"),
    re.compile(r"^ssh://git@github\.com/([^/]+/[^/]+?)(?:\.git)?/?$"),
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS repos (
    slug TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    policy TEXT NOT NULL DEFAULT 'unknown',
    registered_at TEXT NOT NULL,
    last_synced_at TEXT
);

CREATE TABLE IF NOT EXISTS tickets (
    repo_slug TEXT NOT NULL,
    ticket INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    "column" TEXT NOT NULL DEFAULT 'ready',
    last_event TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL DEFAULT 'unknown',
    model TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 0,
    turns INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_slug, ticket)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_slug TEXT NOT NULL,
    ticket INTEGER NOT NULL,
    event TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    "column" TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL DEFAULT 'unknown',
    model TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 0,
    turns INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_repo_ticket ON events (repo_slug, ticket, id);
CREATE INDEX IF NOT EXISTS idx_events_recorded_at ON events (recorded_at);
"""


class UnsafeBoardPath(RuntimeError):
    """Raised when `~/.agency`, `board.db`, or `repos.json` is a symlink or invalid path."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def agency_home(override: Path | str | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    env = os.environ.get("AGENCY_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".agency"


def _ensure_safe_dir(root: Path, *, create: bool = True) -> Path:
    if root.is_symlink():
        raise UnsafeBoardPath(f"{root} is a symlink")
    if root.exists():
        if not root.is_dir():
            raise UnsafeBoardPath(f"{root} is not a directory")
    elif create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink():
            raise UnsafeBoardPath(f"{root} is a symlink")
    else:
        return root
    with suppress(OSError):
        os.chmod(root, 0o700)
    return root


def _check_safe_file(path: Path) -> None:
    if path.is_symlink():
        raise UnsafeBoardPath(f"{path} is a symlink")
    if path.exists() and not path.is_file():
        raise UnsafeBoardPath(f"{path} is not a regular file")


def _parse_github_url(url: str) -> str | None:
    cleaned = url.strip()
    for pat in _GITHUB_REMOTE_PATTERNS:
        m = pat.match(cleaned)
        if m:
            return m.group(1)
    return None


def _git_config_path(project: Path) -> Path | None:
    dot_git = project / ".git"
    if dot_git.is_dir():
        cfg = dot_git / "config"
        return cfg if cfg.is_file() else None
    if dot_git.is_file():
        try:
            first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        except (OSError, IndexError):
            return None
        if not first.lower().startswith("gitdir:"):
            return None
        raw_dir = first.split(":", 1)[1].strip()
        gitdir = Path(raw_dir)
        if not gitdir.is_absolute():
            gitdir = (project / gitdir).resolve()
        commondir_file = gitdir / "commondir"
        if commondir_file.is_file():
            try:
                rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                common = Path(rel)
                if not common.is_absolute():
                    common = (gitdir / common).resolve()
                cfg = common / "config"
                if cfg.is_file():
                    return cfg
            except OSError:
                pass
        cfg = gitdir / "config"
        return cfg if cfg.is_file() else None
    return None


def detect_repo_slug(project: Path | str) -> str:
    """Return `owner/repo` from `.git/config` origin remote, or fallback to directory name."""
    root = Path(project).resolve()
    cfg_path = _git_config_path(root)
    if cfg_path is not None:
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(cfg_path, encoding="utf-8")
        except (configparser.Error, OSError):
            parser = None
        if parser is not None and parser.has_section('remote "origin"'):
            url = parser.get('remote "origin"', "url", fallback="")
            slug = _parse_github_url(url)
            if slug:
                return slug
    return root.name or "unknown"


def detect_harness(explicit: str | None = None) -> str:
    """Attribute telemetry to `claude`, `agy`, `codex`, or `unknown`."""
    if explicit is not None:
        return _HARNESS_ALIASES.get(explicit.strip().lower(), "unknown")
    env_harness = os.environ.get("AGENCY_HARNESS")
    if env_harness:
        return _HARNESS_ALIASES.get(env_harness.strip().lower(), "unknown")
    if any(
        os.environ.get(k) for k in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_AGENT", "AGY_CONVERSATION_ID")
    ):
        return "agy"
    if any(os.environ.get(k) for k in ("CLAUDE_PROJECT_DIR", "CLAUDE_CODE_ENTRYPOINT", "CLAUDECODE")):
        return "claude"
    if any(os.environ.get(k) for k in ("CODEX_CI", "CODEX_SANDBOX", "CODEX_THREAD_ID")):
        return "codex"
    return "unknown"


def _parse_ticket(ticket: int | str) -> int | None:
    if isinstance(ticket, bool):
        return None
    if isinstance(ticket, int):
        return ticket if ticket > 0 else None
    raw = str(ticket).strip().lstrip("#")
    if not raw.isdigit():
        return None
    val = int(raw)
    return val if val > 0 else None


def open_db(
    *,
    agency_dir: Path | str | None = None,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> sqlite3.Connection:
    """Open and initialise `~/.agency/board.db` in WAL mode with strict permissions."""
    root = _ensure_safe_dir(agency_home(agency_dir), create=True)
    db_path = root / "board.db"
    _check_safe_file(db_path)
    for suffix in ("-wal", "-shm"):
        _check_safe_file(Path(f"{db_path}{suffix}"))

    if not db_path.exists():
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(db_path, flags, 0o600)
        os.close(fd)
    with suppress(OSError):
        os.chmod(db_path, 0o600)

    timeout_ms = max(0, int(busy_timeout_ms))
    conn = sqlite3.connect(str(db_path), timeout=timeout_ms / 1000.0)
    try:
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(_SCHEMA_SQL)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists() and not sidecar.is_symlink():
                with suppress(OSError):
                    os.chmod(sidecar, 0o600)
    except BaseException:
        conn.close()
        raise
    return conn


def _write_json_atomic(root: Path, filename: str, payload: object) -> Path:
    dst = root / filename
    _check_safe_file(dst)
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=root, prefix=f".{filename}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        with suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
        with suppress(OSError):
            os.chmod(dst, 0o600)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise
    return dst


def load_repos(*, agency_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Load registered repositories from `~/.agency/repos.json`."""
    root = _ensure_safe_dir(agency_home(agency_dir), create=False)
    path = root / "repos.json"
    _check_safe_file(path)
    if not path.exists():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    raw_list = loaded.get("repos") if isinstance(loaded, dict) else loaded
    if not isinstance(raw_list, list):
        return []
    return [item for item in raw_list if isinstance(item, dict) and isinstance(item.get("path"), str)]


def register_repo(
    path: Path | str,
    *,
    slug: str | None = None,
    policy: str = "unknown",
    agency_dir: Path | str | None = None,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> dict[str, Any]:
    """Register or update a repository in `~/.agency/repos.json` and `board.db`."""
    root = _ensure_safe_dir(agency_home(agency_dir), create=True)
    repo_path = str(Path(path).resolve())
    resolved_slug = (slug or "").strip() or detect_repo_slug(repo_path)
    resolved_policy = (policy or "unknown").strip() or "unknown"
    now = _utc_now()

    existing = load_repos(agency_dir=root)
    kept: list[dict[str, Any]] = []
    registered_at = now
    for item in existing:
        item_slug = str(item.get("slug") or "")
        item_path = str(item.get("path") or "")
        if item_slug == resolved_slug or item_path == repo_path:
            if isinstance(item.get("registered_at"), str) and item["registered_at"]:
                registered_at = item["registered_at"]
            continue
        kept.append(item)

    entry: dict[str, Any] = {
        "slug": resolved_slug,
        "path": repo_path,
        "policy": resolved_policy,
        "registered_at": registered_at,
        "updated_at": now,
    }
    kept.append(entry)
    kept.sort(key=lambda r: (str(r.get("slug") or ""), str(r.get("path") or "")))
    _write_json_atomic(root, "repos.json", {"repos": kept})

    with suppress(sqlite3.Error, OSError):
        conn = open_db(agency_dir=root, busy_timeout_ms=busy_timeout_ms)
        try:
            conn.execute(
                """
                INSERT INTO repos (slug, path, policy, registered_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    path = excluded.path,
                    policy = CASE
                        WHEN excluded.policy != 'unknown' THEN excluded.policy
                        ELSE repos.policy
                    END
                """,
                (resolved_slug, repo_path, resolved_policy, registered_at),
            )
            conn.commit()
        finally:
            conn.close()

    return entry


def mark_repo_synced(
    repo_slug: str,
    path: Path | str = "",
    *,
    agency_dir: Path | str | None = None,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> bool:
    """Best-effort update of `repos.last_synced_at`."""
    slug = repo_slug.strip()
    if not slug:
        return False
    now = _utc_now()
    repo_path = str(Path(path).resolve()) if path else ""
    try:
        conn = open_db(agency_dir=agency_dir, busy_timeout_ms=busy_timeout_ms)
        try:
            conn.execute(
                """
                INSERT INTO repos (slug, path, policy, registered_at, last_synced_at)
                VALUES (?, ?, 'unknown', ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    path = CASE WHEN excluded.path != '' THEN excluded.path ELSE repos.path END,
                    last_synced_at = excluded.last_synced_at
                """,
                (slug, repo_path, now, now),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except (sqlite3.Error, OSError, UnsafeBoardPath):
        return False


def record_event(
    *,
    repo_slug: str,
    ticket: int | str,
    event: str,
    title: str = "",
    column: str | None = None,
    harness: str | None = None,
    model: str = "",
    attempt: int | None = None,
    turns: int | None = None,
    pr_url: str = "",
    recorded_at: str | None = None,
    agency_dir: Path | str | None = None,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> bool:
    """Best-effort record of a ticket lifecycle transition in `~/.agency/board.db`."""
    slug = repo_slug.strip()
    ticket_num = _parse_ticket(ticket)
    ev = event.strip().lower()
    if not slug or ticket_num is None or ev not in VALID_EVENTS:
        return False

    resolved_column = (column or "").strip() or EVENT_TO_COLUMN[ev]
    resolved_harness = detect_harness(harness)
    resolved_title = title.strip()
    resolved_model = model.strip()
    resolved_pr_url = pr_url.strip()
    ev_attempt = max(0, int(attempt)) if attempt is not None else 0
    ev_turns = max(0, int(turns)) if turns is not None else 0
    ts = (recorded_at or "").strip() or _utc_now()

    try:
        conn = open_db(agency_dir=agency_dir, busy_timeout_ms=busy_timeout_ms)
        try:
            conn.execute(
                """
                INSERT INTO events (
                    repo_slug, ticket, event, title, "column", harness,
                    model, attempt, turns, pr_url, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    ticket_num,
                    ev,
                    resolved_title,
                    resolved_column,
                    resolved_harness,
                    resolved_model,
                    ev_attempt,
                    ev_turns,
                    resolved_pr_url,
                    ts,
                ),
            )
            conn.execute(
                """
                INSERT INTO tickets (
                    repo_slug, ticket, title, "column", last_event, harness,
                    model, attempt, turns, pr_url, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_slug, ticket) DO UPDATE SET
                    title = CASE
                        WHEN excluded.title != '' THEN excluded.title
                        ELSE tickets.title
                    END,
                    "column" = excluded."column",
                    last_event = excluded.last_event,
                    harness = CASE
                        WHEN excluded.harness != 'unknown' THEN excluded.harness
                        ELSE tickets.harness
                    END,
                    model = CASE
                        WHEN excluded.model != '' THEN excluded.model
                        ELSE tickets.model
                    END,
                    attempt = CASE
                        WHEN ? IS NOT NULL THEN excluded.attempt
                        ELSE tickets.attempt
                    END,
                    turns = CASE
                        WHEN ? IS NOT NULL THEN excluded.turns
                        ELSE tickets.turns
                    END,
                    pr_url = CASE
                        WHEN excluded.pr_url != '' THEN excluded.pr_url
                        ELSE tickets.pr_url
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    slug,
                    ticket_num,
                    resolved_title,
                    resolved_column,
                    ev,
                    resolved_harness,
                    resolved_model,
                    ev_attempt,
                    ev_turns,
                    resolved_pr_url,
                    ts,
                    attempt,
                    turns,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except (sqlite3.Error, OSError, UnsafeBoardPath):
        return False
