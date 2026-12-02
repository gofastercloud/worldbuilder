#!/usr/bin/env python3
"""groundhog-agency verdict & metrics CLI (stdlib only, Python 3.9+)."""

from __future__ import annotations

import sys

if sys.version_info < (3, 9):  # noqa: UP036 (hooks may run on any python3 on PATH)
    print("groundhog-agency hooks need Python 3.9 or later", file=sys.stderr)
    sys.exit(0)

import argparse
import csv
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import time
from collections import defaultdict
from collections.abc import Iterable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from types import ModuleType

TICKET_RE = re.compile(r"(?:^|/)t-(\d{1,6})(?:-|$)")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
EVENTS_FILE = "events.jsonl"
VERDICT_FIELDS = ["recorded_at", "ticket", "attempt", "result", "reason"]
_VERDICT_BOARD_EVENTS = {
    "PASS": "review_pass", "FAIL": "review_fail", "NEEDS_HUMAN": "needs_human", "BLOCKED": "needs_human",
}  # fmt: skip
_board_mod: ModuleType | None = None


def ticket_of(branch: str) -> str:
    m = TICKET_RE.search(branch)
    return m.group(1) if m else ""


def csv_safe(value: object) -> object:
    """Neutralise spreadsheet formulas (a branch or reason can start with `=`)."""
    return ("'" + value) if isinstance(value, str) and value.startswith(FORMULA_PREFIXES) else value


def _num(value: object) -> float:
    try:
        return float(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _ts(raw: object) -> float:
    if not isinstance(raw, str) or not raw:
        return 0.0
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def agency_root(project: Path) -> Path:
    """Resolve the repository root that owns ``.agency/`` (sharing across linked worktrees)."""
    try:
        resolved = project.resolve()
        if not resolved.is_dir():
            return project
        proc = subprocess.Popen(
            ["git", "-C", str(resolved), "rev-parse", "--git-common-dir"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )  # fmt: skip
        out, _ = proc.communicate(timeout=2)
        raw = out.strip() if proc.returncode == 0 else ""
        if not raw:
            return project
        common = (Path(raw) if Path(raw).is_absolute() else resolved / raw).resolve()
    except (OSError, subprocess.SubprocessError):
        return project
    return common.parent if common.name == ".git" and common.parent.is_dir() else project


def existing_agency_dir(project: Path) -> Path | None:
    """Return ``<agency_root>/.agency`` if it already exists safely, without creating it."""
    root = agency_root(project)
    d = root / ".agency"
    with suppress(OSError):
        if not d.is_symlink() and d.is_dir() and d.resolve().parent == root.resolve():
            return d
    return None


def agency_dir(project: Path) -> Path | None:
    """``<agency_root>/.agency``, created 0700. None if it is a symlink or escapes the root."""
    root = agency_root(project)
    d = root / ".agency"
    if d.is_symlink():
        return None
    d.mkdir(mode=0o700, exist_ok=True)
    if d.resolve().parent != root.resolve():
        return None
    if d.stat().st_mode & 0o077:
        os.chmod(d, 0o700)
    return d


def _write_atomic(d: Path, name: str, content: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, d / name)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def append_event(project: Path, event: str, **fields: object) -> bool:
    """Best-effort append of one JSONL telemetry event to ``.agency/events.jsonl``."""
    try:
        d = agency_dir(project)
        if d is None or (path := d / EVENTS_FILE).is_symlink():
            return False
        record: dict[str, object] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event,
            **fields,
        }
        line = json.dumps(record, separators=(",", ":")) + "\n"
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8") as fh:
            fh.write(line)
        return True
    except Exception:
        return False


def read_ledger(ledger: Path) -> list[dict[str, str]]:
    """Read legacy ``.agency/ledger.csv`` rows if present, keeping latest per (session, chain)."""
    if not ledger.exists():
        return []
    latest: dict[tuple[str, str], dict[str, str]] = {}
    with ledger.open(newline="", encoding="utf-8", errors="replace") as fh:
        for row in csv.DictReader(fh):
            session, chain = row.get("session"), row.get("chain")
            if session and chain and session != "session":
                latest[(session, chain)] = row
    return list(latest.values())


def _load_board() -> ModuleType | None:
    global _board_mod
    if _board_mod is not None:
        return _board_mod
    board_path = Path(__file__).resolve().parent / "board.py"
    if not board_path.is_file():
        return None
    with suppress(Exception):
        spec = importlib.util.spec_from_file_location("board_for_gtq", board_path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules["board_for_gtq"] = mod
            spec.loader.exec_module(mod)
            _board_mod = mod
    return _board_mod


def _emit_verdict_to_board(project: Path, *, ticket: str, attempt: int, result: str) -> None:
    board = _load_board()
    event = _VERDICT_BOARD_EVENTS.get(result.strip().upper())
    if board is None or event is None:
        return
    with suppress(Exception):
        board.record_event(
            repo_slug=board.detect_repo_slug(project), ticket=ticket, event=event, attempt=attempt
        )


def append_verdict(project: Path, *, ticket: str, attempt: int, result: str, reason: str = "") -> Path | None:
    """Append one reviewer verdict row to ``.agency/verdicts.csv`` safely."""
    d = agency_dir(project)
    if d is None:
        return None
    verdicts = d / "verdicts.csv"
    row = {
        "recorded_at": datetime.now().isoformat(timespec="seconds"), "ticket": csv_safe(ticket.lstrip("#")),
        "attempt": attempt, "result": result.upper(),
        "reason": csv_safe(reason.replace("\n", " ").strip()[:240]),
    }  # fmt: skip
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(verdicts, flags, 0o600)
    try:
        size = os.fstat(fd).st_size
        needs_newline = size > 0 and (os.lseek(fd, -1, os.SEEK_END) >= 0 and os.read(fd, 1) != b"\n")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=VERDICT_FIELDS)
        if size == 0:
            w.writeheader()
        elif needs_newline:
            fh.write("\n")
        w.writerow(row)
    _emit_verdict_to_board(project, ticket=ticket, attempt=attempt, result=result)
    return verdicts


def read_verdicts(project: Path) -> list[dict[str, str]]:
    d = existing_agency_dir(project)
    p = (d / "verdicts.csv") if d is not None else None
    if p is None or not p.is_file() or p.is_symlink():
        return []
    with p.open(newline="", encoding="utf-8", errors="replace") as fh:
        return [r for r in csv.DictReader(fh) if r.get("ticket") and r.get("ticket") != "ticket"]


def _events_file(project: Path) -> Path | None:
    d = existing_agency_dir(project)
    p = (d / EVENTS_FILE) if d is not None else None
    return p if p is not None and p.is_file() and not p.is_symlink() else None


def read_events(project: Path) -> list[dict[str, object]]:
    """Read valid JSON object records from ``.agency/events.jsonl`` (skipping malformed lines)."""
    p = _events_file(project)
    if p is None:
        return []
    records: list[dict[str, object]] = []
    with suppress(OSError), p.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not (s := line.strip()):
                continue
            with suppress(json.JSONDecodeError):
                parsed = json.loads(s)
                if isinstance(parsed, dict) and isinstance(parsed.get("event"), str):
                    records.append(parsed)
    return records


def _summarize_events(events: Iterable[dict[str, object]]) -> dict[str, object]:
    counts: dict[str, int] = defaultdict(int)
    saved_chars = 0
    for rec in events:
        counts[str(rec["event"])] += 1
        raw_saved = rec.get("saved_chars")
        if isinstance(raw_saved, (int, float)) and not isinstance(raw_saved, bool) and raw_saved > 0:
            saved_chars += int(raw_saved)
    return {
        "events": dict(sorted(counts.items())),
        "total_events": sum(counts.values()),
        "saved_chars": saved_chars,
    }


def _format_hook_savings(savings: dict[str, object]) -> str:
    events = savings.get("events")
    counts = events if isinstance(events, dict) else {}
    saved_chars = int(savings.get("saved_chars") or 0)  # type: ignore[arg-type]
    counts_str = ", ".join(f"{k}={v}" for k, v in counts.items()) or "none"
    return f"Hook savings:       {counts_str}; saved_chars={saved_chars}"


def compute_metrics(project: Path) -> dict[str, object]:
    """Compute first-pass rate, retry recovery, escalation rate, and hook savings."""
    by_ticket: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in read_verdicts(project):
        by_ticket[row["ticket"]].append(row)
    total = len(by_ticket)
    first_pass = retry_pass = escalated = 0
    for rows in by_ticket.values():
        ordered = sorted(rows, key=lambda r: int(_num(r.get("attempt") or 1)))
        if ordered[0].get("result") == "PASS":
            first_pass += 1
        elif any(r.get("result") == "PASS" for r in ordered[1:]):
            retry_pass += 1
        else:
            escalated += 1
    d = existing_agency_dir(project)
    ticket_usd: dict[str, float] = defaultdict(float)
    for r in read_ledger(d / "ledger.csv") if d is not None else []:
        if t := str(r.get("ticket") or "").strip():
            ticket_usd[t] += _num(r.get("usd"))
    avg_usd = (sum(ticket_usd.values()) / len(ticket_usd)) if ticket_usd else None
    result: dict[str, object] = {
        "tickets_reviewed": total, "first_pass": first_pass, "retry_pass": retry_pass,
        "escalated": escalated, "first_pass_rate": round(first_pass / total, 3) if total else None,
        "passed_tickets": first_pass + retry_pass,
        "avg_usd_per_ticket": round(avg_usd, 4) if avg_usd is not None else None,
    }  # fmt: skip
    if _events_file(project) is not None:
        result["hook_savings"] = _summarize_events(read_events(project))
    return result


def cmd_verdict(args: argparse.Namespace) -> int:
    proj = Path(args.project).resolve()
    dst = append_verdict(
        proj, ticket=args.ticket, attempt=args.attempt, result=args.result, reason=args.reason or ""
    )
    if dst is None:
        print("groundhog-agency verdict: .agency is a symlink or outside the project", file=sys.stderr)
        return 1
    print(f"recorded: #{args.ticket.lstrip('#')} attempt {args.attempt} -> {args.result.upper()}")
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    m = compute_metrics(Path(args.project).resolve())
    if args.as_json:
        print(json.dumps(m, indent=2))
        return 0
    total = int(m["tickets_reviewed"])  # type: ignore[arg-type]
    if total == 0:
        print("No reviewer verdicts recorded yet (.agency/verdicts.csv).")
    else:
        rate = float(m["first_pass_rate"] or 0.0)  # type: ignore[arg-type]
        print(f"Tickets reviewed:   {total}\nFirst-pass PASS:    {m['first_pass']} ({rate:.0%})")
        print(f"Passed on retry:    {m['retry_pass']}\nEscalated (human):  {m['escalated']}")
        if m["avg_usd_per_ticket"] is not None:
            print(f"Avg USD / ticket:   ${float(m['avg_usd_per_ticket']):.2f} (API list prices)")  # type: ignore[arg-type]
    if isinstance(savings := m.get("hook_savings"), dict):
        print(_format_hook_savings(savings))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="gtq", description=(__doc__ or "").strip().splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    default_proj = os.environ.get("AGENCY_PROJECT_DIR") or os.getcwd()
    vd = sub.add_parser("verdict", help="record a reviewer PASS/FAIL verdict in .agency/verdicts.csv")
    vd.add_argument("--ticket", required=True)
    vd.add_argument("--attempt", type=int, default=1)
    vd.add_argument("--result", choices=["PASS", "FAIL", "pass", "fail"], required=True)
    vd.add_argument("--reason", default="")
    vd.add_argument("--project", default=default_proj)
    vd.set_defaults(fn=cmd_verdict)
    mt = sub.add_parser("metrics", help="print factory quality metrics (first-pass rate, hook savings)")
    mt.add_argument("--project", default=default_proj)
    mt.add_argument("--json", action="store_true", dest="as_json")
    mt.set_defaults(fn=cmd_metrics)
    args = p.parse_args(sys.argv[1:] if argv is None else argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
