# ruff: noqa
"""Antigravity run_workflow audit script for /architect.

Installed to .agents/workflows/architect_audit.py by install.py.
Uses top-level await with Antigravity's workflow primitives (agent, parallel).
Accepts `args` dict:
  path          Optional subdirectory/file path filter (default: "")
  days          Git churn lookback window in days (default: 90)
  max_hotspots  Maximum hotspots to audit in parallel (default: 5)
  project       Repository root (default: AGENCY_PROJECT_DIR or ".")
"""

from __future__ import annotations

import json
import os
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

ARCHITECT_HOTSPOT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "file": {"type": "string"},
        "symptom": {"type": "string"},
        "deepening_move": {"type": "string"},
        "risk": {"type": "string", "enum": ["low", "medium", "high"]},
        "size": {"type": "string", "enum": ["S", "M", "L"]},
    },
    "required": ["file", "symptom", "deepening_move", "risk", "size"],
    "additionalProperties": False,
}


def _load_args() -> dict[str, Any]:
    raw = globals().get("args")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    return {}


def _enter_phase(name: str) -> None:
    fn = globals().get("phase")
    if callable(fn):
        fn(name)


def _parse_agent_result(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("{"):
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
    return {}


def compute_hotspots(project: Path, *, path: str, days: int, max_hotspots: int) -> list[dict[str, Any]]:
    cmd = [
        "git",
        "log",
        f"--since={days} days ago",
        "--name-only",
        "--pretty=format:",
    ]
    if path and path != ".":
        cmd.extend(["--", path])

    proc = subprocess.run(cmd, cwd=project, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        stderr = (proc.stderr or "").lower()
        if "does not have any commits yet" in stderr:
            return []
        detail = (proc.stderr or proc.stdout or "git log failed").strip().splitlines()
        msg = detail[-1] if detail else f"exit {proc.returncode}"
        raise RuntimeError(f"git log: {msg}")

    counts: Counter[str] = Counter()
    for line in (proc.stdout or "").splitlines():
        rel = line.strip()
        if rel:
            counts[rel] += 1

    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:max_hotspots]
    return [{"file": rel, "commits": commits} for rel, commits in ranked]


def _hotspot_prompt(hotspot: dict[str, Any], days: int, project: Path) -> str:
    target = hotspot["file"]
    commits = hotspot["commits"]
    return "\n".join(
        [
            f"Read-only module-depth audit of hotspot `{target}` ({commits} commits in {days} days).",
            f"Repository root: {project}",
            "Inspect the file and its immediate callers/tests. Never edit files.",
            "Evaluate for shallow modules, temporal/leaky decomposition, duplicated glue, missing seams, or deletable abstractions.",
            "Cite `file:line` in `symptom`, propose a concrete `deepening_move`, and rate `risk` (low/medium/high) and `size` (S/M/L).",
            "Return strict JSON matching ARCHITECT_HOTSPOT_SCHEMA.",
        ]
    )


ARGS = _load_args()
PROJECT = Path(str(ARGS.get("project") or os.environ.get("AGENCY_PROJECT_DIR") or ".")).resolve()
SCOPE_PATH = str(ARGS.get("path") or os.environ.get("AGENCY_ARCHITECT_PATH") or "").strip()
DAYS = max(1, int(ARGS.get("days") or os.environ.get("AGENCY_ARCHITECT_DAYS") or 90))
MAX_HOTSPOTS = max(1, int(ARGS.get("max_hotspots") or os.environ.get("AGENCY_ARCHITECT_MAX_HOTSPOTS") or 5))

_enter_phase("Git Churn Hotspots")
hotspots = compute_hotspots(PROJECT, path=SCOPE_PATH, days=DAYS, max_hotspots=MAX_HOTSPOTS)

_enter_phase("Audit Hotspots")
if hotspots:
    raw_outputs = await parallel(  # type: ignore[name-defined]  # noqa: F821
        hotspots,
        lambda hotspot: agent(  # type: ignore[name-defined]  # noqa: F821
            _hotspot_prompt(hotspot, DAYS, PROJECT),
            role="scout",
            model="inherit",
            schema=ARCHITECT_HOTSPOT_SCHEMA,
        ),
    )
else:
    raw_outputs = []

candidates: list[dict[str, str]] = []
for hotspot, raw_out in zip(hotspots, raw_outputs):
    parsed = _parse_agent_result(raw_out)
    risk = str(parsed.get("risk") or "medium").strip().lower()
    if risk not in {"low", "medium", "high"}:
        risk = "medium"
    size = str(parsed.get("size") or "M").strip().upper()
    if size not in {"S", "M", "L"}:
        size = "M"
    candidates.append(
        {
            "file": str(parsed.get("file") or hotspot["file"]).strip(),
            "symptom": str(parsed.get("symptom") or "").strip(),
            "deepening_move": str(parsed.get("deepening_move") or "").strip(),
            "risk": risk,
            "size": size,
        }
    )

ARCHITECT_SUMMARY: dict[str, Any] = {
    "project": str(PROJECT),
    "path": SCOPE_PATH,
    "days": DAYS,
    "max_hotspots": MAX_HOTSPOTS,
    "hotspots": hotspots,
    "candidates": candidates,
}
print(json.dumps(ARCHITECT_SUMMARY, separators=(",", ":")))
