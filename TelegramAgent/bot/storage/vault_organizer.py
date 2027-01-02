"""Vault organizer: consolidate sparse category folders (Task 3).

/organize preview — shows the merge plan, touches nothing.
/organize        — shows the plan and asks for confirmation before moving.

Category folders live at the vault root (created by vault_writer).
Reads config/category_taxonomy.yaml for protected folders, manual merges
and the note-count threshold.

The vault is an rclone FUSE mount of Google Drive, where every file
operation is a Drive API call. apply_merge is therefore paced and bounded:
- each note is written once at its destination, then the source is deleted
  (never rewrite-then-rename a file rclone is still uploading);
- ORGANIZE_DELAY_S pause between notes, at most ORGANIZE_MAX_NOTES per run;
- it stops after _MAX_CONSECUTIVE_ERRORS failures in a row (dead mount);
- no git inside the vault: moves are journaled ahead of deletion to
  ORGANIZE_JOURNAL_DIR on the local agent-data volume, and unfinished moves are
  tracked in ORGANIZE_JOURNAL_DIR/pending.json so crashes can resume safely and
  emergency-export updates can be retried via finish_pending_moves.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import stat
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from storage.emergency_export import mirror_content, mirror_move

logger = logging.getLogger(__name__)

# Folders that are never touched by the organizer
_RESERVED_PREFIXES = ("00_", "90_", "99_")

_MAX_CONSECUTIVE_ERRORS = 3


def _delay_s() -> float:
    try:
        return max(0.0, float(os.getenv("ORGANIZE_DELAY_S", "0.5")))
    except ValueError:
        return 0.5


def _max_notes() -> int:
    try:
        return max(1, int(os.getenv("ORGANIZE_MAX_NOTES", "100")))
    except ValueError:
        return 100


def _journal_dir() -> Path:
    return Path(os.getenv("ORGANIZE_JOURNAL_DIR", "data/organize_journal"))


@dataclass
class MergeReport:
    """Outcome of apply_merge_report()."""

    moved: int = 0
    failed: int = 0
    remaining: int = 0  # notes left for a later run (cap reached or aborted)
    aborted: bool = False  # stopped after repeated errors
    journal: Optional[str] = None
    errors: List[str] = field(default_factory=list)


def _taxonomy_path() -> Path:
    return Path(
        os.getenv(
            "CATEGORY_TAXONOMY_PATH",
            str(Path(__file__).resolve().parent.parent / "config" / "category_taxonomy.yaml"),
        )
    )


def load_taxonomy() -> Dict:
    try:
        with open(_taxonomy_path(), "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except FileNotFoundError:
        data = _create_default_taxonomy()
    except (OSError, yaml.YAMLError) as e:
        logger.warning(f"Could not read taxonomy: {e} — using defaults")
        data = {}
    return {
        "protected": list(data.get("protected", [])),
        "manual": dict(data.get("manual", {})),
        "keywords": {
            str(broad).lower(): [str(k).lower() for k in (kws or [])]
            for broad, kws in dict(data.get("keywords", {})).items()
        },
        "threshold": int(data.get("threshold", 3)),
    }


def _create_default_taxonomy() -> dict:
    """Write config/category_taxonomy.yaml with sensible defaults if missing."""
    default = {
        "protected": ["Books", "Finance"],
        "manual": {
            "Kubernetes": "Programming",
            "Docker": "Programming",
            "Machine-Learning": "AI",
        },
        "keywords": {
            "Programming": ["python", "javascript", "typescript", "code", "dev",
                            "git", "software", "web", "sql", "database"],
            "AI": ["ai", "llm", "gpt", "neural", "machine-learning", "prompt",
                   "chatbot", "agent"],
            "Finance": ["money", "invest", "budget", "crypto", "tax", "stocks",
                        "bank", "savings"],
            "Car": ["car", "auto", "vehicle", "mechanic", "engine", "tyre", "tire"],
            "Religion": ["bible", "faith", "theology", "church", "spiritual",
                         "scripture"],
            "Food": ["diet", "nutrition", "recipe", "cooking", "meal", "food"],
            "Travel": ["trip", "flight", "vacation", "hotel", "itinerary",
                       "travel"],
            "Hacking": ["hack", "pentest", "security", "ctf", "exploit"],
        },
        "threshold": 3,
    }
    try:
        path = _taxonomy_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump(default, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        logger.info("Created default category taxonomy at %s", path)
    except OSError as e:
        logger.warning(f"Could not write default taxonomy: {e}")
    return default


def scan_categories(vault_root: str) -> Dict[str, int]:
    """Count .md notes per category folder at the vault root.

    A single unreadable sub-folder (e.g. a slow/intermittent rclone mount
    or a permissions error) must NOT abort the whole scan — it is logged and
    skipped so /organize always returns instead of crashing.
    """
    vault = Path(vault_root)
    counts: Dict[str, int] = {}
    try:
        children = list(vault.iterdir())
    except OSError as e:
        logger.error(f"Could not list vault root {vault}: {e}")
        return counts
    for child in children:
        if child.name.startswith(".") or child.name.startswith(_RESERVED_PREFIXES):
            continue
        try:
            if not child.is_dir():
                continue
            # Recursive: folders whose notes live in sub-categories still count
            n = len(list(child.rglob("*.md")))
        except OSError as e:
            logger.warning(f"Skipping unreadable category folder {child}: {e}")
            continue
        if n:
            counts[child.name] = n
    return counts


def build_merge_plan(
    vault_root: str,
    suggest_fn: Optional[Callable[[str, List[str]], Optional[str]]] = None,
) -> List[Tuple[str, str, int]]:
    """
    Compute a merge plan: [(folder, target, note_count), ...].
    `suggest_fn(folder, keepers)` may return a target folder name; if it
    returns None the folder is left alone. Never raises.
    """
    tax = load_taxonomy()
    counts = scan_categories(vault_root)
    # Biggest keepers first — sparse folders merge into the dominant broad category
    keepers = [
        c for c, n in sorted(counts.items(), key=lambda kv: -kv[1])
        if n >= tax["threshold"]
    ]

    plan: List[Tuple[str, str, int]] = []
    for folder, count in sorted(counts.items(), key=lambda kv: kv[1]):
        if folder in tax["protected"] or folder in keepers:
            continue
        if folder in tax["manual"]:
            target = tax["manual"][folder]
            if target in counts or target in [t for _, t, _ in plan]:
                plan.append((folder, target, count))
            continue
        if suggest_fn and keepers:
            target = suggest_fn(folder, keepers)
            if target and target != folder and target in keepers:
                plan.append((folder, target, count))
    return plan


def make_keyword_suggester() -> Callable[[str, List[str]], Optional[str]]:
    """
    Build a deterministic suggest_fn that maps sparse folders to broad
    categories using the taxonomy `keywords:` rules — a merge is suggested
    when a keyword appears (case-insensitive) inside the folder name.
    Manual mappings in `manual:` always take precedence (checked earlier).
    """
    keywords = load_taxonomy().get("keywords", {})

    def suggest(folder: str, keepers: List[str]) -> Optional[str]:
        name = folder.lower()
        for broad in keepers:
            for kw in keywords.get(broad.lower(), []):
                if kw and kw in name:
                    return broad
        return None

    return suggest


def _retag(text: str, new_category: str, old_category: str) -> Optional[str]:
    """Return ``text`` with category=new_category and the old one kept as tag.

    None when the note has no parsable frontmatter (it is then left in place).
    """
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    try:
        fm = yaml.safe_load(text[3:end]) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(fm, dict):
        return None

    fm["category"] = new_category
    tags = fm.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    old_tag = old_category.lower()
    if old_tag not in [str(t).lower() for t in tags]:
        tags.append(old_tag)
    fm["tags"] = tags

    body = text[end + 4:]
    return "---\n" + yaml.dump(fm, allow_unicode=True, sort_keys=False) + "---" + body


def _sync_note_export(src_rel: str, dest_rel: str, text: str) -> bool:
    """Mirror a moved note to the emergency export and drop its old copy."""
    return bool(mirror_content(dest_rel, text, keep_existing=True)) and mirror_move(
        src_rel, dest_rel
    )


def _cleanup_incomplete(dest: Path, pending: _Pending, src_rel: str) -> None:
    """Remove an incomplete destination file and drop its pending record if gone."""
    try:
        dest.unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"Could not remove incomplete {dest}: {e}")
    else:
        pending.remove(src_rel)


def _try_reuse_own(
    dest: Path, new_text: str, pending: _Pending, src_rel: str
) -> Optional[Path]:
    """Reuse ``dest`` left by an earlier interrupted attempt of the same note.

    Completes the file in place if the previous process died mid-write (leaving
    a shorter prefix of ``new_text``). Returns None if ``dest`` is missing or
    holds unrelated content.
    """
    if not dest.is_file():
        return None
    existing = dest.read_text(encoding="utf-8", errors="ignore")
    if existing == new_text:
        return dest
    if len(existing) < len(new_text) and new_text.startswith(existing):
        try:
            dest.write_text(new_text, encoding="utf-8")
            return dest
        except OSError:
            _cleanup_incomplete(dest, pending, src_rel)
            raise
    return None


def _move_note(
    note: Path,
    dst_dir: Path,
    vault: Path,
    new_category: str,
    old_category: str,
    pending: _Pending,
    journal: _Journal,
) -> Optional[Path]:
    """Write the retagged note at its destination, journal it, then delete source.

    Returns the destination, or None when the note has no frontmatter (left in
    place). Raises OSError on filesystem failure; the source is only deleted
    after the destination was written and journaled, so a failure never loses
    the note or drops it from the undo list.
    """
    text = note.read_text(encoding="utf-8", errors="ignore")
    new_text = _retag(text, new_category, old_category)
    if new_text is None:
        return None
    src_rel = note.relative_to(vault).as_posix()
    prior = pending.find(src_rel)
    dest = _write_unique(dst_dir, note, new_text, vault, pending, prior)
    dest_rel = dest.relative_to(vault).as_posix()
    journal.add(src_rel, dest_rel)
    try:
        note.unlink()
    except OSError:
        journal.drop_last()
        raise
    if _sync_note_export(src_rel, dest_rel, new_text):
        pending.remove(src_rel)
    return dest


def _write_unique(
    dst_dir: Path,
    note: Path,
    text: str,
    vault: Path,
    pending: _Pending,
    prior: Optional[Dict[str, Any]],
) -> Path:
    """Write ``text`` under a free name in ``dst_dir``; never merges another note.

    An existing file is reused only when ``prior`` proves that an earlier
    interrupted attempt of this same note created it (not just planned to).
    """
    src_rel = note.relative_to(vault).as_posix()
    if prior and prior.get("kind") == "note" and prior.get("created"):
        reused = _try_reuse_own(vault / prior["dest"], text, pending, src_rel)
        if reused is not None:
            return reused

    for n in itertools.count():
        suffix = "" if n == 0 else "-moved" if n == 1 else f"-moved-{n}"
        dest = dst_dir / f"{note.stem}{suffix}{note.suffix}"
        if dest.exists():
            continue  # never on record: after a crash it would pass for our own file
        pending.record(src_rel, dest.relative_to(vault).as_posix(), "note")
        try:
            fh = dest.open("x", encoding="utf-8")
        except FileExistsError:
            pending.remove(src_rel)
            continue
        try:
            with fh:
                pending.record(src_rel, dest.relative_to(vault).as_posix(), "note", created=True)
                fh.write(text)
            return dest
        except OSError:
            _cleanup_incomplete(dest, pending, src_rel)
            raise
    raise AssertionError("unreachable")


def _exists_on_mount(path: Path) -> bool:
    """Return True only when ``path`` can be stat'ed without error."""
    try:
        path.stat()
        return True
    except OSError:
        return False


def _stat_state(path: Path, vault: Path) -> str:
    """Classify ``path`` on the vault mount as 'exists', 'gone', or 'error'.

    Only treats FileNotFoundError as 'gone' after confirming the parent folder
    (or the non-empty vault root when the category folder was removed) is still
    readable, so a dead mount never looks like deleted files.
    """
    try:
        path.stat()
        return "exists"
    except FileNotFoundError:
        pass
    except OSError:
        return "error"

    parent = path.parent
    try:
        if parent != vault:
            try:
                parent.stat()
                return "gone"
            except FileNotFoundError:
                pass
        if not any(vault.iterdir()):
            return "error"
        return "gone"
    except OSError:
        return "error"


def finish_pending_moves(vault_root: str | Path) -> int:
    """Retry emergency-export updates for vault moves left pending by a crash.

    Returns the number of pending entries cleared. Cheap when nothing is
    pending (does not touch the vault mount). Never raises.
    """
    vault = Path(vault_root)
    pending = _Pending(vault)
    entries = pending.entries()
    if not entries:
        return 0

    try:
        st = vault.stat()
        if not stat.S_ISDIR(st.st_mode) or not any(vault.iterdir()):
            logger.warning("Pending recovery skipped: vault root %s unavailable or empty", vault)
            return 0
    except OSError as e:
        logger.warning("Pending recovery skipped: vault root %s unreadable: %s", vault, e)
        return 0

    finished = 0
    for entry in entries:
        src_rel = entry["src"]
        dest_rel = entry["dest"]
        kind = entry["kind"]
        src_state = _stat_state(vault / src_rel, vault)
        if src_state == "error":
            break
        if src_state == "exists":
            continue
        dest_path = vault / dest_rel
        dest_state = _stat_state(dest_path, vault)
        if dest_state == "error":
            break
        if dest_state == "gone":
            pending.remove(src_rel)
            finished += 1
            continue

        if kind == "note":
            try:
                text = dest_path.read_text(encoding="utf-8", errors="ignore")
            except OSError as e:
                logger.warning("Pending recovery could not read %s: %s", dest_rel, e)
                break
            ok = _sync_note_export(src_rel, dest_rel, text)
        else:
            ok = mirror_move(src_rel, dest_rel)
        if ok:
            pending.remove(src_rel)
            finished += 1
    return finished


def apply_merge_report(vault_root: str, plan: List[Tuple[str, str, int]]) -> MergeReport:
    """Execute the plan, paced and bounded for the rclone mount. Never raises."""
    finish_pending_moves(vault_root)
    vault = Path(vault_root)
    report = MergeReport()
    budget = _max_notes()
    delay = _delay_s()
    streak = 0
    journal = _Journal()
    pending = _Pending(vault)

    def _fail(what: str, e: Exception) -> None:
        nonlocal streak
        streak += 1
        report.failed += 1
        report.errors.append(f"{what}: {e}")
        logger.error(f"organize: {what} failed: {e}")
        if streak >= _MAX_CONSECUTIVE_ERRORS:
            report.aborted = True
            logger.error("organize: %d errors in a row — stopping (vault mount unhealthy?)",
                         streak)

    for folder, target, _count in plan:
        if report.aborted:
            break
        src_dir = vault / folder
        dst_dir = vault / target
        try:
            if not src_dir.is_dir():
                continue
            dst_dir.mkdir(parents=True, exist_ok=True)
            notes = sorted(src_dir.glob("*.md"))
        except OSError as e:
            _fail(f"listing {folder}", e)
            continue

        for idx, note in enumerate(notes):
            if report.aborted or report.moved >= budget:
                report.remaining += len(notes) - idx
                break
            try:
                dest = _move_note(note, dst_dir, vault, target, folder, pending, journal)
            except OSError as e:
                _fail(f"moving {note.relative_to(vault)}", e)
                continue
            streak = 0
            if dest is not None:
                report.moved += 1
            if delay:
                time.sleep(delay)

        if report.aborted or report.remaining:
            continue  # leave sub-folders and the source folder for the next run

        # Sub-category folders move as units (one Drive rename each).
        try:
            subdirs = [s for s in src_dir.iterdir() if s.is_dir()]
        except OSError as e:
            _fail(f"listing {folder} sub-folders", e)
            subdirs = []
        for sub in subdirs:
            if report.aborted:
                break
            dest = dst_dir / sub.name
            if dest.exists():
                logger.warning(
                    f"Sub-folder conflict: {sub} → {dest} already exists — left in place"
                )
                continue
            old_rel, new_rel = (p.relative_to(vault).as_posix() for p in (sub, dest))
            try:
                pending.record(old_rel, new_rel, "folder")
                journal.add(f"{old_rel}/", f"{new_rel}/")
            except OSError as e:
                pending.remove(old_rel)
                _fail(f"recording the move of sub-folder {old_rel}", e)
                continue
            try:
                # Not shutil.move: its copy fallback can leave half a folder behind.
                os.rename(sub, dest)
            except OSError as e:
                if _exists_on_mount(sub):
                    journal.drop_last()
                    pending.remove(old_rel)
                _fail(f"moving sub-folder {old_rel}", e)
                if delay:
                    time.sleep(delay)
                continue
            streak = 0
            if mirror_move(old_rel, new_rel):
                pending.remove(old_rel)
            if delay:
                time.sleep(delay)
        try:
            src_dir.rmdir()  # only succeeds when empty
        except OSError:
            logger.warning(f"Folder {src_dir} not empty after merge — left in place")

    if journal.used:
        report.journal = journal.saved_path()
        _append_log(vault, plan, report)
    return report


def apply_merge(vault_root: str, plan: List[Tuple[str, str, int]]) -> int:
    """Execute the plan; returns the number of notes moved. Never raises."""
    return apply_merge_report(vault_root, plan).moved


class _Pending:
    """In-flight move records at ``_journal_dir()/pending.json``.

    Tracks moves that have started so an interrupted write can be resumed
    without merging unrelated notes, and a failed or interrupted export update
    can be retried on the next run. Entries of other vaults are kept untouched.
    ``record`` raises OSError when the entry can't be saved, so no move starts
    without it; a failed ``remove`` is only logged (a leftover entry is harmless).
    """

    def __init__(self, vault: Path) -> None:
        self._vault = str(vault)
        self._path = _journal_dir() / "pending.json"

    def _set_aside(self) -> None:
        """Keep a damaged file under another name, so saving can't wipe its records."""
        kept = self._path.with_name(f"pending-damaged-{time.time_ns()}.json")
        os.replace(self._path, kept)
        logger.error(f"Damaged pending moves kept as {kept} — check it by hand")

    def _load(self, strict: bool = False) -> List[Dict[str, Any]]:
        """The saved entries; ``strict`` (before a save) never loses a damaged file."""
        try:
            raw = self._path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return []
        except OSError as e:
            if strict:
                raise
            logger.warning(f"Could not read pending moves {self._path}: {e}")
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            logger.warning(f"Corrupt pending moves {self._path}: {e}")
            if strict:
                self._set_aside()
            return []
        if not isinstance(data, list):
            logger.warning(f"Corrupt pending moves {self._path}: expected list")
            if strict:
                self._set_aside()
            return []
        entries: List[Dict[str, Any]] = []
        for item in data:
            if (
                isinstance(item, dict)
                and isinstance(item.get("vault"), str)
                and isinstance(item.get("src"), str)
                and isinstance(item.get("dest"), str)
                and item.get("kind") in ("note", "folder")
            ):
                entries.append({
                    "vault": item["vault"],
                    "src": item["src"],
                    "dest": item["dest"],
                    "kind": item["kind"],
                    "created": item.get("created") is True,
                })
            else:
                logger.warning(f"Ignoring malformed pending entry in {self._path}")
        if strict and len(entries) != len(data):
            self._set_aside()
        return entries

    def _save(self, entries: List[Dict[str, Any]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".pending-", suffix=".tmp", dir=self._path.parent
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(entries, fh, indent=2)
            os.replace(tmp, self._path)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def entries(self) -> List[Dict[str, Any]]:
        return [e for e in self._load() if e["vault"] == self._vault]

    def find(self, src: str) -> Optional[Dict[str, Any]]:
        for entry in self._load():
            if entry["vault"] == self._vault and entry["src"] == src:
                return entry
        return None

    def record(self, src: str, dest: str, kind: str, created: bool = False) -> None:
        all_entries = [
            e for e in self._load(strict=True)
            if not (e["vault"] == self._vault and e["src"] == src)
        ]
        all_entries.append({
            "vault": self._vault,
            "src": src,
            "dest": dest,
            "kind": kind,
            "created": created,
        })
        self._save(all_entries)

    def remove(self, src: str) -> None:
        if self.find(src) is None:
            return  # nothing to save, so leave the file as it is
        try:
            all_entries = self._load(strict=True)
        except OSError as e:
            logger.warning(f"Could not read pending moves {self._path}: {e}")
            return
        kept = [
            e for e in all_entries
            if not (e["vault"] == self._vault and e["src"] == src)
        ]
        if len(kept) != len(all_entries):
            try:
                self._save(kept)
            except OSError as e:
                logger.warning(f"Could not write pending moves {self._path}: {e}")


class _Journal:
    """``src<TAB>dest`` per move on the local volume (manual undo).

    Written ahead of deletion so an interrupted run keeps its undo list, and in
    a file of its own per run.
    """

    def __init__(self) -> None:
        self._count = 0
        self._path: Optional[Path] = None
        self._complete = True
        self._prev_size: Optional[int] = None

    @property
    def used(self) -> bool:
        return self._count > 0

    def _create(self) -> Path:
        folder = _journal_dir()
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        for n in itertools.count(1):
            path = folder / f"organize-{stamp}{'' if n == 1 else f'-{n}'}.tsv"
            try:
                with path.open("x", encoding="utf-8") as fh:
                    fh.write("source\tdestination\n")
                return path
            except FileExistsError:
                continue
        raise AssertionError("unreachable")

    def add(self, src: str, dest: str) -> None:
        """Append one row; raises OSError when it can't be saved (don't move then)."""
        self._prev_size = None
        if self._path is None:
            self._path = self._create()
        size_before = self._path.stat().st_size
        try:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(f"{src}\t{dest}\n")
        except OSError:
            try:
                os.truncate(self._path, size_before)  # no half row before the next one
            except OSError as e:
                self._complete = False
                logger.warning(f"Could not revert a partial journal row: {e}")
            raise
        self._count += 1
        self._prev_size = size_before

    def drop_last(self) -> None:
        """Take back the last added row when a move did not actually happen."""
        if self._count == 0:
            return
        self._count -= 1
        if self._path is not None and self._prev_size is not None:
            try:
                os.truncate(self._path, self._prev_size)
                self._prev_size = None
                if self._count == 0:
                    self._path.unlink(missing_ok=True)
                    self._path = None
            except OSError as e:
                self._complete = False
                logger.warning(f"Could not revert last journal row: {e}")

    def saved_path(self) -> Optional[str]:
        """The file, or None when any move is missing from it."""
        return str(self._path) if self._path and self._complete else None


def _append_log(vault: Path, plan: List[Tuple[str, str, int]], report: MergeReport) -> None:
    log_file = vault / "10_Categories" / "_organize_log.md"
    status = " (stopped after errors)" if report.aborted else (
        f" ({report.remaining} left for next run)" if report.remaining else "")
    lines = [f"- **{datetime.now().strftime('%Y-%m-%d %H:%M')}** — "
             f"moved {report.moved} notes{status}:"]
    lines += [f"  - `{f}` → `{t}` ({c} notes)" for f, t, c in plan]
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError as e:
        logger.warning(f"Could not write organize log: {e}")

