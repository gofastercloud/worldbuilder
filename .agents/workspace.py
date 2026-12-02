#!/usr/bin/env python3
"""Stdlib-only Copy-on-Write (CoW) workspace engine for groundhog-agency.

Materialises git-free per-ticket workspaces under `<project>/.ws/t-<N>` using
platform CoW clones (`cp -c -R` on macOS APFS, `cp --reflink=auto -R` on Linux)
with a stdlib fallback, records base metadata in `.ws-meta.json`, computes
deterministic unified diffs and structured changesets against the recorded base
commit without mutating the main repo checkout, and cleans workspaces safely.

Stdlib only (Python 3.9+).
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WS_DIRNAME = ".ws"
META_FILENAME = ".ws-meta.json"
EXCLUDED_NAMES = frozenset({".git", ".ws", ".worktrees", ".agency"})
_TICKET_DIR_RE = re.compile(r"^t-(\d+)$")


def _write_atomic(dst: Path, data: bytes) -> None:
    """Write via a temp file and rename so partial writes never appear."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dst)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _git_text(project: Path, args: Sequence[str], *, timeout: int = 30) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "git command failed").strip().splitlines()
        msg = detail[-1] if detail else "git command failed"
        raise RuntimeError(f"git {' '.join(args[:2])}: {msg}")
    return proc.stdout


def _git_bytes(
    project: Path,
    args: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    timeout: int = 60,
    allow_exit_codes: tuple[int, ...] = (0,),
) -> bytes:
    proc = subprocess.run(
        ["git", *args],
        cwd=project,
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode not in allow_exit_codes:
        err = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        msg = err[-1] if err else "git command failed"
        raise RuntimeError(f"git {' '.join(args[:2])}: {msg}")
    return proc.stdout


def _validate_ticket(ticket: int) -> int:
    if not isinstance(ticket, int) or isinstance(ticket, bool) or ticket <= 0:
        raise ValueError(f"invalid ticket number: {ticket!r}")
    return ticket


def workspace_path(project: Path, ticket: int) -> Path:
    """Return the canonical `<project>/.ws/t-<N>` path for a ticket."""
    t = _validate_ticket(ticket)
    return project.resolve() / WS_DIRNAME / f"t-{t}"


def validate_ws_path(project: Path, candidate: Path) -> Path:
    """Ensure `candidate` is strictly inside `<project>/.ws/` and not a symlink."""
    project_root = project.resolve()
    ws_root_raw = project_root / WS_DIRNAME
    if ws_root_raw.is_symlink():
        raise ValueError(f"refusing symlinked workspace root: {ws_root_raw}")
    ws_root = ws_root_raw.resolve()

    cand_abs = candidate if candidate.is_absolute() else (project_root / candidate)
    # Check symlink on candidate itself and any existing parent beneath ws_root
    if cand_abs.is_symlink():
        raise ValueError(f"refusing symlinked workspace path: {candidate}")
    probe = cand_abs
    while probe != probe.parent:
        if probe in (ws_root_raw, ws_root):
            break
        if probe.is_symlink():
            raise ValueError(f"refusing symlinked workspace ancestor: {probe}")
        probe = probe.parent

    resolved = cand_abs.resolve()
    try:
        rel = resolved.relative_to(ws_root)
    except ValueError as exc:
        raise ValueError(f"refusing path outside {ws_root}: {candidate}") from exc

    if rel == Path(".") or not rel.parts:
        raise ValueError(f"refusing workspace root itself outside child scope: {candidate}")
    return resolved


def _clear_dir_contents(directory: Path) -> None:
    if not directory.is_dir():
        return
    for item in directory.iterdir():
        if item.is_symlink() or item.is_file():
            item.unlink()
        elif item.is_dir():
            shutil.rmtree(item)


def _stdlib_copy_entries(entries: Sequence[Path], ws_dir: Path) -> None:
    for src in entries:
        dst = ws_dir / src.name
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
        elif src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)


def _copy_workspace_tree(project: Path, ws_dir: Path) -> str:
    """Copy top-level entries from `project` into `ws_dir` excluding internal dirs."""
    ws_dir.mkdir(parents=True, exist_ok=True)
    entries = sorted(
        (entry for entry in project.iterdir() if entry.name not in EXCLUDED_NAMES),
        key=lambda p: p.name,
    )
    if not entries:
        return "stdlib"

    cow_cmd: list[str] | None = None
    cow_mode = "stdlib"
    if sys.platform == "darwin":
        cow_cmd = ["cp", "-c", "-R", "--", *[str(e) for e in entries], str(ws_dir)]
        cow_mode = "cow-apfs"
    elif sys.platform.startswith("linux"):
        cow_cmd = ["cp", "--reflink=auto", "-R", "--", *[str(e) for e in entries], str(ws_dir)]
        cow_mode = "cow-reflink"

    if cow_cmd is not None:
        try:
            proc = subprocess.run(cow_cmd, capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                return cow_mode
        except OSError:
            pass
        _clear_dir_contents(ws_dir)

    _stdlib_copy_entries(entries, ws_dir)
    return "stdlib"


def read_meta(ws_dir: Path) -> dict[str, Any]:
    """Read and validate `.ws-meta.json` from a workspace directory."""
    meta_path = ws_dir / META_FILENAME
    if not meta_path.is_file():
        raise ValueError(f"missing workspace metadata: {meta_path}")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid workspace metadata in {meta_path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("base_commit"), str):
        raise ValueError(f"workspace metadata missing base_commit: {meta_path}")
    return data


def _clear_obstructing_parents(ws_dir: Path, dst: Path) -> None:
    """Remove any file or symlink occupying an ancestor directory of `dst` inside `ws_dir`."""
    cur = ws_dir
    for part in dst.relative_to(ws_dir).parts[:-1]:
        cur = cur / part
        if cur.is_symlink() or cur.is_file():
            cur.unlink()


def _is_safe_ws_rel(rel: str) -> bool:
    """Return True when `rel` is a safe relative path inside a workspace."""
    rel_path = Path(rel)
    return bool(
        rel_path.parts
        and not rel_path.is_absolute()
        and ".." not in rel_path.parts
        and rel_path.parts[0] not in EXCLUDED_NAMES
    )


def _overlay_base_commit(project: Path, ws_dir: Path, base_commit: str) -> None:
    """Ensure tracked files in `ws_dir` match `base_commit` without mutating `project`."""
    raw = _git_bytes(
        project,
        ["diff", "--raw", "-z", "--no-renames", "--no-abbrev", base_commit],
    )
    untracked_raw = _git_bytes(
        project,
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    if not raw and not untracked_raw:
        return

    to_remove: list[str] = []
    seen_remove: set[str] = set()
    to_restore: list[tuple[str, str, str]] = []
    restore_paths: set[str] = set()

    if raw:
        tokens = raw.split(b"\x00")
        idx = 0
        while idx + 1 < len(tokens):
            header_bytes = tokens[idx]
            if not header_bytes:
                idx += 1
                continue
            path_bytes = tokens[idx + 1]
            idx += 2
            header = header_bytes.decode("ascii", errors="replace").lstrip(":")
            parts = header.split(" ")
            if len(parts) < 5 or not path_bytes:
                continue
            src_mode, dst_mode, src_oid = parts[0], parts[1], parts[2]
            if src_mode == "160000" or dst_mode == "160000":
                continue
            rel = path_bytes.decode("utf-8", errors="surrogateescape")
            if not _is_safe_ws_rel(rel):
                continue
            if src_mode == "000000" or set(src_oid) == {"0"}:
                if rel not in seen_remove:
                    seen_remove.add(rel)
                    to_remove.append(rel)
            else:
                to_restore.append((rel, src_mode, src_oid))
                restore_paths.add(rel)

    if untracked_raw:
        for path_bytes in untracked_raw.split(b"\x00"):
            if not path_bytes:
                continue
            rel = path_bytes.decode("utf-8", errors="surrogateescape").rstrip("/")
            if not rel or not _is_safe_ws_rel(rel):
                continue
            if rel not in restore_paths and rel not in seen_remove:
                seen_remove.add(rel)
                to_remove.append(rel)

    for rel in to_remove:
        dst = ws_dir / rel
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        parent = dst.parent
        while parent != ws_dir and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    if not to_restore:
        return

    blobs = _read_git_blobs(project, (oid for _, _, oid in to_restore))
    for rel, mode, oid in to_restore:
        dst = ws_dir / rel
        _clear_obstructing_parents(ws_dir, dst)
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        data = blobs[oid]
        if mode == "120000":
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.unlink(missing_ok=True)
            os.symlink(os.fsdecode(data), dst)
        else:
            _write_atomic(dst, data)
            os.chmod(dst, 0o755 if mode == "100755" else 0o644)


def create_workspace(
    project: Path,
    ticket: int,
    *,
    base: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Create a git-free CoW workspace at `<project>/.ws/t-<ticket>`."""
    project_root = project.resolve()
    t = _validate_ticket(ticket)
    ref = base or "HEAD"
    base_commit = _git_text(project_root, ["rev-parse", "--verify", ref]).strip()
    base_branch = base or _git_text(project_root, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()

    ws_dir = validate_ws_path(project_root, project_root / WS_DIRNAME / f"t-{t}")
    if ws_dir.exists() or ws_dir.is_symlink():
        if force:
            clean_workspace(project_root, ws_dir)
        else:
            raise ValueError(f"workspace already exists: {ws_dir}")

    copy_mode = _copy_workspace_tree(project_root, ws_dir)
    _overlay_base_commit(project_root, ws_dir, base_commit)
    created_at = datetime.now(timezone.utc).isoformat()
    meta: dict[str, Any] = {
        "ticket": t,
        "base_commit": base_commit,
        "base_branch": base_branch,
        "created_at": created_at,
        "copy_mode": copy_mode,
    }
    _write_atomic(ws_dir / META_FILENAME, (json.dumps(meta, indent=2) + "\n").encode("utf-8"))
    return {
        "ticket": t,
        "ws_dir": str(ws_dir),
        "base_commit": base_commit,
        "base_branch": base_branch,
        "created_at": created_at,
        "copy_mode": copy_mode,
    }


def _read_base_tree(project: Path, base_commit: str) -> tuple[dict[str, tuple[str, str]], set[str]]:
    """Return `(files, tracked_dirs)` for `base_commit` without touching the working tree."""
    raw = _git_bytes(project, ["ls-tree", "-r", "-z", base_commit])
    files: dict[str, tuple[str, str]] = {}
    tracked_dirs: set[str] = set()
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        header, _, path_bytes = entry.partition(b"\t")
        if not path_bytes:
            continue
        parts = header.decode("ascii").split(" ")
        if len(parts) < 3:
            continue
        mode, obj_type, oid = parts[0], parts[1], parts[2]
        if obj_type != "blob" or mode == "160000":
            continue
        rel = path_bytes.decode("utf-8", errors="surrogateescape")
        files[rel] = (mode, oid)
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        while parent:
            tracked_dirs.add(parent)
            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
    return files, tracked_dirs


def _read_git_blobs(project: Path, oids: Iterable[str]) -> dict[str, bytes]:
    """Fetch git blob contents in one batch call without mutating the repo."""
    unique_oids = sorted(set(oids))
    if not unique_oids:
        return {}
    payload = ("\n".join(unique_oids) + "\n").encode("ascii")
    raw = _git_bytes(project, ["cat-file", "--batch"], input_bytes=payload)
    blobs: dict[str, bytes] = {}
    pos = 0
    total = len(raw)
    for expected_oid in unique_oids:
        nl = raw.find(b"\n", pos)
        if nl == -1:
            raise RuntimeError(f"unexpected EOF reading git blob {expected_oid}")
        header = raw[pos:nl].decode("ascii", errors="replace")
        pos = nl + 1
        parts = header.split(" ")
        if len(parts) < 3 or parts[1] == "missing":
            raise RuntimeError(f"missing git blob {expected_oid}")
        size = int(parts[2])
        end = pos + size
        if end > total:
            raise RuntimeError(f"truncated git blob {expected_oid}")
        blobs[parts[0]] = raw[pos:end]
        pos = end + 1  # trailing newline after blob payload
    return blobs


def _git_ignored_paths(project: Path, rel_paths: Sequence[str]) -> set[str]:
    """Return subset of `rel_paths` ignored by git rules in `project`."""
    if not rel_paths:
        return set()
    stdin_bytes = b"\x00".join(p.encode("utf-8", errors="surrogateescape") for p in rel_paths) + b"\x00"
    # git check-ignore exits 0 when matches found, 1 when none ignored
    raw = _git_bytes(
        project,
        ["check-ignore", "--stdin", "-z"],
        input_bytes=stdin_bytes,
        allow_exit_codes=(0, 1),
    )
    ignored: set[str] = set()
    for item in raw.split(b"\x00"):
        if item:
            ignored.add(item.decode("utf-8", errors="surrogateescape").rstrip("/"))
    return ignored


def _scan_workspace(
    project: Path,
    ws_dir: Path,
    base_files: dict[str, tuple[str, str]],
    tracked_dirs: set[str],
) -> dict[str, tuple[str, bytes]]:
    """Walk `ws_dir` deterministically, skipping internal/metadata and gitignored paths."""
    found: dict[str, tuple[str, bytes]] = {}
    ws_root_str = str(ws_dir)

    for dirpath, dirnames, filenames in os.walk(ws_root_str, topdown=True, followlinks=False):
        rel_dir = os.path.relpath(dirpath, ws_root_str)
        is_root = rel_dir == "."
        prefix = "" if is_root else rel_dir.replace(os.sep, "/")

        # Handle excluded top-level dirs and symlinked dirs (treat symlinked dirs as files)
        kept_dirs: list[str] = []
        candidate_untracked_dirs: list[tuple[str, str]] = []
        for d in sorted(dirnames):
            if is_root and d in EXCLUDED_NAMES:
                continue
            full_d = os.path.join(dirpath, d)
            rel_d = f"{prefix}/{d}" if prefix else d
            if os.path.islink(full_d):
                target = os.fsencode(os.readlink(full_d))
                found[rel_d] = ("120000", target)
                continue
            if rel_d in tracked_dirs:
                kept_dirs.append(d)
            else:
                candidate_untracked_dirs.append((d, rel_d))

        if candidate_untracked_dirs:
            ignored_dirs = _git_ignored_paths(project, [f"{r}/" for _, r in candidate_untracked_dirs])
            for d, rel_d in candidate_untracked_dirs:
                if rel_d not in ignored_dirs:
                    kept_dirs.append(d)

        dirnames[:] = kept_dirs

        for f in sorted(filenames):
            if is_root and (f == META_FILENAME or f in EXCLUDED_NAMES):
                continue
            full_f = os.path.join(dirpath, f)
            rel_f = f"{prefix}/{f}" if prefix else f
            st = os.lstat(full_f)
            if stat.S_ISLNK(st.st_mode):
                found[rel_f] = ("120000", os.fsencode(os.readlink(full_f)))
            elif stat.S_ISREG(st.st_mode):
                mode = "100755" if (st.st_mode & 0o111) else "100644"
                found[rel_f] = (mode, Path(full_f).read_bytes())

    untracked = sorted(p for p in found if p not in base_files)
    if untracked:
        ignored_files = _git_ignored_paths(project, untracked)
        for p in ignored_files:
            found.pop(p, None)

    return found


def _is_binary(data: bytes) -> bool:
    if b"\x00" in data[:8000]:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _format_text_hunks(rel: str, old_bytes: bytes | None, new_bytes: bytes | None) -> list[str]:
    old_lines = old_bytes.decode("utf-8").splitlines(keepends=True) if old_bytes is not None else []
    new_lines = new_bytes.decode("utf-8").splitlines(keepends=True) if new_bytes is not None else []
    fromfile = "/dev/null" if old_bytes is None else f"a/{rel}"
    tofile = "/dev/null" if new_bytes is None else f"b/{rel}"
    diff_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile))
    normalised: list[str] = []
    for line in diff_lines:
        if not line.endswith("\n"):
            normalised.append(line + "\n")
            normalised.append("\\ No newline at end of file\n")
        else:
            normalised.append(line)
    return normalised


def diff_workspace(project: Path, ws_dir: Path) -> dict[str, Any]:
    """Compute a deterministic unified diff and structured changeset against base_commit."""
    project_root = project.resolve()
    ws_path = ws_dir.resolve()
    if not ws_path.is_dir():
        raise ValueError(f"workspace directory does not exist: {ws_dir}")

    meta = read_meta(ws_path)
    base_commit = str(meta["base_commit"])
    base_files, tracked_dirs = _read_base_tree(project_root, base_commit)
    ws_files = _scan_workspace(project_root, ws_path, base_files, tracked_dirs)
    blobs = _read_git_blobs(project_root, (oid for _, oid in base_files.values()))

    additions: list[str] = []
    modifications: list[str] = []
    deletions: list[str] = []
    binary_paths: list[str] = []
    symlinks: list[str] = []
    mode_changes: list[dict[str, str]] = []
    changed_files: list[str] = []
    diff_chunks: list[str] = []

    for rel in sorted(set(base_files) | set(ws_files)):
        in_base = rel in base_files
        in_ws = rel in ws_files

        if not in_base and in_ws:
            ws_mode, ws_bytes = ws_files[rel]
            additions.append(rel)
            changed_files.append(rel)
            header = [f"diff --git a/{rel} b/{rel}\n", f"new file mode {ws_mode}\n"]
            if ws_mode == "120000":
                symlinks.append(rel)
                header.extend(_format_text_hunks(rel, None, ws_bytes))
            elif _is_binary(ws_bytes):
                binary_paths.append(rel)
                header.append(f"Binary files /dev/null and b/{rel} differ\n")
            else:
                header.extend(_format_text_hunks(rel, None, ws_bytes))
            diff_chunks.append("".join(header))
            continue

        if in_base and not in_ws:
            base_mode, base_oid = base_files[rel]
            base_bytes = blobs[base_oid]
            deletions.append(rel)
            changed_files.append(rel)
            header = [f"diff --git a/{rel} b/{rel}\n", f"deleted file mode {base_mode}\n"]
            if base_mode == "120000":
                symlinks.append(rel)
                header.extend(_format_text_hunks(rel, base_bytes, None))
            elif _is_binary(base_bytes):
                binary_paths.append(rel)
                header.append(f"Binary files a/{rel} and /dev/null differ\n")
            else:
                header.extend(_format_text_hunks(rel, base_bytes, None))
            diff_chunks.append("".join(header))
            continue

        base_mode, base_oid = base_files[rel]
        base_bytes = blobs[base_oid]
        ws_mode, ws_bytes = ws_files[rel]
        if base_mode == ws_mode and base_bytes == ws_bytes:
            continue

        modifications.append(rel)
        changed_files.append(rel)
        header = [f"diff --git a/{rel} b/{rel}\n"]
        if base_mode != ws_mode:
            mode_changes.append({"path": rel, "old_mode": base_mode, "new_mode": ws_mode})
            header.append(f"old mode {base_mode}\n")
            header.append(f"new mode {ws_mode}\n")

        if base_mode == "120000" or ws_mode == "120000":
            symlinks.append(rel)
            if base_bytes != ws_bytes:
                header.extend(_format_text_hunks(rel, base_bytes, ws_bytes))
        elif _is_binary(base_bytes) or _is_binary(ws_bytes):
            binary_paths.append(rel)
            if base_bytes != ws_bytes:
                header.append(f"Binary files a/{rel} and b/{rel} differ\n")
        elif base_bytes != ws_bytes:
            header.extend(_format_text_hunks(rel, base_bytes, ws_bytes))

        diff_chunks.append("".join(header))

    return {
        "ticket": meta.get("ticket"),
        "base_commit": base_commit,
        "base_branch": meta.get("base_branch", ""),
        "ws_dir": str(ws_path),
        "unified_diff": "".join(diff_chunks),
        "additions": additions,
        "modifications": modifications,
        "deletions": deletions,
        "binary_paths": binary_paths,
        "symlinks": symlinks,
        "mode_changes": mode_changes,
        "changed_files": changed_files,
    }


def status_workspace(project: Path, ticket: int | None = None) -> dict[str, Any]:
    """Return status for one ticket workspace or all workspaces under `<project>/.ws/`."""
    project_root = project.resolve()
    if ticket is not None:
        t = _validate_ticket(ticket)
        ws_dir = validate_ws_path(project_root, project_root / WS_DIRNAME / f"t-{t}")
        if not ws_dir.exists():
            return {
                "ticket": t,
                "ws_dir": str(ws_dir),
                "exists": False,
                "dirty": False,
                "changed_files": [],
            }
        meta = read_meta(ws_dir)
        diff = diff_workspace(project_root, ws_dir)
        return {
            "ticket": t,
            "ws_dir": str(ws_dir),
            "exists": True,
            "base_commit": meta.get("base_commit", ""),
            "base_branch": meta.get("base_branch", ""),
            "created_at": meta.get("created_at", ""),
            "copy_mode": meta.get("copy_mode", ""),
            "dirty": bool(diff["changed_files"]),
            "changed_files": diff["changed_files"],
            "additions": diff["additions"],
            "modifications": diff["modifications"],
            "deletions": diff["deletions"],
            "binary_paths": diff["binary_paths"],
            "symlinks": diff["symlinks"],
            "mode_changes": diff["mode_changes"],
        }

    ws_root = project_root / WS_DIRNAME
    items: list[dict[str, Any]] = []
    if ws_root.is_dir() and not ws_root.is_symlink():
        entries: list[tuple[int, Path]] = []
        for child in ws_root.iterdir():
            m = _TICKET_DIR_RE.fullmatch(child.name)
            if m and child.is_dir() and not child.is_symlink():
                entries.append((int(m.group(1)), child))
        for t_num, _ in sorted(entries):
            items.append(status_workspace(project_root, t_num))
    return {"workspaces": items}


def clean_workspace(project: Path, target: Path | int) -> dict[str, Any]:
    """Safely remove a workspace directory inside `<project>/.ws/`."""
    project_root = project.resolve()
    candidate = workspace_path(project_root, target) if isinstance(target, int) else target
    safe_path = validate_ws_path(project_root, candidate)
    if not safe_path.exists():
        return {"cleaned": False, "ws_dir": str(safe_path)}
    if safe_path.is_dir():
        shutil.rmtree(safe_path)
    else:
        safe_path.unlink()
    return {"cleaned": True, "ws_dir": str(safe_path)}
