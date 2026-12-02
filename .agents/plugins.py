#!/usr/bin/env python3
"""Global plugin audit and stash helper for groundhog-agency.

Reduces Turn-1 skill and MCP catalogue token overhead by auditing globally
installed plugins (~/.gemini/config/plugins/ and config.json)
and stashing heavy or project-specific plugins into ~/.gemini/plugins-stash/
for per-workspace activation via .agents/plugins.json.

Stdlib only (Python 3.9+). Dry-run by default for `stash`; pass `--apply` to
mutate disk.
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 9):  # noqa: UP036 (may run on system python3)
    print("plugins.py requires Python 3.9 or later", file=sys.stderr)
    sys.exit(1)

import argparse
import importlib.util
import json
import os
import shutil
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent


def _load_runtime_env() -> ModuleType:
    mod_name = "env_for_runtime_plugins"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, HERE / "env.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


runtime_env = _load_runtime_env()

DEFAULT_CONFIG_DIR: Path = runtime_env.plugin_config_dir()
DEFAULT_STASH_DIR: Path = runtime_env.plugin_stash_dir()

# Heuristic Turn-1 token weights: skill frontmatter (name + description) + wrapper,
# MCP server tool catalogue, and unconditionally injected rules/*.md content.
SKILL_BASE_TOKENS = 40
MCP_SERVER_TOKENS = 500
HEAVY_TOKEN_THRESHOLD = 300


class PluginError(Exception):
    """Raised when plugin audit or stash preflight validation fails."""


@dataclass(frozen=True)
class PluginInfo:
    name: str
    path: str
    enabled: bool
    is_symlink: bool
    symlink_target: str | None
    broken_symlink: bool
    skills: int
    mcp_servers: int
    rules: int
    est_tokens: int


@dataclass(frozen=True)
class AuditReport:
    config_dir: str
    plugins_dir: str
    plugins: list[PluginInfo]
    enabled_count: int
    disabled_count: int
    total_skills: int
    total_mcp_servers: int
    total_est_tokens: int
    stash_candidates: list[str]
    keep_global: list[str]
    estimated_global_tokens_after_split: int

    def to_dict(self) -> dict[str, object]:
        return {
            "config_dir": self.config_dir,
            "plugins_dir": self.plugins_dir,
            "plugins": [asdict(p) for p in self.plugins],
            "enabled_count": self.enabled_count,
            "disabled_count": self.disabled_count,
            "total_skills": self.total_skills,
            "total_mcp_servers": self.total_mcp_servers,
            "total_est_tokens": self.total_est_tokens,
            "stash_candidates": self.stash_candidates,
            "keep_global": self.keep_global,
            "estimated_global_tokens_after_split": self.estimated_global_tokens_after_split,
        }


@dataclass(frozen=True)
class PlannedMove:
    name: str
    src: Path
    dst: Path
    is_symlink: bool
    symlink_target: str | None


@dataclass(frozen=True)
class StashPlan:
    config_dir: Path
    stash_dir: Path
    moves: list[PlannedMove]
    config_json: Path
    backup_path: Path | None
    config_updated: bool
    snippet: dict[str, object]
    applied: bool


def _write_atomic(dst: Path, data: bytes) -> None:
    """Write via a temp file and atomic rename."""
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dst)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _display_stash_path(stash_dir: Path, raw_arg: str | None = None) -> str:
    if raw_arg and raw_arg.strip():
        cleaned = raw_arg.strip().rstrip("/")
        return cleaned or "/"
    try:
        rel = stash_dir.resolve().relative_to(Path.home().resolve())
        return f"~/{rel.as_posix()}"
    except ValueError:
        return str(stash_dir)


def _validate_plugin_name(name: str) -> str:
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or any(ch.isspace() for ch in cleaned)
    ):
        raise PluginError(f"invalid plugin name: {name!r}")
    return cleaned


def _read_json_dict(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _frontmatter_char_len(skill_md: Path) -> int:
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    if not text.startswith("---\n"):
        return min(len(text), 400)
    parts = text.split("---\n", 2)
    if len(parts) < 3:
        return min(len(text), 400)
    return len(parts[1])


def _count_plugin_surface(plugin_dir: Path) -> tuple[int, int, int, int]:
    """Return (skills, mcp_servers, rules, est_tokens) for a plugin directory."""
    if not plugin_dir.is_dir():
        return 0, 0, 0, 0

    skills = 0
    skill_tokens = 0
    skills_dir = plugin_dir / "skills"
    if skills_dir.is_dir():
        try:
            entries = sorted(skills_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            skill_md = entry / "SKILL.md"
            if entry.is_dir() and skill_md.is_file():
                skills += 1
                skill_tokens += SKILL_BASE_TOKENS + (_frontmatter_char_len(skill_md) // 4)

    server_names: set[str] = set()
    for fname in ("mcp_config.json", ".mcp.json", "mcp.json"):
        data = _read_json_dict(plugin_dir / fname)
        servers = data.get("mcpServers")
        if isinstance(servers, dict):
            for key in servers:
                server_names.add(str(key))
    mcp_servers = len(server_names)
    mcp_tokens = mcp_servers * MCP_SERVER_TOKENS

    rules = 0
    rule_tokens = 0
    rules_dir = plugin_dir / "rules"
    if rules_dir.is_dir():
        try:
            rule_files = sorted(rules_dir.glob("*.md"), key=lambda p: p.name)
        except OSError:
            rule_files = []
        for rf in rule_files:
            if rf.is_file():
                rules += 1
                with suppress(OSError):
                    rule_tokens += len(rf.read_text(encoding="utf-8", errors="replace")) // 4

    return skills, mcp_servers, rules, skill_tokens + mcp_tokens + rule_tokens


def audit_plugins(config_dir: Path, stash_dir: Path | None = None) -> AuditReport:
    """Scan `<config_dir>/plugins/` and `config.json` and estimate Turn-1 overhead."""
    _ = stash_dir  # kept for symmetric API with CLI options
    cfg_dir = config_dir.expanduser()
    plugins_dir = cfg_dir / "plugins"
    cfg = _read_json_dict(cfg_dir / "config.json")
    raw_cfg_plugins = cfg.get("plugins")
    cfg_plugins: dict[str, object] = raw_cfg_plugins if isinstance(raw_cfg_plugins, dict) else {}

    infos: list[PluginInfo] = []
    if plugins_dir.is_dir():
        try:
            entries = sorted(plugins_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if entry.name.startswith("."):
                continue
            is_symlink = entry.is_symlink()
            broken_symlink = is_symlink and not entry.is_dir()
            if not is_symlink and not entry.is_dir():
                continue
            symlink_target: str | None = None
            if is_symlink:
                try:
                    symlink_target = os.readlink(entry)
                except OSError:
                    symlink_target = None

            manifest = _read_json_dict(entry / "plugin.json") if not broken_symlink else {}
            cfg_entry = cfg_plugins.get(entry.name)
            if isinstance(cfg_entry, dict) and isinstance(cfg_entry.get("enabled"), bool):
                enabled = bool(cfg_entry["enabled"])
            else:
                enabled = not bool(manifest.get("disabled"))

            skills, mcp_servers, rules, est_tokens = (
                (0, 0, 0, 0) if broken_symlink else _count_plugin_surface(entry)
            )
            infos.append(
                PluginInfo(
                    name=entry.name,
                    path=str(entry),
                    enabled=enabled,
                    is_symlink=is_symlink,
                    symlink_target=symlink_target,
                    broken_symlink=broken_symlink,
                    skills=skills,
                    mcp_servers=mcp_servers,
                    rules=rules,
                    est_tokens=est_tokens,
                )
            )

    enabled_infos = [p for p in infos if p.enabled]
    disabled_count = len(infos) - len(enabled_infos)
    total_skills = sum(p.skills for p in enabled_infos)
    total_mcp = sum(p.mcp_servers for p in enabled_infos)
    total_tokens = sum(p.est_tokens for p in enabled_infos)

    stash_candidates: list[str] = []
    keep_global: list[str] = []
    kept_tokens = 0
    for p in sorted(enabled_infos, key=lambda item: (-item.est_tokens, item.name)):
        if p.skills >= 3 or p.mcp_servers >= 1 or p.est_tokens >= HEAVY_TOKEN_THRESHOLD:
            stash_candidates.append(p.name)
        else:
            keep_global.append(p.name)
            kept_tokens += p.est_tokens

    return AuditReport(
        config_dir=str(cfg_dir),
        plugins_dir=str(plugins_dir),
        plugins=infos,
        enabled_count=len(enabled_infos),
        disabled_count=disabled_count,
        total_skills=total_skills,
        total_mcp_servers=total_mcp,
        total_est_tokens=total_tokens,
        stash_candidates=stash_candidates,
        keep_global=keep_global,
        estimated_global_tokens_after_split=kept_tokens,
    )


def format_audit_report(report: AuditReport, stash_dir: Path) -> str:
    """Render a concise human-readable Turn-1 plugin overhead report."""
    lines: list[str] = [
        f"Global plugins audit ({report.plugins_dir})",
        (
            f"Summary: {report.enabled_count} enabled, {report.disabled_count} disabled | "
            f"{report.total_skills} skills, {report.total_mcp_servers} MCP servers | "
            f"~{report.total_est_tokens} Turn-1 tokens (est.)"
        ),
    ]
    if not report.plugins:
        lines.append("No plugins found.")
        return "\n".join(lines)

    lines.append("")
    lines.append(f"{'Plugin':<26} {'State':<9} {'Skills':>6} {'MCP':>4} {'Rules':>5} {'~Tokens':>8}")
    lines.append("-" * 64)
    for p in sorted(report.plugins, key=lambda item: (not item.enabled, -item.est_tokens, item.name)):
        state = "enabled" if p.enabled else "disabled"
        suffix = " (broken symlink)" if p.broken_symlink else (" (symlink)" if p.is_symlink else "")
        label = f"{p.name}{suffix}"
        lines.append(
            f"{label:<26} {state:<9} {p.skills:>6} {p.mcp_servers:>4} {p.rules:>5} {p.est_tokens:>8}"
        )

    lines.append("")
    lines.append("Recommended per-workspace split:")
    if report.keep_global:
        lines.append(
            f"  Keep global (~{report.estimated_global_tokens_after_split} est. tokens): "
            + ", ".join(report.keep_global)
        )
    else:
        lines.append("  Keep global: (none)")

    if report.stash_candidates:
        lines.append("  Stash for per-workspace opt-in: " + ", ".join(report.stash_candidates))
        stash_display = _display_stash_path(stash_dir)
        joined = " ".join(report.stash_candidates)
        csv = ",".join(report.stash_candidates)
        lines.append(
            f"  1) Preview stash: python3 .agents/plugins.py stash {joined} --stash-dir {stash_display}"
        )
        lines.append(f"  2) Apply stash:   python3 .agents/plugins.py stash {joined} --apply")
        lines.append(f"  3) Scope a repo:  python3 install.py /path/to/repo --plugins {csv}")
    else:
        lines.append("  Stash candidates: (none — global overhead is already lightweight)")
    return "\n".join(lines)


def plugins_json_snippet(plugins: Sequence[str], stash_dir_str: str) -> dict[str, object]:
    """Return the `.agents/plugins.json` schema for the given plugin list."""
    return {
        "entries": [
            {
                "path": stash_dir_str,
                "include_only": list(plugins),
            }
        ]
    }


def _next_backup_path(config_json: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = config_json.parent / f"config.json.bak.{stamp}"
    idx = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = config_json.parent / f"config.json.bak.{stamp}-{idx}"
        idx += 1
    return candidate


def stash_plugins(
    plugin_names: Sequence[str],
    *,
    config_dir: Path,
    stash_dir: Path,
    apply: bool = False,
    stash_path_display: str | None = None,
) -> StashPlan:
    """Move specified global plugins into `stash_dir` (dry-run unless `apply=True`)."""
    cfg_dir = config_dir.expanduser()
    plugins_dir = cfg_dir / "plugins"
    dst_root = stash_dir.expanduser()

    cleaned_names = list(dict.fromkeys(_validate_plugin_name(n) for n in plugin_names))
    if not cleaned_names:
        raise PluginError("at least one plugin name is required")

    moves: list[PlannedMove] = []
    for name in cleaned_names:
        src = plugins_dir / name
        if not src.exists() and not src.is_symlink():
            raise PluginError(f"plugin not found in {plugins_dir}: {name}")
        if not src.is_symlink() and not src.is_dir():
            raise PluginError(f"plugin entry is not a directory or symlink: {src}")
        dst = dst_root / name
        if dst.exists() or dst.is_symlink():
            raise PluginError(f"destination already exists in stash: {dst}")

        is_symlink = src.is_symlink()
        symlink_target: str | None = None
        if is_symlink:
            raw_target = os.readlink(src)
            if os.path.isabs(raw_target):
                symlink_target = raw_target
            else:
                symlink_target = str((src.parent / raw_target).resolve())
        moves.append(
            PlannedMove(
                name=name,
                src=src,
                dst=dst,
                is_symlink=is_symlink,
                symlink_target=symlink_target,
            )
        )

    config_json = cfg_dir / "config.json"
    if config_json.is_symlink():
        raise PluginError(f"refusing to modify symlinked config.json: {config_json}")

    display_path = _display_stash_path(dst_root, stash_path_display)
    snippet = plugins_json_snippet(cleaned_names, display_path)

    if not apply:
        planned_backup = _next_backup_path(config_json) if config_json.exists() else None
        return StashPlan(
            config_dir=cfg_dir,
            stash_dir=dst_root,
            moves=moves,
            config_json=config_json,
            backup_path=planned_backup,
            config_updated=False,
            snippet=snippet,
            applied=False,
        )

    backup_path: Path | None = None
    config_updated = False
    if config_json.exists():
        raw_bytes = config_json.read_bytes()
        backup_path = _next_backup_path(config_json)
        _write_atomic(backup_path, raw_bytes)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("plugins"), dict):
            plugins_map = parsed["plugins"]
            removed = False
            for name in cleaned_names:
                if name in plugins_map:
                    del plugins_map[name]
                    removed = True
            if removed:
                new_text = json.dumps(parsed, indent=2, ensure_ascii=False) + "\n"
                _write_atomic(config_json, new_text.encode("utf-8"))
                config_updated = True

    dst_root.mkdir(parents=True, exist_ok=True)
    for mv in moves:
        if mv.is_symlink:
            assert mv.symlink_target is not None
            mv.dst.symlink_to(mv.symlink_target)
            mv.src.unlink()
        else:
            shutil.move(str(mv.src), str(mv.dst))

    return StashPlan(
        config_dir=cfg_dir,
        stash_dir=dst_root,
        moves=moves,
        config_json=config_json,
        backup_path=backup_path,
        config_updated=config_updated,
        snippet=snippet,
        applied=True,
    )


def format_stash_plan(plan: StashPlan) -> str:
    """Format a dry-run or applied stash summary plus `.agents/plugins.json` snippet."""
    lines: list[str] = []
    if plan.applied:
        lines.append(f"Stashed {len(plan.moves)} plugin(s) into {plan.stash_dir}:")
    else:
        lines.append(f"[DRY-RUN] Planned stash of {len(plan.moves)} plugin(s) into {plan.stash_dir}:")

    for mv in plan.moves:
        kind = f" (symlink -> {mv.symlink_target})" if mv.is_symlink else ""
        lines.append(f"  {mv.src} -> {mv.dst}{kind}")

    if plan.backup_path is not None:
        verb = "Backed up" if plan.applied else "Would back up"
        lines.append(f"  {verb} {plan.config_json} -> {plan.backup_path}")
        if plan.applied and plan.config_updated:
            lines.append(f"  Updated {plan.config_json} (removed stashed plugin entries)")

    lines.append("")
    lines.append("Per-workspace .agents/plugins.json snippet:")
    lines.append(json.dumps(plan.snippet, indent=2, ensure_ascii=False))
    csv = ",".join(mv.name for mv in plan.moves)
    lines.append("")
    lines.append(f"Or generate via installer: python3 install.py /path/to/repo --plugins {csv}")
    if not plan.applied:
        lines.append("Re-run with --apply to execute these moves.")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config-dir",
        default=str(DEFAULT_CONFIG_DIR),
        help=f"Plugin config directory (default: {DEFAULT_CONFIG_DIR})",
    )
    common.add_argument(
        "--stash-dir",
        default=str(DEFAULT_STASH_DIR),
        help=f"Directory for stashed plugins (default: {DEFAULT_STASH_DIR})",
    )

    parser = argparse.ArgumentParser(
        description="Audit global plugins and stash heavy plugins for per-workspace scoping."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    audit_p = sub.add_parser(
        "audit",
        parents=[common],
        help="Scan global plugins, estimate Turn-1 token overhead, and recommend a per-workspace split",
    )
    audit_p.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    stash_p = sub.add_parser(
        "stash",
        parents=[common],
        help="Move specified plugins from global plugins/ into stash-dir (dry-run by default)",
    )
    stash_p.add_argument("plugins", nargs="+", help="Plugin directory name(s) to stash")
    stash_p.add_argument(
        "--apply",
        action="store_true",
        help="Actually move plugins and back up/update config.json (default is dry-run)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    config_dir = Path(args.config_dir)
    stash_dir = Path(args.stash_dir)

    if args.command == "audit":
        report = audit_plugins(config_dir, stash_dir=stash_dir)
        if args.json:
            print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        else:
            print(format_audit_report(report, stash_dir=stash_dir.expanduser()))
        return 0

    if args.command == "stash":
        try:
            plan = stash_plugins(
                args.plugins,
                config_dir=config_dir,
                stash_dir=stash_dir,
                apply=bool(args.apply),
                stash_path_display=str(args.stash_dir),
            )
        except PluginError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(format_stash_plan(plan))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
