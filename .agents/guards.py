#!/usr/bin/env python3
"""Shared command, path, credential, and git-mutation safety guards for groundhog-agency.

Single source of truth imported by ``hooks.py``, ``precheck.py``, and ``ops.py``.
Stdlib only (Python 3.9+). Works under ``python3 -I`` isolated mode.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from contextlib import suppress
from pathlib import Path

SUBAGENT_TYPES = {"implementer", "reviewer", "scout", "researcher"}

# Paths only the maintainer changes: the harness and its state, git internals, CI,
# MCP config and the shared instructions.
PROTECTED_PATH = re.compile(
    r"(?:^|/)\.agents(?:/|$)"
    r"|(?:^|/)\.git(?:/|$)"
    r"|(?:^|/)\.github/"
    r"|(?:^|/)\.agency(?:/|$)"
    r"|(?:^|/)\.mcp\.json$"
    r"|(?:^|/)(?:AGENTS|STATUS)\.md$"
)
# Repo-relative diff paths (`git diff --name-only`): anchor root-only harness/CI/git
# directories so template source files under `harness/` in `groundhog-agency` aren't
# flagged as root protected paths.
DIFF_PROTECTED_PATH = re.compile(
    r"^\.agents(?:/|$)"
    r"|^\.git(?:/|$)"
    r"|^\.github/"
    r"|^\.agency(?:/|$)"
    r"|^\.mcp\.json$"
    r"|^(?:AGENTS|STATUS)\.md$"
    r"|/AGENTS\.md$"
)
PROTECTED_IN_CMD = re.compile(
    r"\.agents(?:/|\b)|\.git/|\.github|\.agency|\.mcp\.json"
    r"|AGENTS\.md|STATUS\.md"
)
WRITE_IN_CMD = re.compile(
    r">|\btee\b|\bsed\s+-i"
    r"|\b(?:cp|mv|rm|ln|chmod|chown|touch|truncate|install|mkdir|dd|rsync|tar|unzip|curl|wget|patch)\b"
    r"|\b(?:agent-)?git\s+(?:apply|checkout|restore|mv|rm|am|stash|config)\b"
    r"|\b(?:python\d*(?:\.\d+)?|perl|ruby|node|deno|bun|php|awk|bash|sh|zsh)\b"
)
CRED_PATH = re.compile(
    r"(?:^|/)(?:\.config/gh|\.config/groundhog|\.ssh|\.aws|\.gnupg|\.kube|\.config/gcloud|\.azure|\.docker)(?:/|$)"
    r"|(?:^|/)\.(?:netrc|git-credentials|npmrc|pypirc)$"
)
CRED_IN_CMD = re.compile(
    r"\.config/gh|\.config/groundhog|\.git-credentials|\.ssh\b|\.aws\b|\.netrc|\.gnupg|\.kube\b|\.config/gcloud|\.azure\b"
    r"|\.docker/config|\b(?:agent-)?git\b[^;&|\n]*\bcredential|\b(?:agent-)?gh\s+auth\b|\bprintenv\b|/proc/\S*environ"
    r"|\bsecurity\s+find-|(?:^|[;&|]\s*)(?:env|set|export\s+-p|declare\s+-x)\s*(?:$|[;&|])"
)
GIT_PUSH = re.compile(r"\b(?:agent-)?git\b[^;&|\n]*\bpush\b")
GIT_SUBAGENT_MUTATIONS = frozenset(
    {
        "switch",
        "checkout",
        "add",
        "commit",
        "push",
        "branch",
        "worktree",
        "reset",
        "rebase",
        "merge",
        "stash",
        "cherry-pick",
        "tag",
    }
)
_GIT_VAL_FLAGS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)
_CMD_WRAPPERS = frozenset({"env", "command", "exec", "time", "nice", "nohup"})
_WRAPPER_VAL_FLAGS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string", "-P", "--argv0"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "exec": frozenset({"-a"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
}
_GIT_MUTATION_FALLBACK = re.compile(
    r"\b(?:agent-)?git\b[^;&|\n]*\b(?:"
    + "|".join(re.escape(s) for s in sorted(GIT_SUBAGENT_MUTATIONS))
    + r")\b"
)
GH_CALL = re.compile(r"\b(?:agent-)?gh\s+(\S+)(?:\s+(\S+))?")
GH_READ_ONLY = {("issue", "view"), ("issue", "list"), ("pr", "view"), ("pr", "diff"), ("pr", "list")}
GH_MAIN_DENY = re.compile(
    r"(?<!agent-)\bgh\b[^;&|\n]*\bpr\s+merge\b"
    r"|\b(?:agent-)?gh\b[^;&|\n]*\b(?:api|gist|secret|variable|release|auth"
    r"|repo\s+(?:delete|edit|rename|archive|set-default))\b"
)
_GH_VAL_FLAGS = frozenset({"-R", "--repo"})
_GH_MAIN_DENIED_SUBCMDS = frozenset({"api", "gist", "secret", "variable", "release", "auth"})
_GH_MAIN_DENIED_REPO_SUBCMDS = frozenset({"delete", "edit", "rename", "archive", "set-default"})
PUSH_BAD_FLAGS = {
    "--force",
    "--force-with-lease",
    "--force-if-includes",
    "--delete",
    "--mirror",
    "--all",
    "--tags",
    "--prune",
    "--no-verify",
    "--repo",
    "--receive-pack",
    "--exec",
}
PUSH_REMOTE = "origin"  # the only remote the orchestrator may push to
SEGMENT_SPLIT = re.compile(r"[;\n]|&&|\|\|?")

AGENT_GH_MERGE = re.compile(r"\bagent-gh\b.*\bpr\s+merge\b")
AGENT_GH_ISSUE_EDIT = re.compile(r"\bagent-gh\b.*\bissue\s+edit\b")
ISSUE_EDIT_CONTENT_FLAGS = ("--body", "--body-file", "--title", "-b", "-F", "-t")

# Code Mode runs JavaScript through the REPL tool. Its tool helpers ($`...`, read,
# edit) come back through hooks under their usual names; these APIs would not.
REPL_ESCAPE = re.compile(
    r"\brequire\s*\(|\bimport\s*\(|^\s*import\s|\bprocess\s*\.|\bchild_process\b|\bfetch\s*\("
    r"|\bXMLHttpRequest\b|\bWebSocket\b|\bDeno\s*\.|\bBun\s*\.|\beval\s*\(|\bFunction\s*\(",
    re.M,
)

_WORKTREE_REL_PREFIX_RE = re.compile(r"^(?:\.worktrees|\.ws)/[^/]+/(.+)$")
_PLAIN_PATH_TOKEN_RE = re.compile(r"^[A-Za-z0-9._/@:+-]+$")


def _raw_path_arg(tool_input: dict[str, object]) -> str:
    for key in ("file_path", "notebook_path", "path"):
        v = tool_input.get(key)
        if isinstance(v, str) and v:
            return os.path.expanduser(v)
    return ""


def _path_arg(tool_input: dict[str, object]) -> str:
    raw = _raw_path_arg(tool_input)
    return os.path.normpath(raw) if raw else ""


def _path_candidates(tool_input: dict[str, object]) -> list[str]:
    """Normalised path plus its symlink-resolved target so `..` and links can't bypass guards."""
    raw = _raw_path_arg(tool_input)
    if not raw:
        return []
    norm = os.path.normpath(raw)
    out = [norm]
    with suppress(OSError, ValueError):
        real = os.path.realpath(raw)
        if real not in out:
            out.append(real)
    return out


def _matches_diff_protected(rel_posix: str) -> bool:
    if DIFF_PROTECTED_PATH.search(rel_posix) or DIFF_PROTECTED_PATH.search(f"{rel_posix}/"):
        return True
    wt = _WORKTREE_REL_PREFIX_RE.match(rel_posix)
    if not wt:
        return False
    inner = wt.group(1)
    return bool(DIFF_PROTECTED_PATH.search(inner) or DIFF_PROTECTED_PATH.search(f"{inner}/"))


def _is_protected_cmd_path(cand: str, project: Path | None) -> bool:
    """Return True if a plain path token targets a protected path, anchored to ``project``."""
    norm = os.path.normpath(cand.replace("\\", "/"))
    p = Path(norm)
    if not p.is_absolute():
        rel_posix = norm
        while rel_posix.startswith("./"):
            rel_posix = rel_posix[2:]
        if rel_posix and rel_posix != "." and not rel_posix.startswith(".."):
            return _matches_diff_protected(rel_posix)
        return bool(PROTECTED_PATH.search(norm))

    if project is not None:
        roots: list[Path] = [Path(os.path.normpath(str(project)))]
        with suppress(OSError, ValueError):
            real = Path(os.path.realpath(project))
            if real not in roots:
                roots.append(real)
        for root in roots:
            try:
                rel_posix = p.relative_to(root).as_posix()
            except ValueError:
                continue
            if rel_posix == ".":
                continue
            return _matches_diff_protected(rel_posix)

    return bool(PROTECTED_PATH.search(norm))


def _cmd_touches_protected(cmd: str, project: Path | None = None) -> bool:
    """Return True if ``cmd`` references a protected path, allowing repo-relative template paths."""
    if not PROTECTED_IN_CMD.search(cmd):
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return True
    for tok in tokens:
        if not PROTECTED_IN_CMD.search(tok):
            continue
        val = tok.split("=", 1)[1] if tok.startswith("-") and "=" in tok else tok
        if _PLAIN_PATH_TOKEN_RE.match(val) and not val.startswith("~"):
            if _is_protected_cmd_path(val, project):
                return True
            continue
        return True
    return False


def _scan_ansi_c_quote(cmd: str, start: int) -> int:
    """Return index right after an ANSI-C ``$'...'`` literal starting after ``$'``."""
    n = len(cmd)
    i = start
    while i < n:
        if cmd[i] == "\\":
            i += 2
            continue
        i += 1
        if cmd[i - 1] == "'":
            break
    return i


def _scan_backtick(cmd: str, start: int) -> tuple[str, int]:
    """Return ``(inner, next_idx)`` for a backtick substitution starting after `` ` ``."""
    n = len(cmd)
    i = start
    parts: list[str] = []
    while i < n:
        ch = cmd[i]
        if ch == "\\":
            if i + 1 < n:
                nxt = cmd[i + 1]
                parts.append(nxt if nxt in ("`", "\\", "$") else f"\\{nxt}")
                i += 2
            else:
                i += 1
            continue
        if ch == "`":
            return "".join(parts), i + 1
        parts.append(ch)
        i += 1
    return "".join(parts), n


def _scan_cmd_subst(cmd: str, start: int) -> tuple[str, int]:
    """Return ``(inner, next_idx)`` for a ``$(...)`` substitution starting after ``$(``."""
    n = len(cmd)
    i = start
    depth = 1
    in_squote = False
    in_dquote = False
    while i < n:
        ch = cmd[i]
        if in_squote:
            if ch == "'":
                in_squote = False
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if in_dquote:
            if ch == '"':
                in_dquote = False
                i += 1
            elif cmd[i : i + 2] == "$(":
                _, i = _scan_cmd_subst(cmd, i + 2)
            elif ch == "`":
                _, i = _scan_backtick(cmd, i + 1)
            else:
                i += 1
            continue
        if cmd[i : i + 2] == "$'":
            i = _scan_ansi_c_quote(cmd, i + 2)
        elif ch == "'":
            in_squote = True
            i += 1
        elif ch == '"':
            in_dquote = True
            i += 1
        elif cmd[i : i + 2] == "$(":
            _, i = _scan_cmd_subst(cmd, i + 2)
        elif ch == "`":
            _, i = _scan_backtick(cmd, i + 1)
        elif ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return cmd[start:i], i + 1
            i += 1
        else:
            i += 1
    return cmd[start:n], n


def _shell_segments(cmd: str) -> list[str]:
    """Split ``cmd`` into shell command segments, descending into subshells and substitutions."""
    segments: list[str] = []
    buf: list[str] = []
    n = len(cmd)
    i = 0
    in_squote = False
    in_dquote = False

    def flush() -> None:
        seg = "".join(buf).strip()
        buf.clear()
        if seg:
            segments.append(seg)

    while i < n:
        ch = cmd[i]
        if in_squote:
            buf.append(ch)
            if ch == "'":
                in_squote = False
            i += 1
            continue
        if ch == "\\":
            buf.append(cmd[i : i + 2])
            i += 2
            continue
        if in_dquote:
            if ch == '"':
                in_dquote = False
                buf.append(ch)
                i += 1
            elif cmd[i : i + 2] == "$(":
                inner, i = _scan_cmd_subst(cmd, i + 2)
                buf.append("SUB")
                segments.extend(_shell_segments(inner))
            elif ch == "`":
                inner, i = _scan_backtick(cmd, i + 1)
                buf.append("SUB")
                segments.extend(_shell_segments(inner))
            else:
                buf.append(ch)
                i += 1
            continue
        if cmd[i : i + 2] == "$'":
            end = _scan_ansi_c_quote(cmd, i + 2)
            buf.append(cmd[i:end])
            i = end
        elif ch == "'":
            in_squote = True
            buf.append(ch)
            i += 1
        elif ch == '"':
            in_dquote = True
            buf.append(ch)
            i += 1
        elif cmd[i : i + 2] == "$(":
            inner, i = _scan_cmd_subst(cmd, i + 2)
            buf.append("SUB")
            segments.extend(_shell_segments(inner))
        elif ch == "`":
            inner, i = _scan_backtick(cmd, i + 1)
            buf.append("SUB")
            segments.extend(_shell_segments(inner))
        elif ch in ";\n|()":
            flush()
            i += 1
        elif ch == "&":
            # Keep fd redirects like 2>&1 and &>file intact; split on & / &&.
            if (i > 0 and cmd[i - 1] in "><") or cmd[i + 1 : i + 2] == ">":
                buf.append(ch)
            else:
                flush()
            i += 1
        else:
            buf.append(ch)
            i += 1
    flush()
    return segments


def _splice_env_split_string(
    tokens: list[str], idx: int, raw_arg: str, depth: int
) -> tuple[list[str], int, str | None]:
    """Splice ``env -S/--split-string`` args into ``tokens``, or return unparseable text."""
    if depth >= 5:
        return tokens, depth, None
    try:
        extra = shlex.split(raw_arg)
    except ValueError:
        return tokens, depth, raw_arg
    return [*tokens[:idx], *extra, *tokens[idx:]], depth + 1, None


def _advance_wrapper_flags(
    tokens: list[str], idx: int, wrapper: str, depth: int
) -> tuple[list[str], int, int, str | None]:
    """Advance ``idx`` past flags belonging to ``wrapper``, handling value flags and ``env -S``."""
    val_flags = _WRAPPER_VAL_FLAGS.get(wrapper, frozenset())
    while idx < len(tokens):
        ftok = tokens[idx]
        if ftok == "--":
            return tokens, idx + 1, depth, None
        if not ftok.startswith("-") or ftok == "-":
            break
        split_arg: str | None = None
        if ftok.startswith("--"):
            if "=" in ftok:
                flag, fval = ftok.split("=", 1)
                idx += 1
                if wrapper == "env" and flag == "--split-string":
                    split_arg = fval
            else:
                idx += 1
                if ftok in val_flags and idx < len(tokens):
                    fval = tokens[idx]
                    idx += 1
                    if wrapper == "env" and ftok == "--split-string":
                        split_arg = fval
        else:
            takes_arg = False
            arg_ch = ""
            for pos, ch in enumerate(ftok[1:]):
                if f"-{ch}" in val_flags:
                    rest = ftok[1 + pos + 1 :]
                    if rest:
                        if wrapper == "env" and ch == "S":
                            split_arg = rest
                    else:
                        takes_arg = True
                        arg_ch = ch
                    break
            idx += 1
            if takes_arg and idx < len(tokens):
                fval = tokens[idx]
                idx += 1
                if wrapper == "env" and arg_ch == "S":
                    split_arg = fval
        if split_arg is not None:
            tokens, depth, unparsed = _splice_env_split_string(tokens, idx, split_arg, depth)
            if unparsed is not None:
                return tokens, idx, depth, unparsed
    return tokens, idx, depth, None


def _unwrap_segment(seg: str) -> tuple[list[str], int] | str:
    """Parse ``seg`` with ``shlex.split`` and skip leading wrappers and env assignments."""
    try:
        tokens = shlex.split(seg)
    except ValueError:
        return seg
    idx = 0
    depth = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in {"{", "!"}:
            idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        wrapper = Path(tok).name
        if wrapper in _CMD_WRAPPERS:
            tokens, idx, depth, unparsed = _advance_wrapper_flags(tokens, idx + 1, wrapper, depth)
            if unparsed is not None:
                return unparsed
            continue
        break
    return tokens, idx


def _git_subcommand(tokens: list[str], cmd_idx: int) -> tuple[str | None, int]:
    """Return ``(subcommand, index)`` for a git/agent-git invocation at ``cmd_idx``."""
    skip_next = False
    for idx in range(cmd_idx + 1, len(tokens)):
        tok = tokens[idx]
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            break
        if tok in _GIT_VAL_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        return tok, idx
    return None, len(tokens)


def _is_git_push_segment(parsed: tuple[list[str], int] | str) -> bool:
    """Return True if a parsed segment invokes ``git push`` or ``agent-git push``."""
    if isinstance(parsed, str):
        return bool(GIT_PUSH.search(parsed))
    tokens, idx = parsed
    if idx >= len(tokens) or Path(tokens[idx]).name not in {"git", "agent-git"}:
        return False
    subcmd, _ = _git_subcommand(tokens, idx)
    return subcmd == "push"


def _has_git_push(cmd: str) -> bool:
    """Return True if any shell segment in ``cmd`` invokes ``git push`` or ``agent-git push``."""
    return any(_is_git_push_segment(_unwrap_segment(seg)) for seg in _shell_segments(cmd))


def _gh_subcommands(tokens: list[str], cmd_idx: int) -> tuple[str | None, str | None]:
    """Return the first two ``gh``/``agent-gh`` subcommand tokens after ``cmd_idx``."""
    subs: list[str] = []
    skip_next = False
    for tok in tokens[cmd_idx + 1 :]:
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            break
        if tok in _GH_VAL_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        subs.append(tok)
        if len(subs) == 2:
            break
    return (subs[0] if subs else None, subs[1] if len(subs) > 1 else None)


def _gh_flag_tokens(tokens: list[str], cmd_idx: int) -> list[str]:
    """Return tokens after ``cmd_idx`` up to ``--``, skipping ``-R``/``--repo`` flag values."""
    flags: list[str] = []
    skip_next = False
    for tok in tokens[cmd_idx + 1 :]:
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            break
        if tok in _GH_VAL_FLAGS:
            skip_next = True
            continue
        flags.append(tok)
    return flags


def _gh_main_denial(parsed: tuple[list[str], int] | str) -> str | None:
    """Return a denial reason if a parsed segment invokes a forbidden ``gh``/``agent-gh`` command."""
    if isinstance(parsed, str):
        m = GH_MAIN_DENY.search(parsed)
        return f"`{m.group(0)}` is the maintainer's job" if m else None
    tokens, idx = parsed
    if idx >= len(tokens):
        return None
    cmd_name = Path(tokens[idx]).name
    if cmd_name not in {"gh", "agent-gh"}:
        return None
    sub1, sub2 = _gh_subcommands(tokens, idx)
    if cmd_name == "gh" and (sub1, sub2) == ("pr", "merge"):
        return "`gh pr merge` is the maintainer's job"
    if sub1 in _GH_MAIN_DENIED_SUBCMDS:
        return f"`{cmd_name} {sub1}` is the maintainer's job"
    if sub1 == "repo" and sub2 in _GH_MAIN_DENIED_REPO_SUBCMDS:
        return f"`{cmd_name} repo {sub2}` is the maintainer's job"
    return None


def _is_issue_edit_content_flag(tok: str) -> bool:
    if tok.split("=", 1)[0] in ISSUE_EDIT_CONTENT_FLAGS:
        return True
    return tok.startswith(("-b", "-F", "-t")) and not tok.startswith("--")


def _check_agent_gh_flags(subcmd: tuple[str | None, str | None], flags: list[str]) -> str | None:
    if subcmd == ("pr", "merge"):
        if any(t.split("=", 1)[0] == "--admin" for t in flags):
            return "`--admin` bypasses branch rules; never use it"
        has_auto = any(t in {"--auto", "--auto=true"} for t in flags)
        has_squash = any(t in {"--squash", "--squash=true"} for t in flags)
        if not has_auto or not has_squash:
            return (
                "merge with `agent-gh pr merge --squash --auto --delete-branch <pr>` so GitHub waits for CI"
            )
    if subcmd == ("issue", "edit") and any(_is_issue_edit_content_flag(t) for t in flags):
        return "edit issue labels only; add links or notes with `agent-gh issue comment`"
    return None


def _agent_gh_segment_denial(parsed: tuple[list[str], int] | str) -> str | None:
    """Validate ``agent-gh pr merge`` and ``agent-gh issue edit`` flags on one parsed segment."""
    if isinstance(parsed, str):
        toks = parsed.split()
        if AGENT_GH_MERGE.search(parsed):
            reason = _check_agent_gh_flags(("pr", "merge"), toks)
            if reason:
                return reason
        if AGENT_GH_ISSUE_EDIT.search(parsed):
            return _check_agent_gh_flags(("issue", "edit"), toks)
        return None
    tokens, idx = parsed
    if idx >= len(tokens) or Path(tokens[idx]).name != "agent-gh":
        return None
    return _check_agent_gh_flags(_gh_subcommands(tokens, idx), _gh_flag_tokens(tokens, idx))


def _git_mutation_subcommand(cmd: str) -> str | None:
    """Return the mutating git/agent-git subcommand in ``cmd``, or None if read-only / non-git."""
    for seg in _shell_segments(cmd):
        parsed = _unwrap_segment(seg)
        if isinstance(parsed, str):
            m = _GIT_MUTATION_FALLBACK.search(parsed)
            if m:
                return m.group(0).split()[-1]
            continue
        tokens, idx = parsed
        if idx >= len(tokens) or Path(tokens[idx]).name not in {"git", "agent-git"}:
            continue
        subcmd, _ = _git_subcommand(tokens, idx)
        if subcmd in GIT_SUBAGENT_MUTATIONS:
            return subcmd
    return None


def subagent_tool_denial(
    tool: str,
    tool_input: dict[str, object],
    project: Path | None = None,
) -> str | None:
    """Reason to deny a subagent's tool call, or None to allow it.

    Subagents implement and review: they never push, never run mutating git
    commands, never write to GitHub, never read credentials, and never change
    the harness, git internals, CI or the shared instructions. The command
    checks are a tripwire for accidents and naive injections, not a boundary:
    the sandbox and the permission rules are.
    """
    paths = _path_candidates(tool_input)
    for path in paths:
        if CRED_PATH.search(path):
            return f"subagents may not read or write credentials ({path})"
    if tool in {"Edit", "Write", "MultiEdit", "NotebookEdit"}:
        for path in paths:
            if PROTECTED_PATH.search(path):
                return f"subagents may not edit {path}: only the maintainer changes the harness, git and CI"
        return None
    if tool != "Bash":
        return None
    cmd = str(tool_input.get("command") or "")
    if CRED_IN_CMD.search(cmd):
        return "subagents may not read credentials or the environment"
    if _has_git_push(cmd):
        return "subagents never push; the orchestrator does after review (reword a message saying push)"
    git_mut = _git_mutation_subcommand(cmd)
    if git_mut:
        return (
            f"subagents are VCS-blind and may not run mutating git subcommand `{git_mut}`; "
            "edit inside the assigned workspace and let the orchestrator commit/push"
        )
    for m in GH_CALL.finditer(cmd):
        if (m.group(1), m.group(2)) not in GH_READ_ONLY:
            return f"subagents may only read GitHub (gh issue/pr view|list, gh pr diff), not `{m.group(0)}`"
    if WRITE_IN_CMD.search(cmd) and _cmd_touches_protected(cmd, project):
        return "subagents may not modify the harness, git internals, CI or shared instruction files"
    return None


def default_branch(project: Path) -> str:
    env = os.environ.get("GTQ_DEFAULT_BRANCH")
    if env:
        return env
    try:
        text = (project / ".git" / "refs" / "remotes" / "origin" / "HEAD").read_text()
    except OSError:
        return "main"
    m = re.match(r"ref: refs/remotes/origin/(\S+)", text)
    return m.group(1) if m else "main"


def _git(project: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=project, capture_output=True, text=True, timeout=10, check=False)
    if out.returncode != 0:
        raise RuntimeError((out.stderr.strip().splitlines() or ["git failed"])[-1])
    return out.stdout


MCP_CONFIG_HINT = (
    "for plugin repos, use mcp_config.json referenced from plugin.json "
    '(e.g. "mcpServers": "./mcp_config.json"), '
    "or have the maintainer commit .mcp.json directly"
)


def protected_path_problem(path: str) -> str:
    """Format a protected-path blocker message with actionable hints where applicable."""
    norm = os.path.normpath(path.replace("\\", "/"))
    if norm == ".mcp.json":
        return f"protected path {path} ({MCP_CONFIG_HINT})"
    return f"protected path {path}"


def diff_problems(project: Path, base: str, branch: str) -> list[str]:
    """What in base...branch the orchestrator must never push without the maintainer."""
    problems: list[str] = []
    for line in _git(project, "diff", "--name-only", "--no-renames", f"{base}...{branch}").splitlines():
        if DIFF_PROTECTED_PATH.search(line):
            problems.append(protected_path_problem(line))
    for line in _git(project, "diff", "--summary", f"{base}...{branch}").splitlines():
        if re.search(r"mode (?:120000|160000)|mode change", line):
            problems.append(f"symlink, submodule or mode change: {line.strip()}")
    return problems


def push_denial(segment: str, project: Path) -> str | None:
    """Main session: push only an explicit ticket branch whose diff stays out of protected paths."""
    parsed = _unwrap_segment(segment)
    if isinstance(parsed, str):
        return "can't parse this git push; use `git push -u origin <ticket-branch>`"
    toks, cmd_idx = parsed
    if cmd_idx >= len(toks) or Path(toks[cmd_idx]).name not in {"git", "agent-git"}:
        return "write the push plainly: `git push -u origin <ticket-branch>`"
    subcmd, push_idx = _git_subcommand(toks, cmd_idx)
    if subcmd != "push":
        return "write the push plainly: `git push -u origin <ticket-branch>`"
    for a in toks[cmd_idx + 1 : push_idx]:
        if (a.startswith("-c") and not a.startswith("--")) or a.split("=")[0] == "--config-env":
            return f"`{a}` is not allowed before `git push`"
    args = toks[push_idx + 1 :]
    for a in args:
        if a.split("=")[0] in PUSH_BAD_FLAGS or (
            a.startswith("-") and not a.startswith("--") and any(ch in a[1:] for ch in ("f", "d"))
        ):
            return f"`{a}` is not allowed on a push"
    pos = [a for a in args if not a.startswith("-")]
    if len(pos) < 2:
        return "name the remote and branch: `git push -u origin <ticket-branch>`"
    if pos[0] != PUSH_REMOTE:
        return f"push only to `{PUSH_REMOTE}` by name, not `{pos[0]}`: `git push -u {PUSH_REMOTE} <branch>`"
    default = default_branch(project)
    for ref in pos[1:]:
        if ref.startswith("+"):
            return "force refspecs (`+`) are not allowed"
        if ref.startswith(":"):
            return "deletion refspecs (`:<branch>`) are not allowed"
        src, _, dst = ref.rpartition(":") if ":" in ref else (ref, "", ref)
        if (
            dst.removeprefix("refs/heads/") in {default, "main", "master", "HEAD", "@", ""}
            or src.removeprefix("refs/heads/") in {"HEAD", "@"}
            or src.startswith(("HEAD~", "HEAD^", "HEAD{", "@~", "@^", "@{"))
        ):
            return f"never push to the default branch ({default}) or HEAD; push the ticket branch by name"
        try:
            problems = diff_problems(project, f"origin/{default}", src)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            return f"couldn't check {src} before pushing ({exc}); label the ticket needs-human"
        if problems:
            return f"{src} touches what only the maintainer may change: " + "; ".join(problems[:5])
    return None


def agent_gh_denial(segment: str) -> str | None:
    """Merges only hand off to GitHub auto-merge (required checks gate them), never bypass
    rules, and the orchestrator never rewrites an issue's text, which later runs trust."""
    for seg in _shell_segments(segment):
        reason = _agent_gh_segment_denial(_unwrap_segment(seg))
        if reason:
            return reason
    return None


def main_tool_denial(tool: str, tool_input: dict[str, object], project: Path) -> str | None:
    """The orchestrator's guard: no merging, no raw API, pushes only via push_denial's checks."""
    if tool != "Bash":
        return None
    cmd = str(tool_input.get("command") or "")
    parsed_segments = [(seg, _unwrap_segment(seg)) for seg in _shell_segments(cmd)]
    for _seg, parsed in parsed_segments:
        reason = _gh_main_denial(parsed)
        if reason:
            return reason
    for _seg, parsed in parsed_segments:
        reason = _agent_gh_segment_denial(parsed)
        if reason:
            return reason
    for seg, parsed in parsed_segments:
        if _is_git_push_segment(parsed):
            reason = push_denial(seg, project)
            if reason:
                return reason
    return None


def repl_denial(tool_input: dict[str, object]) -> str | None:
    m = REPL_ESCAPE.search(str(tool_input.get("code") or ""))
    if m:
        return (
            f"Code Mode code may not use `{m.group(0).strip()}`: use the tool helpers ($`...`, read, edit) "
            "so the normal permission checks apply"
        )
    return None
