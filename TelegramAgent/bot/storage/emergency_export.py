"""Emergency vault mirroring — safety net independent of the rclone sync chain.

Rationale (v1.12, learned from the Sep-2026 outage):
  - Notes are written to /data/vault (a host bind-mount). If that mount is
    misconfigured (wrong host dir) or the rclone↔Drive link breaks, notes
    accumulate in a place Google Drive never sees — while the bot reports OK.
  - This module keeps an always-current SECOND copy of every note under the
    persistent ``agent-data`` Docker volume (/app/data/emergency_export/),
    which survives rebuilds and is totally outside the rclone/mount chain.
  - /export forces a full mirror on demand; /vaultsync reports mount health
    and can suggest the exact host commands to realign the chain.

Security: no secrets are ever involved here (only vault notes + attachments).
The implementation below reuses the same path sanitization rules as
vault_writer so a malicious filename can never escape the export dir.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

# Only safe folder/filename characters; blocks path traversal (../, etc.).
_SAFE_CHARS = re.compile(r"[^A-Za-z0-9 _\-.]+")
_TRAVERSAL = re.compile(r"(\.\.|[/\\])")

# Dirs inside the vault that must NEVER be mirrored (obsidian/git internals).
_EXCLUDED_DIRS = frozenset({".obsidian", ".git", ".trash"})

# Dirs whose presence inside the vault signals a sync/security hazard.
HAZARDOUS_VAULT_DIRS = frozenset({"_Backups", "_backups", "backup", "secrets"})


def export_root() -> Path:
    """Resolve the emergency-export root (persistent agent-data volume)."""
    return Path(os.getenv("EMERGENCY_EXPORT_DIR", "data/emergency_export"))


def _guard_component(value: str, fallback: str) -> str:
    """Strip path separators/unsafe chars; never allow '..' or '/' (mirror of vault_writer)."""
    cleaned = _TRAVERSAL.sub("", value)
    cleaned = _SAFE_CHARS.sub("", cleaned).strip()
    if not cleaned.strip(". "):  # ".?." would become ".." once "?" is removed
        return fallback
    return cleaned


def mirror_note(note_rel: str) -> Optional[str]:
    """Copy a just-written note (vault-relative path) into the emergency export.

    Returns the export-relative path, or None on failure (always logged).
    """
    vault_root = os.getenv("OBSIDIAN_VAULT_PATH", "/data/vault")
    note_rel = note_rel.replace("\\", "/")
    # Reject traversal/absolute attempts defensively.
    if note_rel.startswith("/") or note_rel.startswith("..") or "//" in note_rel:
        logger.warning("Refusing to mirror unsafe note path: %s", note_rel)
        return None
    src = Path(vault_root) / note_rel
    # Mirror the whole relative tree (category folders) inside the export root.
    parts = [p for p in Path(note_rel).parts if p not in ("", ".")]
    safe_parts = [_guard_component(p, f"item{i}") for i, p in enumerate(parts)]
    dest = export_root().joinpath(*safe_parts)
    try:
        # Inside the try: on a dead FUSE mount even is_file() raises OSError,
        # and a mirror failure must never fail a note the vault already holds.
        if not src.is_file():
            logger.debug("mirror_note: source missing, skipping %s", note_rel)
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)  # copy2 preserves mtime (useful for dashboards)
        logger.info("Emergency mirror: %s -> %s", note_rel, dest.relative_to(export_root()))
        return dest.relative_to(export_root()).as_posix()
    except Exception as e:
        logger.error(f"Emergency mirror failed for {note_rel}: {e}", exc_info=True)
        return None


def _safe_export_dest(note_rel: str) -> Optional[Path]:
    """Resolve and sanitize ``note_rel`` under ``export_root()``."""
    note_rel = note_rel.replace("\\", "/")
    if note_rel.startswith("/") or note_rel.startswith("..") or "//" in note_rel:
        logger.warning("Refusing unsafe export path: %s", note_rel)
        return None
    parts = [p for p in Path(note_rel).parts if p not in ("", ".")]
    safe_parts = [_guard_component(p, f"item{i}") for i, p in enumerate(parts)]
    return export_root().joinpath(*safe_parts)


def _write_export(note_rel: str, content: str, unique: bool = False) -> Optional[Path]:
    """Write ``content`` at the sanitized ``note_rel`` under the export root.

    When ``unique=True``, avoids overwriting an existing file by appending
    ``-2``, ``-3``, ... suffixes. Returns the destination path, or None on
    unsafe path or failed write. Never raises.
    """
    dest = _safe_export_dest(note_rel)
    if dest is None:
        return None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if unique and dest.exists():
            stem, suffix = dest.stem, dest.suffix
            idx = 2
            while dest.with_name(f"{stem}-{idx}{suffix}").exists():
                idx += 1
            dest = dest.with_name(f"{stem}-{idx}{suffix}")
        dest.write_text(content, encoding="utf-8")
        return dest
    except Exception as e:
        logger.error(f"Emergency export write failed for {note_rel}: {e}", exc_info=True)
        return None


def _set_aside(path: Path) -> None:
    """Rename an export file to a free ``-2``, ``-3``, ... name: it may be the only copy."""
    idx = 2
    while (kept := path.with_name(f"{path.stem}-{idx}{path.suffix}")).exists():
        idx += 1
    path.rename(kept)
    logger.info("Emergency export: kept a different %s as %s", path.name, kept.name)


def mirror_content(note_rel: str, content: str, keep_existing: bool = False) -> Optional[str]:
    """Mirror a just-written note from memory (not by re-reading the vault).

    Re-reading from the rclone FUSE mount right after the write can fail with
    EIO while the file is still uploading; the caller already holds the text.
    With ``keep_existing``, a different file already at that path is renamed, not
    replaced: it can be a note that only ever reached the export.
    Returns the export-relative path, or None on failure (always logged).
    """
    if keep_existing:
        old = _safe_export_dest(note_rel)
        try:
            if old and old.is_file() and old.read_text(encoding="utf-8", errors="ignore") != content:
                _set_aside(old)
        except OSError as e:
            logger.error(f"Emergency export could not keep the existing {note_rel}: {e}")
            return None
    dest = _write_export(note_rel, content, unique=False)
    if dest is None:
        return None
    logger.info("Emergency mirror: %s", dest.relative_to(export_root()).as_posix())
    return dest.relative_to(export_root()).as_posix()


def mirror_move(old_rel: str, new_rel: str) -> bool:
    """Follow a vault move in the export: drop the old note, or move the old folder.

    For a note, call it only once the copy at ``new_rel`` is written. Returns
    True when the export now reflects the move (including when no old export
    copy exists), or False on failure or when the old note was kept because the
    new copy is missing. Never raises.
    """
    old, new = _safe_export_dest(old_rel), _safe_export_dest(new_rel)
    if old is None or new is None:
        return False
    if old == new:
        return True
    try:
        if old.is_dir():
            for src in [p for p in old.rglob("*") if p.is_file()]:
                dest = new / src.relative_to(old)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.is_file() and dest.read_bytes() != src.read_bytes():
                    _set_aside(dest)
                shutil.copy2(src, dest)
            shutil.rmtree(old)
        elif old.is_file():
            if not new.is_file():
                return False
            old.unlink()
        if old.parent != export_root() and old.parent.is_dir() and not any(old.parent.iterdir()):
            old.parent.rmdir()
        return True
    except OSError as e:
        logger.warning("Emergency export could not follow %s -> %s: %s", old_rel, new_rel, e)
        return False


def save_fallback(note_rel: str, content: str) -> Optional[str]:
    """Write a note straight into the export root when the vault write failed.

    Used when /data/vault is unusable (e.g. a dead rclone FUSE mount raising
    "Transport endpoint is not connected"), so the summary is never lost.
    Never overwrites an existing fallback note (uses -2, -3 ... suffixes).
    Returns the export-relative path, or None on failure (always logged).
    """
    dest = _write_export(note_rel, content, unique=True)
    if dest is None:
        return None
    logger.critical("Vault write failed — note saved ONLY in emergency export: %s", dest)
    return dest.relative_to(export_root()).as_posix()


def export_all() -> dict:
    """Mirror every note + attachment from the vault into the export root.

    Returns {"files": n, "bytes": b, "errors": [..]}. Never raises: individual
    copy failures are logged and counted.
    """
    vault_root = os.getenv("OBSIDIAN_VAULT_PATH", "/data/vault")
    root = Path(vault_root)
    dest_root = export_root()
    files = 0
    total_bytes = 0
    errors: List[str] = []
    if not root.is_dir():
        return {"files": 0, "bytes": 0, "errors": [f"vault missing: {root}"]}

    dest_resolved = dest_root.resolve()
    for f in root.rglob("*"):
        # Skip vault-internal directories.
        if any(part in _EXCLUDED_DIRS for part in f.relative_to(root).parts):
            continue
        # Never re-mirror our own output if the export dir sits inside the vault.
        try:
            f.resolve().relative_to(dest_resolved)
            continue
        except ValueError:
            pass
        if not f.is_file():
            continue
        rel = f.relative_to(root)
        try:
            safe_rel = Path(*[_guard_component(p, "item") for p in rel.parts])
            dest = dest_root / safe_rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
            files += 1
            total_bytes += f.stat().st_size
        except Exception as e:
            logger.error(f"export_all: failed to copy {f}: {e}", exc_info=True)
            errors.append(str(f))

    logger.info("Emergency export complete: %d files, %d bytes, %d errors",
                files, total_bytes, len(errors))
    return {"files": files, "bytes": total_bytes, "errors": errors}


def scan_hazardous_notes(vault_root: Optional[str] = None) -> List[str]:
    """List vault dirs that signal a sync/security hazard (e.g. _Backups).

    Used by /status to warn that secrets (.env, rclone.conf) may be
    inside the Drive-synced vault — a credential-exposure risk.
    """
    root = Path(vault_root or os.getenv("OBSIDIAN_VAULT_PATH", "/data/vault"))
    found: List[str] = []
    if not root.is_dir():
        return found
    for child in root.iterdir():
        if child.is_dir() and child.name in HAZARDOUS_VAULT_DIRS:
            found.append(str(child.relative_to(root)))
    return found
