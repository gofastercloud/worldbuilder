#!/usr/bin/env python3
"""Host runtime environment-variable and path isolation for groundhog-agency.

Centralises all host-specific environment variable names, default runtime
labels, and plugin root directories so the rest of ``harness/runtime/`` and
``install.py`` do not hardcode them across multiple modules.

Stdlib only (Python 3.9+). Works under ``python3 -I`` isolated mode.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

# Default runtime label recorded in board events and metrics.
DEFAULT_RUNTIME_LABEL = "agy"

# Explicit harness override env var.
HARNESS_ENV_VAR = "AGENCY_HARNESS"

# Host conversation ID env vars, checked in priority order.
CONVERSATION_ID_ENV_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "AGY_CONVERSATION_ID",
)

# Env vars indicating the host runtime is active.
RUNTIME_DETECT_ENV_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_AGENT",
    "AGY_CONVERSATION_ID",
)

# Subagent and turn circuit-breaker env vars.
SUBAGENT_ENV_VAR = "AGY_SUBAGENT"
TURN_WARN_ENV_VAR = "AGY_TURN_WARN"
TURN_STOP_ENV_VAR = "AGY_TURN_STOP"

# Host language-server handoff env vars and header.
LS_ADDRESS_ENV_VAR = "ANTIGRAVITY_LS_ADDRESS"
CSRF_TOKEN_ENV_VAR = "ANTIGRAVITY_CSRF_TOKEN"
PROJECT_ID_ENV_VAR = "ANTIGRAVITY_PROJECT_ID"
CSRF_HEADER_NAME = "x-antigravity-csrf-token"

# Plugin root / stash directory overrides and defaults.
PLUGIN_CONFIG_DIR_ENV_VAR = "AGENCY_PLUGIN_CONFIG_DIR"
PLUGIN_STASH_DIR_ENV_VAR = "AGENCY_PLUGIN_STASH_DIR"
DEFAULT_PLUGIN_CONFIG_DIR = Path("~/.gemini/config")
DEFAULT_PLUGIN_STASH_DIR = Path("~/.gemini/plugins-stash")
DEFAULT_USER_SKILLS_DIR = Path("~/.gemini/config/skills")
DEFAULT_WORKTREES_DIR = Path("~/.gemini/antigravity/worktrees")

# Obsolete .agents/ files from pre-restructure harness versions.
LEGACY_AGENTS_FILES: tuple[str, ...] = (
    ".agents/agy_hooks.py",
    ".agents/agy_plugins.py",
)

# Legacy user skill subdirectories linked by earlier installer versions.
LEGACY_USER_SKILL_SUBDIRS: tuple[tuple[str, ...], ...] = (
    (".codex", "skills"),
    (".gemini", "antigravity", "skills"),
)


def conversation_id(environ: Mapping[str, str] | None = None) -> str:
    """Return the active host conversation ID from the environment, or empty string."""
    env = os.environ if environ is None else environ
    for key in CONVERSATION_ID_ENV_VARS:
        val = env.get(key, "").strip()
        if val:
            return val
    return ""


def runtime_label(environ: Mapping[str, str] | None = None) -> str:
    """Return the active runtime label, honouring AGENCY_HARNESS when set."""
    env = os.environ if environ is None else environ
    override = env.get(HARNESS_ENV_VAR, "").strip()
    if override:
        return override
    if any(env.get(key, "").strip() for key in RUNTIME_DETECT_ENV_VARS):
        return DEFAULT_RUNTIME_LABEL
    return DEFAULT_RUNTIME_LABEL


def plugin_config_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the host plugin config directory (unexpanded default unless overridden)."""
    env = os.environ if environ is None else environ
    override = env.get(PLUGIN_CONFIG_DIR_ENV_VAR, "").strip()
    return Path(override) if override else DEFAULT_PLUGIN_CONFIG_DIR


def plugin_stash_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the host plugin stash directory (unexpanded default unless overridden)."""
    env = os.environ if environ is None else environ
    override = env.get(PLUGIN_STASH_DIR_ENV_VAR, "").strip()
    return Path(override) if override else DEFAULT_PLUGIN_STASH_DIR


def user_skill_dirs(home: Path) -> tuple[Path, ...]:
    """Return personal skill directories (host config skills and shared .agents/skills)."""
    return (home / ".gemini" / "config" / "skills", home / ".agents" / "skills")


def legacy_user_skill_dirs(home: Path) -> tuple[Path, ...]:
    """Return legacy user skill directories linked by earlier installer versions."""
    return tuple(home.joinpath(*parts) for parts in LEGACY_USER_SKILL_SUBDIRS)


def worktrees_dir() -> Path:
    """Return expanded legacy host worktrees root directory."""
    return DEFAULT_WORKTREES_DIR.expanduser()
