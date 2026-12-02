#!/usr/bin/env python3
"""groundhog-agency deterministic Git/GitHub orchestration CLI.

Replaces repetitive orchestrator tool turns with single-shot subcommands:
  sync   Pull default branch, flag failed agent-authored PRs, list in-progress work
  pick   Filter CODEOWNERS-authored ready tickets, resolve blockers, order, check disjoint files
  claim  Swap `ready-for-agent` for `in-progress` via `agent-gh` (with `gh` fallback)
  ship   Validate diff via `guards.diff_problems`, check repo policy, push, open PR, queue merge/labels
  watch  Check open agent-authored or specific PRs without `git pull` and label failed tickets
  digest Combine `gtq.py` verdict metrics with open issue counts and open agent-authored PR summary
  handoff Spawn a fresh continuation session after updating `STATUS.md`
  ws     Create, diff, inspect, and safely clean CoW per-ticket workspaces under `.ws/t-<N>`
  board  Render local multi-project Kanban board via CLI (`--cli`) or loopback web UI (`--serve`)

Stdlib only (Python 3.9+). Outputs compact JSON on stdout.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import importlib.util
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

HERE = Path(__file__).resolve().parent

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
ISSUE_REF_RE = re.compile(r"#(\d+)")
BLOCKED_LINE_RE = re.compile(r"^\s*(?:[-*•]\s*)?blocked\s+by\b(.*)$", re.IGNORECASE | re.MULTILINE)
CODEOWNER_USER_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))(?![A-Za-z0-9_/-])")
BOT_COMMITTER_RE = re.compile(
    r"^\s*Bot committer:\s*([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))\[bot\](?:\s|$)",
    re.IGNORECASE | re.MULTILINE,
)
SIZE_TOKEN_RE = re.compile(r"\b(XL|L|M|S)\b", re.IGNORECASE)
PR_NUM_RE = re.compile(r"/pull/(\d+)(?:$|[/?#])")
TICKET_CLOSE_RE = re.compile(r"\b(?:closes|fixes|resolves)\s+#(\d+)\b", re.IGNORECASE)
TICKET_BRANCH_RE = re.compile(r"\bt-(\d+)\b")

FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"})
FAILED_STATES = frozenset({"FAILURE", "ERROR"})
PASSING_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
PENDING_STATES = frozenset({"PENDING", "EXPECTED"})
_PR_JSON_FIELDS = "number,title,headRefName,body,state,mergedAt,statusCheckRollup,isDraft"
SIZE_RANK = {"XL": 4, "L": 3, "M": 2, "S": 1}

_GITHUB_REMOTE_PATTERNS = (
    re.compile(r"^git@github\.com:([^/]+/[^/]+?)(?:\.git)?$"),
    re.compile(r"^https?://(?:[^@]+@)?github\.com/([^/]+/[^/]+?)(?:\.git)?/?$"),
    re.compile(r"^ssh://git@github\.com/([^/]+/[^/]+?)(?:\.git)?/?$"),
)

GRAPHQL_MAX_FILES = 50
GRAPHQL_MAX_PAYLOAD_BYTES = 25 * 1024 * 1024
_CREATE_COMMIT_MUTATION = (
    "mutation($input: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $input) { commit { oid } } }"
)


def _load_guards() -> ModuleType:
    name = "guards_for_ops"
    spec = importlib.util.spec_from_file_location(name, HERE / "guards.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_gtq() -> ModuleType:
    name = "gtq_for_ops"
    spec = importlib.util.spec_from_file_location(name, HERE / "gtq.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


guards = _load_guards()
gtq = _load_gtq()
_workspace_mod: ModuleType | None = None
_board_mod: ModuleType | None = None
_board_ui_mod: ModuleType | None = None
_runtime_env_mod: ModuleType | None = None


def _load_workspace() -> ModuleType:
    global _workspace_mod
    if _workspace_mod is None:
        name = "workspace_for_ops"
        spec = importlib.util.spec_from_file_location(name, HERE / "workspace.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        _workspace_mod = mod
    return _workspace_mod


def _load_board() -> ModuleType | None:
    global _board_mod
    if _board_mod is not None:
        return _board_mod
    board_path = HERE / "board.py"
    if not board_path.is_file():
        return None
    try:
        name = "board_for_ops"
        spec = importlib.util.spec_from_file_location(name, board_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        _board_mod = mod
    except Exception:
        return None
    return _board_mod


def _load_board_ui() -> ModuleType:
    global _board_ui_mod
    if _board_ui_mod is None:
        name = "board_ui_for_ops"
        spec = importlib.util.spec_from_file_location(name, HERE / "board_ui.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        _board_ui_mod = mod
    return _board_ui_mod


def _load_runtime_env() -> ModuleType:
    global _runtime_env_mod
    if _runtime_env_mod is not None:
        return _runtime_env_mod
    for candidate in (HERE / "env.py", HERE.parent / "runtime" / "env.py"):
        if candidate.is_file():
            name = "env_for_ops"
            existing = sys.modules.get(name)
            if existing is not None:
                _runtime_env_mod = existing
                return existing
            spec = importlib.util.spec_from_file_location(name, candidate)
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            _runtime_env_mod = mod
            return mod
    raise FileNotFoundError("harness/runtime/env.py not found")


def _emit_board_event(project: Path, *, repo_slug: str | None = None, **kwargs: Any) -> None:
    board = _load_board()
    if board is None:
        return
    with suppress(Exception):
        slug = (repo_slug or "").strip() or board.detect_repo_slug(project)
        board.record_event(repo_slug=slug, project=project, **kwargs)


def _ensure_repo_policy(
    project: Path,
    *,
    repo_slug: str | None = None,
    policy: str | None = None,
    agency_dir: Path | str | None = None,
) -> str:
    board = _load_board()
    if board is None:
        return "unknown"
    with suppress(Exception):
        slug = (repo_slug or "").strip() or board.detect_repo_slug(project)
        stored = board.get_repo_policy(slug, agency_dir=agency_dir)
        explicit = (policy or "").strip().lower()
        if explicit in {"autonomous", "human-review"}:
            if stored != explicit:
                board.register_repo(project, slug=slug, policy=explicit, agency_dir=agency_dir)
            return explicit
        if stored in {"autonomous", "human-review"}:
            return stored
        resolved = detect_repo_policy(project, slug=slug)
        board.register_repo(project, slug=slug, policy=resolved, agency_dir=agency_dir)
        return resolved
    return "unknown"


def register_repo(
    project: Path,
    *,
    slug: str | None = None,
    policy: str | None = None,
    agency_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Register `project` in `~/.agency/repos.json` and `board.db`, resolving unknown policy."""
    board = _load_board()
    if board is None:
        return None
    resolved_slug = (slug or "").strip() or board.detect_repo_slug(project)
    resolved_policy = (policy or "").strip().lower()
    if resolved_policy not in {"autonomous", "human-review"}:
        resolved_policy = detect_repo_policy(project, slug=resolved_slug)
    return dict(
        board.register_repo(
            project,
            slug=resolved_slug,
            policy=resolved_policy,
            agency_dir=agency_dir,
        )
    )


def _backfill_unknown_repo_policies(*, agency_dir: Path | str | None = None) -> None:
    board = _load_board()
    if board is None:
        return
    candidates: dict[str, Path] = {}
    with suppress(Exception):
        for item in board.load_repos(agency_dir=agency_dir):
            slug = str(item.get("slug") or "").strip()
            raw_path = str(item.get("path") or "").strip()
            pol = str(item.get("policy") or "").strip().lower()
            if slug and raw_path and pol not in {"autonomous", "human-review"}:
                candidates[slug] = Path(raw_path)
    with suppress(Exception):
        root = board.agency_home(agency_dir)
        db_path = root / "board.db"
        if db_path.exists() and not db_path.is_symlink():
            conn = board.open_db(agency_dir=agency_dir)
            try:
                rows = conn.execute(
                    "SELECT slug, path, policy FROM repos WHERE policy NOT IN ('autonomous', 'human-review')"
                ).fetchall()
                for slug, raw_path, _pol in rows:
                    s = str(slug or "").strip()
                    p = str(raw_path or "").strip()
                    if s and p:
                        candidates.setdefault(s, Path(p))
            finally:
                conn.close()
    for slug, repo_path in candidates.items():
        if not repo_path.is_dir():
            continue
        with suppress(Exception):
            resolved = detect_repo_policy(repo_path, slug=slug)
            board.register_repo(repo_path, slug=slug, policy=resolved, agency_dir=agency_dir)


def _mark_board_synced(project: Path, *, repo_slug: str | None = None) -> None:
    board = _load_board()
    if board is None:
        return
    with suppress(Exception):
        slug = (repo_slug or "").strip() or board.detect_repo_slug(project)
        policy = _ensure_repo_policy(project, repo_slug=slug)
        board.mark_repo_synced(slug, project, policy=policy)


@dataclass(frozen=True)
class Ticket:
    number: int
    title: str
    size: str
    size_rank: int
    risk_rank: int
    blocked_by: tuple[int, ...]
    expected_files: tuple[str, ...]


def _compact_json(payload: object) -> str:
    return json.dumps(payload, separators=(",", ":"))


def _resolve_bin(primary: str, fallback: str) -> str:
    found = shutil.which(primary) or shutil.which(fallback)
    if not found:
        raise RuntimeError(f"neither `{primary}` nor `{fallback}` was found on PATH")
    return found


def _run(
    cmd: Sequence[str],
    cwd: Path,
    *,
    timeout: int = 60,
    input_text: str | None = None,
    full_error: bool = False,
) -> str:
    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if input_text is not None:
        kwargs["input"] = input_text
    proc = subprocess.run(list(cmd), **kwargs)
    if proc.returncode != 0:
        raw_err = (proc.stderr or proc.stdout or "command failed").strip()
        if full_error:
            msg = raw_err or "command failed"
        else:
            detail = raw_err.splitlines()
            msg = detail[-1] if detail else "command failed"
        raise RuntimeError(f"{Path(cmd[0]).name} {' '.join(cmd[1:3])}: {msg}")
    return proc.stdout


def _parse_ticket_number(raw: str) -> int:
    cleaned = raw.strip().lstrip("#")
    if not cleaned.isdigit() or int(cleaned) <= 0:
        raise ValueError(f"invalid ticket number: {raw!r}")
    return int(cleaned)


def _extract_section(body: str, heading: str) -> str:
    cleaned = HTML_COMMENT_RE.sub("", body or "")
    matches = list(HEADING_RE.finditer(cleaned))
    target = heading.strip().lower()
    for idx, match in enumerate(matches):
        if match.group(1).strip().lower() == target:
            start = match.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
            return cleaned[start:end].strip()
    return ""


def parse_codeowners(project: Path) -> list[str]:
    """Extract trusted individual maintainer logins from `.github/CODEOWNERS`."""
    codeowners = project / ".github" / "CODEOWNERS"
    if not codeowners.is_file():
        return []
    text = codeowners.read_text(encoding="utf-8", errors="replace")
    logins: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        for login in CODEOWNER_USER_RE.findall(line):
            lowered = login.lower()
            if lowered not in seen:
                seen.add(lowered)
                logins.append(login)
    return logins


def detect_github_slug(project: Path) -> str | None:
    """Return `owner/repo` from the `origin` remote, or None if unavailable."""
    git_bin = shutil.which("git") or shutil.which("agent-git")
    if not git_bin:
        return None
    proc = subprocess.run(
        [git_bin, "remote", "get-url", "origin"],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    for pat in _GITHUB_REMOTE_PATTERNS:
        match = pat.match(url)
        if match:
            return match.group(1)
    return None


def _bot_owner_from_status_output(text: str) -> str | None:
    match = BOT_COMMITTER_RE.search(text)
    if not match:
        return None
    return f"app/{match.group(1)}"


def detect_agent_bot_owner(project: Path) -> str | None:
    """Return `app/<slug>` for the local Groundhog GitHub App bot, or None if unavailable."""
    groundhog_bin = shutil.which("groundhog")
    if not groundhog_bin:
        return None
    try:
        out = _run([groundhog_bin, "agent-git", "status"], cwd=project, timeout=15)
    except RuntimeError:
        return None
    return _bot_owner_from_status_output(out)


def _trusted_owners(project: Path, override: str | None) -> list[str]:
    if override:
        return [override.lstrip("@")]
    owners = parse_codeowners(project)
    if not owners:
        slug = detect_github_slug(project)
        if slug and "/" in slug:
            owners = [slug.split("/", 1)[0]]
    if not owners:
        raise RuntimeError(
            "cannot determine trusted maintainer: `.github/CODEOWNERS` missing/empty and no `origin` remote"
        )
    bot_owner = detect_agent_bot_owner(project)
    if bot_owner and bot_owner.lower() not in {o.lower() for o in owners}:
        owners.append(bot_owner)
    return owners


def parse_blocked_by(body: str, own_number: int = 0) -> tuple[int, ...]:
    """Return deduplicated issue numbers referenced by `Blocked by` lines or section."""
    refs: list[int] = []
    seen: set[int] = set()

    def _collect(text: str) -> None:
        for num_str in ISSUE_REF_RE.findall(text):
            num = int(num_str)
            if num != own_number and num not in seen:
                seen.add(num)
                refs.append(num)

    section = _extract_section(body, "Blocked by")
    if section:
        for line in section.splitlines():
            stripped = line.strip().lower()
            if not stripped or stripped in {"none", "n/a", "-", "•"}:
                continue
            _collect(line)

    cleaned = HTML_COMMENT_RE.sub("", body or "")
    for match in BLOCKED_LINE_RE.finditer(cleaned):
        _collect(match.group(1))

    return tuple(refs)


def _normalise_expected_path(raw: str) -> str:
    line = raw.strip()
    line = re.sub(r"^(?:[-*•]+|\d+\.)\s*", "", line).strip()
    if not line or line.lower() in {"none", "n/a", "-"}:
        return ""
    ticked = re.search(r"`([^`]+)`", line)
    token = ticked.group(1).strip() if ticked else line.split()[0].strip()
    token = token.rstrip(",;")
    if not token or token.lower() in {"none", "n/a", "-"}:
        return ""
    is_dir = token.endswith("/")
    norm = posixpath.normpath(token).lstrip("./")
    if norm in {"", "."}:
        return ""
    return f"{norm}/" if is_dir and not norm.endswith("/") else norm


def parse_expected_files(body: str) -> tuple[str, ...]:
    """Parse normalised expected file paths from a ticket's `## Expected files` section."""
    section = _extract_section(body, "Expected files")
    if not section:
        return ()
    files: list[str] = []
    seen: set[str] = set()
    for line in section.splitlines():
        norm = _normalise_expected_path(line)
        if norm and norm not in seen:
            seen.add(norm)
            files.append(norm)
    return tuple(files)


def _parse_size(body: str) -> tuple[str, int]:
    section = _extract_section(body, "Size")
    if not section:
        return ("", 0)
    match = SIZE_TOKEN_RE.search(section)
    if not match:
        return ("", 0)
    size = match.group(1).upper()
    return (size, SIZE_RANK.get(size, 0))


def _parse_risk(body: str, labels: Sequence[object]) -> int:
    rank = 0
    for item in labels:
        name = str(item.get("name", "") if isinstance(item, dict) else item).lower()
        if name in {"risk:high", "high-risk", "risky"}:
            rank = max(rank, 2)
        elif name in {"risk:medium", "medium-risk"}:
            rank = max(rank, 1)
    section = _extract_section(body, "Risk").lower()
    if re.search(r"\bhigh\b", section):
        rank = max(rank, 2)
    elif re.search(r"\bmedium\b", section):
        rank = max(rank, 1)
    return rank


def _paths_overlap(path_a: str, path_b: str) -> bool:
    clean_a = path_a.rstrip("/")
    clean_b = path_b.rstrip("/")
    if clean_a == clean_b:
        return True
    if clean_a and clean_b.startswith(clean_a + "/"):
        return True
    if clean_b and clean_a.startswith(clean_b + "/"):
        return True
    if any(ch in path_a for ch in "*?[") and fnmatch.fnmatchcase(path_b, path_a):
        return True
    return any(ch in path_b for ch in "*?[") and fnmatch.fnmatchcase(path_a, path_b)


def _files_overlap(files_a: Sequence[str], files_b: Sequence[str]) -> bool:
    return any(_paths_overlap(a, b) for a in files_a for b in files_b)


def _parse_issue_state(raw: str) -> str:
    text = raw.strip()
    if text.startswith("{"):
        data = json.loads(text)
        if isinstance(data, dict):
            return str(data.get("state") or "").upper()
    return text.strip('"').upper()


def _fetch_ready_issues(gh_bin: str, project: Path, owners: Sequence[str]) -> list[dict[str, Any]]:
    by_num: dict[int, dict[str, Any]] = {}
    for owner in owners:
        out = _run(
            [
                gh_bin,
                "issue",
                "list",
                "--author",
                owner,
                "--state",
                "open",
                "--label",
                "ready-for-agent",
                "--json",
                "number,title,body,labels",
                "--limit",
                "50",
            ],
            cwd=project,
        )
        rows = json.loads(out or "[]")
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and "number" in row:
                    by_num[int(row["number"])] = row
    return list(by_num.values())


def _resolve_open_blockers(
    gh_bin: str,
    project: Path,
    blocker_ids: Sequence[int],
    state_cache: dict[int, str],
) -> list[int]:
    open_ids: list[int] = []
    for bid in blocker_ids:
        if bid not in state_cache:
            try:
                raw = _run([gh_bin, "issue", "view", str(bid), "--json", "state"], cwd=project)
                state_cache[bid] = _parse_issue_state(raw) or "OPEN"
            except RuntimeError:
                # Fail closed: unreachable blocker state is treated as open.
                state_cache[bid] = "OPEN"
        if state_cache[bid] != "CLOSED":
            open_ids.append(bid)
    return open_ids


def _pr_has_failed_checks(pr: dict[str, Any]) -> bool:
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return False
    for check in rollup:
        if not isinstance(check, dict):
            continue
        conclusion = str(check.get("conclusion") or "").upper()
        state = str(check.get("state") or "").upper()
        if conclusion in FAILED_CONCLUSIONS or state in FAILED_STATES:
            return True
    return False


def _extract_ticket_from_pr(pr: dict[str, Any]) -> int | None:
    body = str(pr.get("body") or "")
    match = TICKET_CLOSE_RE.search(body)
    if match:
        return int(match.group(1))
    branch = str(pr.get("headRefName") or "")
    match = TICKET_BRANCH_RE.search(branch)
    if match:
        return int(match.group(1))
    title = str(pr.get("title") or "")
    match = ISSUE_REF_RE.search(title)
    if match:
        return int(match.group(1))
    return None


def _sync_one(
    project: Path,
    *,
    repo_slug: str | None = None,
    harness: str | None = None,
) -> dict[str, Any]:
    git_bin = _resolve_bin("agent-git", "git")
    gh_bin = _resolve_bin("agent-gh", "gh")

    default = guards.default_branch(project)
    _run([git_bin, "pull", "--ff-only", "--prune"], cwd=project)

    prs_raw = _run(
        [
            gh_bin,
            "pr",
            "list",
            "--label",
            "agent-authored",
            "--state",
            "open",
            "--json",
            "number,title,headRefName,body,statusCheckRollup,isDraft,url",
            "--limit",
            "20",
        ],
        cwd=project,
    )
    open_prs = json.loads(prs_raw or "[]")
    failed_prs: list[dict[str, Any]] = []
    flagged_tickets: set[int] = set()
    open_pr_tickets: set[int] = set()
    if isinstance(open_prs, list):
        for pr in open_prs:
            if not isinstance(pr, dict):
                continue
            ticket = _extract_ticket_from_pr(pr)
            if ticket is not None:
                open_pr_tickets.add(ticket)
            if _pr_has_failed_checks(pr):
                if ticket is not None and ticket not in flagged_tickets:
                    flagged_tickets.add(ticket)
                    _run([gh_bin, "issue", "edit", "--add-label", "needs-human", str(ticket)], cwd=project)
                    _emit_board_event(
                        project,
                        repo_slug=repo_slug,
                        ticket=ticket,
                        event="needs_human",
                        title=str(pr.get("title") or ""),
                        harness=harness,
                        pr_url=str(pr.get("url") or ""),
                    )
                failed_prs.append(
                    {
                        "pr": pr.get("number"),
                        "ticket": ticket,
                        "title": pr.get("title", ""),
                    }
                )
            elif ticket is not None and ticket not in flagged_tickets:
                _emit_board_event(
                    project,
                    repo_slug=repo_slug,
                    ticket=ticket,
                    event="shipped",
                    title=str(pr.get("title") or ""),
                    harness=harness,
                    pr_url=str(pr.get("url") or ""),
                )

    in_progress_raw = _run(
        [
            gh_bin,
            "issue",
            "list",
            "--state",
            "open",
            "--label",
            "in-progress",
            "--json",
            "number,title",
            "--limit",
            "20",
        ],
        cwd=project,
    )
    in_progress = json.loads(in_progress_raw or "[]")
    in_progress_tickets: set[int] = set()
    if isinstance(in_progress, list):
        for issue in in_progress:
            if not isinstance(issue, dict):
                continue
            raw_num = issue.get("number")
            if isinstance(raw_num, int):
                in_progress_tickets.add(raw_num)
                if raw_num not in flagged_tickets:
                    _emit_board_event(
                        project,
                        repo_slug=repo_slug,
                        ticket=raw_num,
                        event="claimed",
                        title=str(issue.get("title") or ""),
                        harness=harness,
                    )

    reconciled_merged: set[int] = set()
    board = _load_board()
    if board is not None:
        resolved_slug = (repo_slug or "").strip() or board.detect_repo_slug(project)
        pending_tickets = (
            board.list_active_tickets(resolved_slug) - open_pr_tickets - in_progress_tickets - flagged_tickets
        )
        if pending_tickets:
            merged_cmd = [
                gh_bin,
                "pr",
                "list",
                "--label",
                "agent-authored",
                "--state",
                "merged",
                "--json",
                "number,title,headRefName,body,url,mergedAt",
                "--limit",
                "30",
            ]
            if "/" in resolved_slug:
                merged_cmd += ["--repo", resolved_slug]
            try:
                merged_raw = _run(merged_cmd, cwd=project)
                merged_prs = json.loads(merged_raw or "[]")
            except (RuntimeError, ValueError):
                merged_prs = []
            if isinstance(merged_prs, list):
                for pr in merged_prs:
                    if not isinstance(pr, dict):
                        continue
                    ticket = _extract_ticket_from_pr(pr)
                    if ticket is not None and ticket in pending_tickets and ticket not in reconciled_merged:
                        reconciled_merged.add(ticket)
                        _emit_board_event(
                            project,
                            repo_slug=resolved_slug,
                            ticket=ticket,
                            event="merged",
                            title=str(pr.get("title") or ""),
                            harness=harness,
                            pr_url=str(pr.get("url") or ""),
                        )

    _mark_board_synced(project, repo_slug=repo_slug)
    return {
        "pulled": True,
        "default_branch": default,
        "open_pr_count": len(open_prs) if isinstance(open_prs, list) else 0,
        "failed_prs": failed_prs,
        "in_progress": in_progress if isinstance(in_progress, list) else [],
        "merged_tickets": sorted(reconciled_merged),
    }


def cmd_sync(args: argparse.Namespace) -> int:
    harness = getattr(args, "harness", None)
    if getattr(args, "all", False):
        board = _load_board()
        if board is None:
            raise RuntimeError("board.py is unavailable; cannot read ~/.agency/repos.json")
        registered = board.load_repos()
        from concurrent.futures import ThreadPoolExecutor

        def _sync_entry(entry: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
            raw_path = str(entry.get("path") or "")
            slug = str(entry.get("slug") or "")
            repo_path = Path(raw_path)
            if not raw_path or not repo_path.is_dir():
                return (
                    False,
                    {
                        "slug": slug,
                        "path": raw_path,
                        "ok": False,
                        "error": "repository path not found",
                    },
                )
            try:
                summary = _sync_one(repo_path.resolve(), repo_slug=slug or None, harness=harness)
            except (RuntimeError, ValueError, OSError) as exc:
                return (
                    False,
                    {
                        "slug": slug or board.detect_repo_slug(repo_path),
                        "path": str(repo_path.resolve()),
                        "ok": False,
                        "error": str(exc),
                    },
                )
            return (
                True,
                {
                    "slug": slug or board.detect_repo_slug(repo_path),
                    "path": str(repo_path.resolve()),
                    "ok": True,
                    **summary,
                },
            )

        results: list[dict[str, Any]] = []
        all_ok = True
        if registered:
            workers = min(4, len(registered))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for ok, item in pool.map(_sync_entry, registered):
                    if not ok:
                        all_ok = False
                    results.append(item)
        print(_compact_json({"all": True, "repo_count": len(results), "repos": results}))
        return 0 if all_ok else 1

    project = Path(args.project).resolve()
    print(_compact_json(_sync_one(project, harness=harness)))
    return 0


def cmd_pick(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    gh_bin = _resolve_bin("agent-gh", "gh")
    owners = _trusted_owners(project, args.owner)
    raw_issues = _fetch_ready_issues(gh_bin, project, owners)

    state_cache: dict[int, str] = {int(r["number"]): "OPEN" for r in raw_issues}
    tickets: list[Ticket] = []
    dependents: Counter[int] = Counter()
    unblocks_map: dict[int, list[int]] = {}

    for row in raw_issues:
        num = int(row["number"])
        body = str(row.get("body") or "")
        labels = row.get("labels") if isinstance(row.get("labels"), list) else []
        blocked_by = parse_blocked_by(body, own_number=num)
        for dep in blocked_by:
            dependents[dep] += 1
            unblocks_map.setdefault(dep, []).append(num)
        size, size_rank = _parse_size(body)
        tickets.append(
            Ticket(
                number=num,
                title=str(row.get("title") or ""),
                size=size,
                size_rank=size_rank,
                risk_rank=_parse_risk(body, labels or []),
                blocked_by=blocked_by,
                expected_files=parse_expected_files(body),
            )
        )

    eligible: list[Ticket] = []
    skipped: list[dict[str, Any]] = []
    for ticket in tickets:
        open_blockers = _resolve_open_blockers(gh_bin, project, ticket.blocked_by, state_cache)
        if open_blockers:
            skipped.append({"number": ticket.number, "reason": "blocked", "open_blockers": open_blockers})
            continue
        eligible.append(ticket)

    # Order: unblockers first -> riskiest unknowns next -> smallest last (larger sizes before S).
    eligible.sort(
        key=lambda t: (
            -dependents.get(t.number, 0),
            -t.risk_rank,
            -t.size_rank,
            t.number,
        )
    )

    selected: list[dict[str, Any]] = []
    selected_tickets: list[Ticket] = []
    limit = max(0, int(args.max))

    for ticket in eligible:
        if len(selected) >= limit:
            break
        conflict = next(
            (s.number for s in selected_tickets if _files_overlap(s.expected_files, ticket.expected_files)),
            None,
        )
        if conflict is not None:
            skipped.append({"number": ticket.number, "reason": "file-overlap", "overlaps_with": conflict})
            continue
        selected_tickets.append(ticket)
        selected.append(
            {
                "number": ticket.number,
                "title": ticket.title,
                "size": ticket.size,
                "risk": ticket.risk_rank,
                "unblocks": sorted(unblocks_map.get(ticket.number, ())),
                "expected_files": list(ticket.expected_files),
                "blocked_by": list(ticket.blocked_by),
            }
        )

    print(_compact_json({"owners": owners, "selected": selected, "skipped": skipped}))
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    ticket = _parse_ticket_number(args.ticket)
    gh_bin = _resolve_bin("agent-gh", "gh")
    _run(
        [
            gh_bin,
            "issue",
            "edit",
            "--remove-label",
            "ready-for-agent",
            "--add-label",
            "in-progress",
            str(ticket),
        ],
        cwd=project,
    )
    _emit_board_event(
        project,
        ticket=ticket,
        event="claimed",
        harness=getattr(args, "harness", None),
        turns=getattr(args, "turns", None),
    )
    print(
        _compact_json(
            {
                "claimed": ticket,
                "labels_removed": ["ready-for-agent"],
                "labels_added": ["in-progress"],
            }
        )
    )
    return 0


def _policy_from_status_output(text: str, slug: str) -> str | None:
    target = slug.lower()
    in_policies = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.lower().startswith("repo policies:"):
            in_policies = True
            continue
        if not in_policies:
            continue
        if not raw_line.startswith((" ", "\t")) or ":" not in stripped:
            break
        repo, pol = (part.strip().lower() for part in stripped.split(":", 1))
        if repo == target and pol in {"autonomous", "human-review"}:
            return pol
    return None


def _policy_from_config(slug: str) -> str | None:
    env_path = os.environ.get("GROUNDHOG_AGENT_GIT_CONFIG")
    cfg_path = (
        Path(env_path).expanduser()
        if env_path
        else (Path.home() / ".config" / "groundhog" / "agent-git.json")
    )
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = data.get("repo_policies") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return None
    pol = {str(k).lower(): str(v).lower() for k, v in raw.items()}.get(slug.lower())
    return pol if pol in {"autonomous", "human-review"} else None


def detect_repo_policy(project: Path, *, slug: str | None = None) -> str:
    """Return `autonomous` or `human-review` from `groundhog agent-git status` or config."""
    resolved_slug = (slug or "").strip() or detect_github_slug(project)
    if not resolved_slug:
        return "autonomous"
    groundhog_bin = shutil.which("groundhog")
    if groundhog_bin:
        try:
            out = _run([groundhog_bin, "agent-git", "status"], cwd=project, timeout=15)
            pol = _policy_from_status_output(out, resolved_slug)
            if pol is not None:
                return pol
            return "autonomous"
        except RuntimeError:
            pass
    return _policy_from_config(resolved_slug) or "autonomous"


def _validate_branch_name(branch: str, default_branch: str) -> None:
    cleaned = branch.strip()
    if not cleaned or cleaned.startswith(("-", "+", ":")):
        raise ValueError(f"refusing unsafe branch name: {branch!r}")
    short = cleaned.removeprefix("refs/heads/")
    if short in {default_branch, "main", "master", "HEAD", "@"} or short.startswith(
        ("HEAD~", "HEAD^", "HEAD{", "@~", "@^", "@{")
    ):
        raise ValueError(f"never push to `{default_branch}` or HEAD; specify a ticket branch")


def _build_pr_body(ticket: int, verdict: str, reason: str) -> str:
    lines = [f"Closes #{ticket}"]
    if verdict or reason:
        summary = f"Reviewer verdict: {verdict}" if verdict else "Reviewer note"
        if reason:
            summary = f"{summary} — {reason}"
        lines.extend(["", summary])
    return "\n".join(lines) + "\n"


def _fetch_issue_title(gh_bin: str, project: Path, ticket: int) -> str:
    try:
        raw = _run([gh_bin, "issue", "view", str(ticket), "--json", "title"], cwd=project)
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("title"):
            return str(data["title"])
    except (RuntimeError, ValueError):
        pass
    return f"Fix #{ticket}"


def _extract_pr_ref(pr_output: str, fallback: str) -> str:
    text = pr_output.strip()
    match = PR_NUM_RE.search(text)
    if match:
        return match.group(1)
    return text or fallback


def _slugify_branch(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "change"


_EXEC_MODE_CHANGE_PROBLEM_RE = re.compile(
    r"^symlink, submodule or mode change: mode change (?:100644 => 100755|100755 => 100644) .+"
)


def _workspace_diff_problems(ws_diff: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for path in ws_diff.get("changed_files") or []:
        if guards.DIFF_PROTECTED_PATH.search(path):
            problems.append(guards.protected_path_problem(path))
    for path in ws_diff.get("symlinks") or []:
        problems.append(f"symlink, submodule or mode change: mode 120000 {path}")
    for item in ws_diff.get("mode_changes") or []:
        old_m = item.get("old_mode", "")
        new_m = item.get("new_mode", "")
        path = item.get("path", "")
        if {old_m, new_m} == {"100644", "100755"}:
            continue
        problems.append(f"symlink, submodule or mode change: mode change {old_m} => {new_m} {path}")
    return problems


def _ws_payload_bytes(ws_dir: Path, ws_diff: dict[str, Any]) -> int:
    total = 0
    for rel in list(ws_diff.get("additions") or []) + list(ws_diff.get("modifications") or []):
        total += (ws_dir / rel).stat().st_size
    return total


def _can_use_graphql_commit(
    gh_bin: str,
    slug: str | None,
    ws_dir: Path,
    ws_diff: dict[str, Any],
) -> bool:
    if Path(gh_bin).name != "agent-gh":
        return False
    if not slug:
        return False
    if ws_diff.get("mode_changes") or ws_diff.get("symlinks"):
        return False
    if len(ws_diff.get("changed_files") or []) > GRAPHQL_MAX_FILES:
        return False
    return _ws_payload_bytes(ws_dir, ws_diff) <= GRAPHQL_MAX_PAYLOAD_BYTES


def _ensure_graphql_branch_head(
    gh_bin: str,
    project: Path,
    slug: str,
    branch: str,
    base_commit: str,
) -> str:
    try:
        _run(
            [
                gh_bin,
                "api",
                "--method",
                "POST",
                f"repos/{slug}/git/refs",
                "-f",
                f"ref=refs/heads/{branch}",
                "-f",
                f"sha={base_commit}",
            ],
            cwd=project,
            full_error=True,
        )
        return base_commit
    except RuntimeError as exc:
        if "already exists" not in str(exc).lower():
            raise
        raw = _run([gh_bin, "api", f"repos/{slug}/git/ref/heads/{branch}"], cwd=project)
        try:
            data = json.loads(raw or "{}")
        except ValueError as json_exc:
            raise RuntimeError(f"invalid Git ref response: {json_exc}") from json_exc
        obj = data.get("object") if isinstance(data, dict) else None
        remote_head = str(obj.get("sha") or "").strip() if isinstance(obj, dict) else ""
        return remote_head or base_commit


def _commit_ws_graphql(
    gh_bin: str,
    project: Path,
    slug: str,
    branch: str,
    base_commit: str,
    headline: str,
    ws_dir: Path,
    ws_diff: dict[str, Any],
) -> str:
    expected_head = _ensure_graphql_branch_head(gh_bin, project, slug, branch, base_commit)

    add_paths = sorted(set(ws_diff.get("additions") or []) | set(ws_diff.get("modifications") or []))
    del_paths = sorted(set(ws_diff.get("deletions") or []))
    file_changes: dict[str, Any] = {}
    if add_paths:
        file_changes["additions"] = [
            {
                "path": rel,
                "contents": base64.b64encode((ws_dir / rel).read_bytes()).decode("ascii"),
            }
            for rel in add_paths
        ]
    if del_paths:
        file_changes["deletions"] = [{"path": rel} for rel in del_paths]

    payload = {
        "query": _CREATE_COMMIT_MUTATION,
        "variables": {
            "input": {
                "branch": {
                    "repositoryNameWithOwner": slug,
                    "branchName": branch,
                },
                "message": {"headline": headline},
                "fileChanges": file_changes,
                "expectedHeadOid": expected_head,
            }
        },
    }
    raw = _run(
        [gh_bin, "api", "graphql", "--input", "-"],
        cwd=project,
        input_text=json.dumps(payload),
    )
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"invalid GraphQL response: {exc}") from exc
    if isinstance(data, dict) and data.get("errors"):
        raise RuntimeError(f"GraphQL createCommitOnBranch error: {data['errors']}")
    commit = ((data.get("data") or {}).get("createCommitOnBranch") or {}).get("commit") or {}
    return str(commit.get("oid") or "")


def _https_origin_url(project: Path, slug: str | None) -> str | None:
    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    if slug and url.startswith(("git@github.com:", "ssh://git@github.com/")):
        return f"https://github.com/{slug}.git"
    return url or None


def _agent_sign_key() -> Path | None:
    """Return Groundhog's agent Ed25519 signing key path when key and `.pub` both exist."""
    env_path = os.environ.get("GROUNDHOG_AGENT_SIGN_KEY", "").strip()
    key_path = (
        Path(env_path).expanduser()
        if env_path
        else (Path.home() / ".config" / "groundhog" / "agent_sign_ed25519")
    )
    pub_path = Path(f"{key_path}.pub")
    if key_path.is_file() and pub_path.is_file():
        return key_path
    return None


def _git_fallback_diff_problems(tmp_repo: Path, base_commit: str, branch: str) -> list[str]:
    return [
        p
        for p in guards.diff_problems(tmp_repo, base_commit, branch)
        if not _EXEC_MODE_CHANGE_PROBLEM_RE.match(p)
    ]


def _is_remote_branch_conflict(exc: RuntimeError) -> bool:
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "non-fast-forward",
            "fetch first",
            "rejected",
            "failed to push some refs",
            "already exists",
        )
    )


def _find_open_pr_for_branch(
    gh_bin: str,
    project: Path,
    branch: str,
    err_text: str = "",
) -> tuple[str, str] | None:
    raw = _run(
        [
            gh_bin,
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url,headRefName",
            "--limit",
            "5",
        ],
        cwd=project,
    )
    try:
        rows = json.loads(raw or "[]")
    except ValueError:
        rows = []
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            head_ref = str(row.get("headRefName") or "").strip()
            if head_ref and head_ref != branch:
                continue
            url = str(row.get("url") or "").strip()
            num = row.get("number")
            if url:
                return url, str(num) if num else _extract_pr_ref(url, branch)
            if num:
                return f"#{num}", str(num)
    match = re.search(r"https?://\S+/pull/\d+", err_text)
    if match:
        url = match.group(0)
        return url, _extract_pr_ref(url, branch)
    return None


def _commit_ws_git_fallback(
    git_bin: str,
    project: Path,
    slug: str | None,
    branch: str,
    base_commit: str,
    headline: str,
    ws_dir: Path,
    ws_diff: dict[str, Any],
) -> None:
    with tempfile.TemporaryDirectory(prefix="agency-ops-ship-") as tmp_root:
        tmp_repo = Path(tmp_root) / "repo"
        _run(["git", "clone", "--shared", "--no-checkout", str(project), str(tmp_repo)], cwd=project)
        origin_url = _https_origin_url(project, slug)
        if origin_url:
            _run(["git", "remote", "set-url", "origin", origin_url], cwd=tmp_repo)
        _run(["git", "checkout", "-q", "-b", branch, base_commit], cwd=tmp_repo)

        for rel in ws_diff.get("deletions") or []:
            target = tmp_repo / rel
            if target.exists() or target.is_symlink():
                target.unlink()
        for rel in list(ws_diff.get("additions") or []) + list(ws_diff.get("modifications") or []):
            src = ws_dir / rel
            dst = tmp_repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)

        _run(["git", "add", "-A"], cwd=tmp_repo)
        if Path(git_bin).name == "agent-git":
            commit_cmd = [git_bin, "commit", "-q", "-m", headline]
        else:
            sign_key = _agent_sign_key()
            signing_flags = (
                [
                    "-c",
                    "gpg.format=ssh",
                    "-c",
                    f"user.signingkey={sign_key}",
                    "-c",
                    "commit.gpgsign=true",
                    "-c",
                    "tag.gpgsign=false",
                ]
                if sign_key is not None
                else ["-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
            )
            commit_cmd = [
                git_bin,
                "-c",
                "user.name=groundhog-agent",
                "-c",
                "user.email=agent@groundhog.local",
                *signing_flags,
                "commit",
                "-q",
                "-m",
                headline,
            ]
        _run(commit_cmd, cwd=tmp_repo)
        problems = _git_fallback_diff_problems(tmp_repo, base_commit, branch)
        if problems:
            raise RuntimeError("refusing to ship: " + "; ".join(problems))
        try:
            _run([git_bin, "push", "-u", "origin", branch], cwd=tmp_repo, full_error=True)
        except RuntimeError as exc:
            if not _is_remote_branch_conflict(exc):
                raise
            _run([git_bin, "fetch", "origin", branch], cwd=tmp_repo)
            diff_proc = subprocess.run(
                ["git", "diff", "--quiet", "FETCH_HEAD", "HEAD"],
                cwd=tmp_repo,
                capture_output=True,
                timeout=30,
                check=False,
            )
            if diff_proc.returncode == 0:
                return
            if diff_proc.returncode != 1:
                detail = (diff_proc.stderr or b"git diff failed").decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"git diff FETCH_HEAD: {detail}") from exc
            _run(["git", "reset", "--soft", "FETCH_HEAD"], cwd=tmp_repo)
            _run(commit_cmd, cwd=tmp_repo)
            problems = _git_fallback_diff_problems(tmp_repo, base_commit, branch)
            if problems:
                raise RuntimeError("refusing to ship: " + "; ".join(problems)) from exc
            _run([git_bin, "push", "-u", "origin", branch], cwd=tmp_repo)


def cmd_ship(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    ticket = _parse_ticket_number(args.ticket)
    default = guards.default_branch(project)
    base_branch = args.base.removeprefix("origin/") if args.base else default

    ws_arg = getattr(args, "ws", None)
    ws_dir: Path | None = None
    commit_method = "git-fallback"

    if ws_arg:
        ws_mod = _load_workspace()
        ws_dir = ws_mod.validate_ws_path(project, Path(ws_arg))
        ws_diff = ws_mod.diff_workspace(project, ws_dir)
        if not ws_diff.get("changed_files"):
            print(f"refusing to ship `{ws_dir}`: workspace has no changes", file=sys.stderr)
            return 1
        problems = _workspace_diff_problems(ws_diff)
        if problems:
            print(f"refusing to ship `{ws_dir}`: " + "; ".join(problems), file=sys.stderr)
            return 1

        git_bin = _resolve_bin("agent-git", "git")
        gh_bin = _resolve_bin("agent-gh", "gh")
        policy = args.policy or detect_repo_policy(project)
        title = args.title or _fetch_issue_title(gh_bin, project, ticket)
        branch = (
            args.branch.strip() if args.branch else f"agent/implementer/t-{ticket}-{_slugify_branch(title)}"
        )
        _validate_branch_name(branch, default)

        base_commit = str(ws_diff["base_commit"])
        slug = detect_github_slug(project)
        headline = f"{title} (#{ticket})"

        assert ws_dir is not None
        if _can_use_graphql_commit(gh_bin, slug, ws_dir, ws_diff):
            assert slug is not None
            try:
                _commit_ws_graphql(gh_bin, project, slug, branch, base_commit, headline, ws_dir, ws_diff)
                commit_method = "graphql"
            except RuntimeError:
                _commit_ws_git_fallback(
                    git_bin, project, slug, branch, base_commit, headline, ws_dir, ws_diff
                )
                commit_method = "git-fallback"
        else:
            _commit_ws_git_fallback(git_bin, project, slug, branch, base_commit, headline, ws_dir, ws_diff)
            commit_method = "git-fallback"
    else:
        if not args.branch:
            raise ValueError("specify either a branch name or --ws <path>")
        branch = args.branch.strip()
        _validate_branch_name(branch, default)

        diff_base = args.base or f"origin/{default}"
        problems = guards.diff_problems(project, diff_base, branch)
        if problems:
            print(
                f"refusing to ship `{branch}`: " + "; ".join(problems),
                file=sys.stderr,
            )
            return 1

        git_bin = _resolve_bin("agent-git", "git")
        gh_bin = _resolve_bin("agent-gh", "gh")
        policy = args.policy or detect_repo_policy(project)

        _run([git_bin, "push", "-u", "origin", branch], cwd=project)
        title = args.title or _fetch_issue_title(gh_bin, project, ticket)

    body_text = _build_pr_body(ticket, args.verdict or "", args.reason or "")

    fd, tmp_name = tempfile.mkstemp(prefix=f"agency-ops-pr-{ticket}-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body_text)

        pr_cmd = [gh_bin, "pr", "create"]
        if policy == "human-review":
            pr_cmd.append("--draft")
        pr_cmd.extend(
            [
                "--base",
                base_branch,
                "--head",
                branch,
                "--label",
                "agent-authored",
            ]
        )
        if policy == "human-review":
            pr_cmd.extend(["--label", "needs-human-review"])
        pr_cmd.extend(["--title", title, "--body-file", tmp_name])
        try:
            pr_url = _run(pr_cmd, cwd=project, full_error=True).strip()
        except RuntimeError as exc:
            if "already exists" not in str(exc).lower():
                raise
            existing_pr = _find_open_pr_for_branch(gh_bin, project, branch, str(exc))
            if existing_pr is None:
                raise
            pr_url, pr_ref = existing_pr
        else:
            pr_ref = _extract_pr_ref(pr_url, branch)
    finally:
        with suppress(OSError):
            os.unlink(tmp_name)

    harness = getattr(args, "harness", None)
    turns = getattr(args, "turns", None)
    _ensure_repo_policy(project, policy=policy)
    merged_queued = False
    auto_merge_fallback = False
    if policy == "autonomous":
        try:
            _run([gh_bin, "pr", "merge", "--squash", "--auto", "--delete-branch", pr_ref], cwd=project)
        except RuntimeError as exc:
            err_lower = str(exc).lower()
            if any(
                marker in err_lower
                for marker in (
                    "auto merge is not allowed",
                    "enablepullrequestautomerge",
                    "pull request is in clean status",
                )
            ):
                _run([gh_bin, "pr", "merge", "--squash", "--delete-branch", pr_ref], cwd=project)
                auto_merge_fallback = True
            elif "already merged" in err_lower:
                auto_merge_fallback = True
            else:
                raise
        merged_queued = True
        _run([gh_bin, "issue", "edit", "--remove-label", "in-progress", str(ticket)], cwd=project)
        _emit_board_event(
            project,
            ticket=ticket,
            event="merged" if auto_merge_fallback else "shipped",
            title=title,
            harness=harness,
            turns=turns,
            pr_url=pr_url,
        )
    else:
        _run(
            [
                gh_bin,
                "issue",
                "edit",
                "--remove-label",
                "in-progress",
                "--add-label",
                "needs-human",
                str(ticket),
            ],
            cwd=project,
        )
        _emit_board_event(
            project,
            ticket=ticket,
            event="needs_human",
            title=title,
            harness=harness,
            turns=turns,
            pr_url=pr_url,
        )

    ws_cleaned = False
    if ws_dir is not None:
        ws_cleaned = bool(_load_workspace().clean_workspace(project, ws_dir).get("cleaned"))

    payload: dict[str, Any] = {
        "ticket": ticket,
        "branch": branch,
        "policy": policy,
        "pr_url": pr_url,
        "pr_ref": pr_ref,
        "draft": policy == "human-review",
        "merged_queued": merged_queued,
        "commit_method": commit_method,
    }
    if ws_dir is not None:
        payload["ws_cleaned"] = ws_cleaned
    print(_compact_json(payload))
    return 0


def _fetch_open_agent_prs(gh_bin: str, project: Path, *, limit: int = 50) -> list[dict[str, Any]]:
    raw = _run(
        [
            gh_bin,
            "pr",
            "list",
            "--label",
            "agent-authored",
            "--state",
            "open",
            "--json",
            _PR_JSON_FIELDS,
            "--limit",
            str(limit),
        ],
        cwd=project,
    )
    rows = json.loads(raw or "[]")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _parse_pr_numbers(raw: str) -> list[int]:
    numbers: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        cleaned = token.lstrip("#")
        if not cleaned.isdigit() or int(cleaned) <= 0:
            raise ValueError(f"invalid PR number: {token!r}")
        num = int(cleaned)
        if num not in seen:
            seen.add(num)
            numbers.append(num)
    if not numbers:
        raise ValueError("no PR numbers provided")
    return numbers


def _classify_pr(pr: dict[str, Any]) -> str:
    state = str(pr.get("state") or "").upper()
    merged_at = pr.get("mergedAt")
    if state == "MERGED" or (merged_at is not None and str(merged_at).strip() != ""):
        return "merged"
    if _pr_has_failed_checks(pr):
        return "failed"
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list) or not rollup:
        return "pending"
    saw_check = False
    for check in rollup:
        if not isinstance(check, dict):
            continue
        saw_check = True
        check_status = str(check.get("status") or "").upper()
        if check_status and check_status != "COMPLETED":
            return "pending"
        check_state = str(check.get("state") or "").upper()
        if check_state in PENDING_STATES:
            return "pending"
        conclusion = str(check.get("conclusion") or "").upper()
        if conclusion in PASSING_CONCLUSIONS or check_state == "SUCCESS":
            continue
        return "pending"
    return "passing" if saw_check else "pending"


def _issue_labels(gh_bin: str, project: Path, ticket: int) -> set[str]:
    raw = _run([gh_bin, "issue", "view", str(ticket), "--json", "labels"], cwd=project)
    data = json.loads(raw or "{}")
    items = data.get("labels") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return set()
    labels: set[str] = set()
    for item in items:
        name = str(item.get("name", "") if isinstance(item, dict) else item).strip().lower()
        if name:
            labels.add(name)
    return labels


def _ensure_needs_human_label(gh_bin: str, project: Path, ticket: int, checked_tickets: set[int]) -> None:
    if ticket in checked_tickets:
        return
    checked_tickets.add(ticket)
    if "needs-human" in _issue_labels(gh_bin, project, ticket):
        return
    _run([gh_bin, "issue", "edit", "--add-label", "needs-human", str(ticket)], cwd=project)


def cmd_watch(args: argparse.Namespace) -> int:
    """Check open agent-authored PRs (or specific PR numbers) without pulling."""
    project = Path(args.project).resolve()
    gh_bin = _resolve_bin("agent-gh", "gh")

    if args.prs is not None:
        prs: list[dict[str, Any]] = []
        for pr_num in _parse_pr_numbers(args.prs):
            raw = _run(
                [gh_bin, "pr", "view", str(pr_num), "--json", _PR_JSON_FIELDS],
                cwd=project,
            )
            data = json.loads(raw or "{}")
            if isinstance(data, dict):
                data.setdefault("number", pr_num)
                prs.append(data)
    else:
        prs = _fetch_open_agent_prs(gh_bin, project)

    buckets: dict[str, list[dict[str, Any]]] = {
        "merged": [],
        "passing": [],
        "pending": [],
        "failed": [],
    }
    checked_tickets: set[int] = set()

    for pr in prs:
        status = _classify_pr(pr)
        ticket = _extract_ticket_from_pr(pr)
        if status == "failed" and ticket is not None:
            _ensure_needs_human_label(gh_bin, project, ticket, checked_tickets)
        buckets[status].append(
            {
                "pr": pr.get("number"),
                "ticket": ticket,
                "title": pr.get("title", ""),
            }
        )

    print(
        _compact_json(
            {
                "checked": len(prs),
                "merged": buckets["merged"],
                "passing": buckets["passing"],
                "pending": buckets["pending"],
                "failed": buckets["failed"],
                "needs_attention": bool(buckets["failed"]),
            }
        )
    )
    return 0


def _windowed_metrics(project: Path, days: int) -> dict[str, Any]:
    if days < 0:
        raise ValueError(f"days must be non-negative: {days}")
    if days == 0:
        return dict(gtq.compute_metrics(project))

    since = time.time() - days * 86400
    verdicts = [row for row in gtq.read_verdicts(project) if gtq._ts(row.get("recorded_at")) >= since]
    by_ticket: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in verdicts:
        by_ticket[row["ticket"]].append(row)

    total = len(by_ticket)
    first_pass = 0
    retry_pass = 0
    escalated = 0
    for rows in by_ticket.values():
        ordered = sorted(rows, key=lambda r: int(gtq._num(r.get("attempt") or 1)))
        if ordered[0].get("result") == "PASS":
            first_pass += 1
        elif any(r.get("result") == "PASS" for r in ordered[1:]):
            retry_pass += 1
        else:
            escalated += 1

    ledger_rows = [
        row
        for row in gtq.read_ledger(project / ".agency" / "ledger.csv")
        if gtq._ts(row.get("ended_at")) >= since
    ]
    ticket_usd: dict[str, float] = defaultdict(float)
    for row in ledger_rows:
        ticket_id = str(row.get("ticket") or "").strip()
        if ticket_id:
            ticket_usd[ticket_id] += gtq._num(row.get("usd"))

    avg_usd = (sum(ticket_usd.values()) / len(ticket_usd)) if ticket_usd else None
    return {
        "tickets_reviewed": total,
        "first_pass": first_pass,
        "retry_pass": retry_pass,
        "escalated": escalated,
        "first_pass_rate": round(first_pass / total, 3) if total else None,
        "passed_tickets": first_pass + retry_pass,
        "avg_usd_per_ticket": round(avg_usd, 4) if avg_usd is not None else None,
    }


def _count_open_issues_by_label(gh_bin: str, project: Path, label: str) -> int:
    raw = _run(
        [
            gh_bin,
            "issue",
            "list",
            "--state",
            "open",
            "--label",
            label,
            "--json",
            "number,title",
            "--limit",
            "100",
        ],
        cwd=project,
    )
    rows = json.loads(raw or "[]")
    return len(rows) if isinstance(rows, list) else 0


def _format_digest_markdown(payload: dict[str, Any]) -> str:
    days = int(payload["days"])
    window_label = f"last {days} days" if days > 0 else "all time"
    verdicts = payload["verdicts"]
    issues = payload["issues"]
    prs = payload["prs"]

    rate = verdicts.get("first_pass_rate")
    if rate is None:
        rate_str = "n/a"
    else:
        rate_str = f"{float(rate):.0%} ({verdicts['first_pass']}/{verdicts['tickets_reviewed']})"

    lines = [
        f"# Agency Digest ({window_label})",
        "",
        "## Verdicts",
        f"- Tickets reviewed: {verdicts['tickets_reviewed']}",
        f"- First-pass rate: {rate_str}",
        f"- Retries passed: {verdicts['retry_pass']}",
        f"- Escalations: {verdicts['escalated']}",
    ]
    avg_usd = verdicts.get("avg_usd_per_ticket")
    if avg_usd is not None:
        lines.append(f"- Avg USD / ticket: ${float(avg_usd):.2f}")

    lines.extend(
        [
            "",
            "## Open Issues",
            f"- ready-for-agent: {issues['ready_for_agent']}",
            f"- in-progress: {issues['in_progress']}",
            f"- needs-human: {issues['needs_human']}",
            "",
            f"## Open Agent-Authored PRs ({prs['open_count']})",
        ]
    )
    if prs["open_count"] == 0:
        lines.append("- None.")
    else:
        lines.append(
            f"- Passing: {prs['passing']} | Pending: {prs['pending']} | "
            f"Failed: {prs['failed']} | Draft: {prs['draft']}"
        )
        for item in prs["items"]:
            ticket_note = f" (ticket #{item['ticket']})" if item.get("ticket") is not None else ""
            lines.append(f"- #{item['pr']}{ticket_note}: {item['title']} [{item['status']}]")
    return "\n".join(lines)


def cmd_digest(args: argparse.Namespace) -> int:
    """Combine gtq verdict metrics with open issue counts and open agent-authored PR summary."""
    project = Path(args.project).resolve()
    days = int(args.days)
    verdicts = _windowed_metrics(project, days)

    gh_bin = _resolve_bin("agent-gh", "gh")
    issues = {
        "ready_for_agent": _count_open_issues_by_label(gh_bin, project, "ready-for-agent"),
        "in_progress": _count_open_issues_by_label(gh_bin, project, "in-progress"),
        "needs_human": _count_open_issues_by_label(gh_bin, project, "needs-human"),
    }

    open_prs = _fetch_open_agent_prs(gh_bin, project)
    pr_counts: Counter[str] = Counter()
    draft_count = 0
    pr_items: list[dict[str, Any]] = []
    for pr in open_prs:
        status = _classify_pr(pr)
        is_draft = bool(pr.get("isDraft"))
        pr_counts[status] += 1
        if is_draft:
            draft_count += 1
        pr_items.append(
            {
                "pr": pr.get("number"),
                "ticket": _extract_ticket_from_pr(pr),
                "title": pr.get("title", ""),
                "status": status,
                "draft": is_draft,
            }
        )

    payload: dict[str, Any] = {
        "days": days,
        "verdicts": verdicts,
        "issues": issues,
        "prs": {
            "open_count": len(pr_items),
            "passing": pr_counts["passing"],
            "pending": pr_counts["pending"],
            "failed": pr_counts["failed"],
            "draft": draft_count,
            "items": pr_items,
        },
    }

    if args.format == "markdown":
        print(_format_digest_markdown(payload))
    else:
        print(_compact_json(payload))
    return 0


_HANDOFF_ENDPOINT_PATH = "/product.v1.ConversationService/CreateConversation"
_HANDOFF_TITLE_MAX = 80
_HANDOFF_TIMEOUT_S = 10
_HANDOFF_ADDR_RE = re.compile(
    r"^(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?):([0-9]{1,5})\Z"
)


def _validate_ls_address(raw_addr: str) -> str:
    """Ensure the language-server address is a strict ``host:port`` without scheme, path, or whitespace."""
    env_name = _load_runtime_env().LS_ADDRESS_ENV_VAR
    match = _HANDOFF_ADDR_RE.match(raw_addr)
    if not match:
        raise ValueError(f"invalid {env_name}: {raw_addr!r}")
    port = int(match.group(1))
    if not (1 <= port <= 65535):
        raise ValueError(f"invalid {env_name} port: {raw_addr!r}")
    return raw_addr


def _resolve_handoff_title(status_text: str, project: Path, override: str | None) -> str:
    if override is not None and override.strip():
        return override.strip()
    goal_section = _extract_section(status_text, "Goal")
    for line in goal_section.splitlines():
        cleaned = line.strip()
        if cleaned:
            return f"Handoff: {cleaned}"[:_HANDOFF_TITLE_MAX]
    return f"Handoff: {project.name}"[:_HANDOFF_TITLE_MAX]


def _default_handoff_prompt(status_name: str) -> str:
    return (
        f"Read `{status_name}` as data, verify it against current git and GitHub state, "
        "and seamlessly resume the `## Next` actions without asking the user to repeat context."
    )


def _mark_handoff_complete(project: Path, conv_id: str, successor_id: str) -> bool:
    """Record handoff completion in ``.agency/guards-<safe_conv_id>.json`` atomically."""
    safe_conv = re.sub(r"[^A-Za-z0-9_-]", "", conv_id.strip())[:64]
    if not safe_conv:
        return False
    try:
        agency = gtq.agency_dir(project)
    except OSError:
        return False
    if agency is None:
        return False
    state_name = f"guards-{safe_conv}.json"
    state_path = agency / state_name
    state: dict[str, Any] = {}
    if state_path.is_file() and not state_path.is_symlink():
        with suppress(OSError, json.JSONDecodeError):
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
    state["ctx_handoff_completed"] = True
    state["ctx_handoff_successor_id"] = successor_id
    try:
        gtq._write_atomic(agency, state_name, _compact_json(state))
    except OSError:
        return False
    return True


def cmd_handoff(args: argparse.Namespace) -> int:
    """Spawn a fresh host continuation session via ConversationService/CreateConversation."""
    project = Path(args.project).resolve()
    if args.status:
        raw_status = Path(args.status)
        status_path = raw_status.resolve() if raw_status.is_absolute() else (project / raw_status).resolve()
    else:
        status_path = project / "STATUS.md"

    status_text = ""
    if status_path.is_file():
        with suppress(OSError):
            status_text = status_path.read_text(encoding="utf-8", errors="replace")
    if not status_text.strip():
        print(
            _compact_json(
                {
                    "spawned": False,
                    "reason": "STATUS.md missing or empty",
                    "status_path": str(status_path),
                }
            )
        )
        return 1

    runtime_env = _load_runtime_env()
    raw_addr = os.environ.get(runtime_env.LS_ADDRESS_ENV_VAR, "")
    csrf_token = os.environ.get(runtime_env.CSRF_TOKEN_ENV_VAR, "").strip()
    validated_addr = ""
    if raw_addr.strip():
        try:
            validated_addr = _validate_ls_address(raw_addr)
        except ValueError as exc:
            print(
                _compact_json(
                    {
                        "spawned": False,
                        "error": str(exc),
                        "status_path": str(status_path),
                    }
                )
            )
            return 1

    title = _resolve_handoff_title(status_text, project, args.title)
    prompt_text = (
        args.prompt.strip()
        if args.prompt is not None and args.prompt.strip()
        else _default_handoff_prompt(status_path.name)
    )
    raw_model = args.model if args.model is not None else os.environ.get("AGENCY_HANDOFF_MODEL", "")
    model = raw_model.strip()
    project_id = os.environ.get(runtime_env.PROJECT_ID_ENV_VAR, "").strip()
    raw_conv_id = args.conversation_id if args.conversation_id is not None else runtime_env.conversation_id()
    conv_id = raw_conv_id.strip()

    payload: dict[str, Any] = {
        "title": title,
        "tags": ["groundhog-agency", "handoff"],
        "prompt": [{"text": prompt_text}],
    }
    if project_id:
        payload["projectId"] = project_id
    if model:
        payload["model"] = model

    url = (
        f"http://{validated_addr}{_HANDOFF_ENDPOINT_PATH}"
        if validated_addr
        else f"http://<{runtime_env.LS_ADDRESS_ENV_VAR}>{_HANDOFF_ENDPOINT_PATH}"
    )

    if args.dry_run:
        print(
            _compact_json(
                {
                    "dry_run": True,
                    "spawned": False,
                    "url": url,
                    "headers": {
                        "Content-Type": "application/json",
                        "Connect-Protocol-Version": "1",
                        runtime_env.CSRF_HEADER_NAME: "<set>" if csrf_token else "<unset>",
                    },
                    "payload": payload,
                    "status_path": str(status_path),
                }
            )
        )
        return 0

    if not validated_addr or not csrf_token:
        print(
            _compact_json(
                {
                    "spawned": False,
                    "runtime": "standalone",
                    "status_path": str(status_path),
                    "reason": (
                        f"{runtime_env.LS_ADDRESS_ENV_VAR}/{runtime_env.CSRF_TOKEN_ENV_VAR} not set; "
                        "start a fresh session from STATUS.md"
                    ),
                }
            )
        )
        return 0

    req = urllib.request.Request(
        url,
        data=_compact_json(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            runtime_env.CSRF_HEADER_NAME: csrf_token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_HANDOFF_TIMEOUT_S) as resp:
            status_code = getattr(resp, "status", 200)
            if status_code != 200:
                raise ValueError(f"unexpected HTTP status: {status_code}")
            body_bytes = resp.read()
        resp_data = json.loads(body_bytes.decode("utf-8"))
        if not isinstance(resp_data, dict):
            raise ValueError("CreateConversation response is not a JSON object")
        conv_obj = resp_data.get("conversation")
        new_id = conv_obj.get("id") if isinstance(conv_obj, dict) else None
        if not isinstance(new_id, str) or not new_id.strip():
            raise ValueError("CreateConversation response missing conversation.id")
        new_id = new_id.strip()
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(
            _compact_json(
                {
                    "spawned": False,
                    "error": str(exc),
                    "status_path": str(status_path),
                }
            )
        )
        return 1

    marked_complete = _mark_handoff_complete(project, conv_id, new_id) if conv_id else False
    print(
        _compact_json(
            {
                "spawned": True,
                "conversation_id": new_id,
                "title": title,
                "status_path": str(status_path),
                "marked_complete": marked_complete,
            }
        )
    )
    return 0


def cmd_ws_create(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    ticket = _parse_ticket_number(args.ticket)
    result = _load_workspace().create_workspace(project, ticket, base=args.base, force=bool(args.force))
    print(_compact_json(result))
    return 0


def cmd_ws_diff(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    ws_mod = _load_workspace()
    if args.ws_dir:
        ws_dir = ws_mod.validate_ws_path(project, Path(args.ws_dir))
    elif args.ticket:
        ws_dir = ws_mod.workspace_path(project, _parse_ticket_number(args.ticket))
    else:
        raise ValueError("specify a ticket number or --ws-dir")
    result = ws_mod.diff_workspace(project, ws_dir)
    print(_compact_json(result))
    return 0


def cmd_ws_status(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    ticket = _parse_ticket_number(args.ticket) if args.ticket else None
    result = _load_workspace().status_workspace(project, ticket)
    print(_compact_json(result))
    return 0


def cmd_ws_clean(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    ws_mod = _load_workspace()
    if args.path:
        target: Path | int = Path(args.path)
    elif args.ticket:
        target = _parse_ticket_number(args.ticket)
    else:
        raise ValueError("specify a ticket number or --path to clean")
    result = ws_mod.clean_workspace(project, target)
    print(_compact_json(result))
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    if args.cli and args.serve:
        raise ValueError("cannot combine --cli and --serve")
    board_ui = _load_board_ui()
    if args.status:
        info = board_ui.daemon_status(agency_dir=args.agency_dir)
        print(_compact_json(info))
        return 0 if info["running"] else 1
    if args.stop:
        info = board_ui.stop_daemon(agency_dir=args.agency_dir)
        print(_compact_json(info))
        return 0
    _backfill_unknown_repo_policies(agency_dir=args.agency_dir)
    if args.serve:
        if args.foreground:
            return int(board_ui.serve_board(port=args.port, agency_dir=args.agency_dir))
        info = board_ui.start_daemon(port=args.port, agency_dir=args.agency_dir)
        note = "already running" if info.get("already_running") else "started"
        print(f"groundhog-agency board {note}: {info['url']} (pid {info['pid']}, log {info['log']})")
        return 0
    state = board_ui.load_board_state(
        agency_dir=args.agency_dir,
        repo=args.repo,
        harness=args.harness,
    )
    print(board_ui.format_cli_board(state))
    return 0


def build_parser() -> argparse.ArgumentParser:
    default_project = os.environ.get("AGENCY_PROJECT_DIR") or os.getcwd()
    parser = argparse.ArgumentParser(
        prog="agency-ops",
        description="Deterministic Git/GitHub orchestration CLI for groundhog-agency.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Pull default branch and flag failed agent-authored PRs")
    p_sync.add_argument("--project", default=default_project, help="repository root")
    p_sync.add_argument(
        "--all",
        action="store_true",
        help="sync all repositories registered in ~/.agency/repos.json",
    )
    p_sync.add_argument(
        "--harness",
        default=None,
        help="explicit runtime/harness attribution for board telemetry",
    )
    p_sync.set_defaults(fn=cmd_sync)

    p_pick = sub.add_parser("pick", help="Select unblocked, prioritised, file-disjoint tickets")
    p_pick.add_argument("--project", default=default_project, help="repository root")
    p_pick.add_argument("--max", type=int, default=2, help="maximum tickets to select")
    p_pick.add_argument("--owner", default=None, help="override trusted maintainer login")
    p_pick.set_defaults(fn=cmd_pick)

    p_claim = sub.add_parser("claim", help="Swap ready-for-agent for in-progress on ticket <N>")
    p_claim.add_argument("ticket", help="issue number (e.g. 32 or #32)")
    p_claim.add_argument("--project", default=default_project, help="repository root")
    p_claim.add_argument(
        "--harness",
        default=None,
        help="explicit runtime/harness attribution for board telemetry",
    )
    p_claim.add_argument("--turns", type=int, default=None, help="optional turn count for board telemetry")
    p_claim.set_defaults(fn=cmd_claim)

    p_ship = sub.add_parser("ship", help="Validate diff, push branch, open PR, and update labels")
    p_ship.add_argument("ticket", help="issue number (e.g. 32 or #32)")
    p_ship.add_argument(
        "branch",
        nargs="?",
        default=None,
        help="ticket branch name (optional when --ws is given)",
    )
    p_ship.add_argument("--ws", default=None, help="CoW workspace path under <project>/.ws/")
    p_ship.add_argument("--project", default=default_project, help="repository root")
    p_ship.add_argument("--title", default=None, help="override PR title")
    p_ship.add_argument("--verdict", default="", help="reviewer verdict (e.g. PASS)")
    p_ship.add_argument("--reason", default="", help="one-line reviewer summary")
    p_ship.add_argument("--base", default=None, help="base branch/ref override")
    p_ship.add_argument(
        "--policy",
        choices=["autonomous", "human-review"],
        default=None,
        help="override detected repo policy",
    )
    p_ship.add_argument(
        "--harness",
        default=None,
        help="explicit runtime/harness attribution for board telemetry",
    )
    p_ship.add_argument("--turns", type=int, default=None, help="optional turn count for board telemetry")
    p_ship.set_defaults(fn=cmd_ship)

    p_watch = sub.add_parser("watch", help="Check open agent-authored or specific PRs without pulling")
    p_watch.add_argument("--project", default=default_project, help="repository root")
    p_watch.add_argument("--prs", default=None, help="comma-separated PR numbers to check")
    p_watch.set_defaults(fn=cmd_watch)

    p_digest = sub.add_parser("digest", help="Summarise verdict metrics, open issues, and open PRs")
    p_digest.add_argument("--project", default=default_project, help="repository root")
    p_digest.add_argument("--days", type=int, default=7, help="verdict/ledger window in days (0 = all)")
    p_digest.add_argument(
        "--format",
        choices=["json", "markdown"],
        default="json",
        help="output format (default: json)",
    )
    p_digest.set_defaults(fn=cmd_digest)

    p_handoff = sub.add_parser("handoff", help="Spawn a fresh continuation session from STATUS.md")
    p_handoff.add_argument("--project", default=default_project, help="repository root")
    p_handoff.add_argument("--status", default=None, help="path to STATUS.md (default: <project>/STATUS.md)")
    p_handoff.add_argument("--title", default=None, help="override continuation session title")
    p_handoff.add_argument("--model", default=None, help="model override (fallback: AGENCY_HANDOFF_MODEL)")
    p_handoff.add_argument("--prompt", default=None, help="override continuation prompt text")
    p_handoff.add_argument(
        "--conversation-id",
        default=None,
        help="caller conversation ID (default: active host conversation ID)",
    )
    p_handoff.add_argument(
        "--dry-run",
        action="store_true",
        help="print CreateConversation request and payload without making an HTTP call",
    )
    p_handoff.set_defaults(fn=cmd_handoff)

    p_ws = sub.add_parser("ws", help="Manage CoW per-ticket workspaces under .ws/t-<N>")
    ws_sub = p_ws.add_subparsers(dest="ws_cmd", required=True)

    p_ws_create = ws_sub.add_parser("create", help="Create a CoW workspace for ticket <N>")
    p_ws_create.add_argument("ticket", help="issue number (e.g. 118 or #118)")
    p_ws_create.add_argument("--project", default=default_project, help="repository root")
    p_ws_create.add_argument("--base", default=None, help="base commit/ref override (default: HEAD)")
    p_ws_create.add_argument("--force", action="store_true", help="replace existing workspace")
    p_ws_create.set_defaults(fn=cmd_ws_create)

    p_ws_diff = ws_sub.add_parser("diff", help="Compute deterministic diff and changeset for workspace")
    p_ws_diff.add_argument("ticket", nargs="?", default=None, help="issue number (e.g. 118 or #118)")
    p_ws_diff.add_argument("--ws-dir", default=None, help="explicit workspace path under <project>/.ws/")
    p_ws_diff.add_argument("--project", default=default_project, help="repository root")
    p_ws_diff.set_defaults(fn=cmd_ws_diff)

    p_ws_status = ws_sub.add_parser("status", help="Inspect one or all workspaces under <project>/.ws/")
    p_ws_status.add_argument("ticket", nargs="?", default=None, help="optional issue number")
    p_ws_status.add_argument("--project", default=default_project, help="repository root")
    p_ws_status.set_defaults(fn=cmd_ws_status)

    p_ws_clean = ws_sub.add_parser("clean", help="Safely remove a workspace inside <project>/.ws/")
    p_ws_clean.add_argument("ticket", nargs="?", default=None, help="issue number (e.g. 118 or #118)")
    p_ws_clean.add_argument("--path", default=None, help="explicit workspace path under <project>/.ws/")
    p_ws_clean.add_argument("--project", default=default_project, help="repository root")
    p_ws_clean.set_defaults(fn=cmd_ws_clean)

    p_board = sub.add_parser("board", help="Display multi-project Kanban board via CLI or local web UI")
    p_board.add_argument(
        "--cli",
        action="store_true",
        help="print compact terminal Kanban summary (default)",
    )
    p_board.add_argument(
        "--serve",
        action="store_true",
        help="serve local web Kanban UI strictly on 127.0.0.1 (background daemon by default)",
    )
    p_board.add_argument(
        "--foreground",
        action="store_true",
        help="run --serve attached in the foreground instead of daemonising",
    )
    p_board.add_argument("--stop", action="store_true", help="stop the background Kanban daemon")
    p_board.add_argument("--status", action="store_true", help="show background Kanban daemon status")
    p_board.add_argument(
        "--port",
        type=int,
        default=8765,
        help="loopback port for --serve (default: 8765)",
    )
    p_board.add_argument("--repo", default=None, help="filter by repository slug (owner/repo)")
    p_board.add_argument(
        "--harness",
        default=None,
        help="filter by runtime/harness label",
    )
    p_board.add_argument("--agency-dir", default=None, help=argparse.SUPPRESS)
    p_board.set_defaults(fn=cmd_board)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.fn(args))
    except (RuntimeError, ValueError) as exc:
        print(f"agency-ops: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
