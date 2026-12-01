#!/usr/bin/env python3
"""groundhog-agency deterministic Git/GitHub orchestration CLI.

Replaces repetitive orchestrator tool turns with single-shot subcommands:
  sync   Pull default branch, flag failed agent-authored PRs, list in-progress work
  pick   Filter CODEOWNERS-authored ready tickets, resolve blockers, order, check disjoint files
  claim  Swap `ready-for-agent` for `in-progress` via `agent-gh` (with `gh` fallback)
  ship   Validate diff via `gtq.diff_problems`, check repo policy, push, open PR, queue merge/labels

Stdlib only (Python 3.9+). Outputs compact JSON on stdout.
"""

from __future__ import annotations

import argparse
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
from collections import Counter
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
SIZE_TOKEN_RE = re.compile(r"\b(XL|L|M|S)\b", re.IGNORECASE)
PR_NUM_RE = re.compile(r"/pull/(\d+)(?:$|[/?#])")
TICKET_CLOSE_RE = re.compile(r"\b(?:closes|fixes|resolves)\s+#(\d+)\b", re.IGNORECASE)
TICKET_BRANCH_RE = re.compile(r"\bt-(\d+)\b")

FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"})
FAILED_STATES = frozenset({"FAILURE", "ERROR"})
SIZE_RANK = {"XL": 4, "L": 3, "M": 2, "S": 1}

_GITHUB_REMOTE_PATTERNS = (
    re.compile(r"^git@github\.com:([^/]+/[^/]+?)(?:\.git)?$"),
    re.compile(r"^https?://(?:[^@]+@)?github\.com/([^/]+/[^/]+?)(?:\.git)?/?$"),
    re.compile(r"^ssh://git@github\.com/([^/]+/[^/]+?)(?:\.git)?/?$"),
)


def _load_gtq() -> ModuleType:
    name = "gtq_for_ops"
    spec = importlib.util.spec_from_file_location(name, HERE / "gtq.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


gtq = _load_gtq()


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


def _run(cmd: Sequence[str], cwd: Path, *, timeout: int = 60) -> str:
    proc = subprocess.run(
        list(cmd),
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "command failed").strip().splitlines()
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


def _trusted_owners(project: Path, override: str | None) -> list[str]:
    if override:
        return [override.lstrip("@")]
    owners = parse_codeowners(project)
    if owners:
        return owners
    slug = detect_github_slug(project)
    if slug and "/" in slug:
        return [slug.split("/", 1)[0]]
    raise RuntimeError(
        "cannot determine trusted maintainer: `.github/CODEOWNERS` missing/empty and no `origin` remote"
    )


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


def cmd_sync(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    git_bin = _resolve_bin("agent-git", "git")
    gh_bin = _resolve_bin("agent-gh", "gh")

    default = gtq.default_branch(project)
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
            "number,title,headRefName,body,statusCheckRollup,isDraft",
            "--limit",
            "20",
        ],
        cwd=project,
    )
    open_prs = json.loads(prs_raw or "[]")
    failed_prs: list[dict[str, Any]] = []
    flagged_tickets: set[int] = set()
    if isinstance(open_prs, list):
        for pr in open_prs:
            if not isinstance(pr, dict) or not _pr_has_failed_checks(pr):
                continue
            ticket = _extract_ticket_from_pr(pr)
            if ticket is not None and ticket not in flagged_tickets:
                flagged_tickets.add(ticket)
                _run([gh_bin, "issue", "edit", "--add-label", "needs-human", str(ticket)], cwd=project)
            failed_prs.append(
                {
                    "pr": pr.get("number"),
                    "ticket": ticket,
                    "title": pr.get("title", ""),
                }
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

    print(
        _compact_json(
            {
                "pulled": True,
                "default_branch": default,
                "open_pr_count": len(open_prs) if isinstance(open_prs, list) else 0,
                "failed_prs": failed_prs,
                "in_progress": in_progress if isinstance(in_progress, list) else [],
            }
        )
    )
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
                risk_rank=_parse_risk(body, labels),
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


def detect_repo_policy(project: Path) -> str:
    """Return `autonomous` or `human-review` from `groundhog agent-git status` or config."""
    slug = detect_github_slug(project)
    if not slug:
        return "autonomous"
    groundhog_bin = shutil.which("groundhog")
    if groundhog_bin:
        try:
            out = _run([groundhog_bin, "agent-git", "status"], cwd=project, timeout=15)
            pol = _policy_from_status_output(out, slug)
            if pol is not None:
                return pol
            return "autonomous"
        except RuntimeError:
            pass
    return _policy_from_config(slug) or "autonomous"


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


def cmd_ship(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    ticket = _parse_ticket_number(args.ticket)
    branch = args.branch.strip()
    default = gtq.default_branch(project)
    _validate_branch_name(branch, default)

    diff_base = args.base or f"origin/{default}"
    problems = gtq.diff_problems(project, diff_base, branch)
    if problems:
        print(
            f"refusing to ship `{branch}`: " + "; ".join(problems),
            file=sys.stderr,
        )
        return 1

    git_bin = _resolve_bin("agent-git", "git")
    gh_bin = _resolve_bin("agent-gh", "gh")
    policy = args.policy or detect_repo_policy(project)
    base_branch = args.base.removeprefix("origin/") if args.base else default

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
        pr_url = _run(pr_cmd, cwd=project).strip()
    finally:
        with suppress(OSError):
            os.unlink(tmp_name)

    pr_ref = _extract_pr_ref(pr_url, branch)
    merged_queued = False
    if policy == "autonomous":
        _run([gh_bin, "pr", "merge", "--squash", "--auto", "--delete-branch", pr_ref], cwd=project)
        merged_queued = True
        _run([gh_bin, "issue", "edit", "--remove-label", "in-progress", str(ticket)], cwd=project)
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

    print(
        _compact_json(
            {
                "ticket": ticket,
                "branch": branch,
                "policy": policy,
                "pr_url": pr_url,
                "pr_ref": pr_ref,
                "draft": policy == "human-review",
                "merged_queued": merged_queued,
            }
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    default_project = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    parser = argparse.ArgumentParser(
        prog="agency-ops",
        description="Deterministic Git/GitHub orchestration CLI for groundhog-agency.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Pull default branch and flag failed agent-authored PRs")
    p_sync.add_argument("--project", default=default_project, help="repository root")
    p_sync.set_defaults(fn=cmd_sync)

    p_pick = sub.add_parser("pick", help="Select unblocked, prioritised, file-disjoint tickets")
    p_pick.add_argument("--project", default=default_project, help="repository root")
    p_pick.add_argument("--max", type=int, default=2, help="maximum tickets to select")
    p_pick.add_argument("--owner", default=None, help="override trusted maintainer login")
    p_pick.set_defaults(fn=cmd_pick)

    p_claim = sub.add_parser("claim", help="Swap ready-for-agent for in-progress on ticket <N>")
    p_claim.add_argument("ticket", help="issue number (e.g. 32 or #32)")
    p_claim.add_argument("--project", default=default_project, help="repository root")
    p_claim.set_defaults(fn=cmd_claim)

    p_ship = sub.add_parser("ship", help="Validate diff, push branch, open PR, and update labels")
    p_ship.add_argument("ticket", help="issue number (e.g. 32 or #32)")
    p_ship.add_argument("branch", help="ticket branch name")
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
    p_ship.set_defaults(fn=cmd_ship)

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
