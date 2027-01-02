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
- no git inside the vault: moves are journaled to ORGANIZE_JOURNAL_DIR on
  the local agent-data volume instead.
"""
from __future__ import annotations

import itertools
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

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


def _move_note(note: Path, dst_dir: Path, vault: Path, new_category: str,
               old_category: str) -> Optional[Path]:
    """Write the retagged note at its destination, then delete the source.

    Returns the destination, or None when the note has no frontmatter (left in
    place). Raises OSError on filesystem failure; the source is only deleted
    after the destination was written, so a failure never loses the note.
    """
    text = note.read_text(encoding="utf-8", errors="ignore")
    new_text = _retag(text, new_category, old_category)
    if new_text is None:
        return None
    dest = _write_unique(dst_dir, note, new_text)
    note.unlink()
    dest_rel = dest.relative_to(vault).as_posix()
    if mirror_content(dest_rel, new_text, keep_existing=True):
        mirror_move(note.relative_to(vault).as_posix(), dest_rel)
    return dest


def _write_unique(dst_dir: Path, note: Path, text: str) -> Path:
    """Write ``text`` under a free name in ``dst_dir``; never replaces another note.

    A file that already holds exactly this text is the result of a move that was
    interrupted before the source was deleted, so it is reused.
    """
    for n in itertools.count():
        suffix = "" if n == 0 else "-moved" if n == 1 else f"-moved-{n}"
        dest = dst_dir / f"{note.stem}{suffix}{note.suffix}"
        try:
            fh = dest.open("x", encoding="utf-8")
        except FileExistsError:
            if dest.is_file() and dest.read_text(encoding="utf-8", errors="ignore") == text:
                return dest
            continue
        try:
            with fh:
                fh.write(text)
            return dest
        except OSError:
            try:
                dest.unlink()  # ours and incomplete: a retry would leave it as an extra note
            except OSError as e:
                logger.warning(f"Could not remove incomplete {dest}: {e}")
            raise
    raise AssertionError("unreachable")


def apply_merge_report(vault_root: str, plan: List[Tuple[str, str, int]]) -> MergeReport:
    """Execute the plan, paced and bounded for the rclone mount. Never raises."""
    vault = Path(vault_root)
    report = MergeReport()
    budget = _max_notes()
    delay = _delay_s()
    streak = 0
    journal = _Journal()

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
                dest = _move_note(note, dst_dir, vault, target, folder)
            except OSError as e:
                _fail(f"moving {note.relative_to(vault)}", e)
                continue
            streak = 0
            if dest is not None:
                report.moved += 1
                journal.add(note.relative_to(vault).as_posix(),
                            dest.relative_to(vault).as_posix())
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
            try:
                shutil.move(str(sub), str(dest))
                streak = 0
                old_rel, new_rel = (p.relative_to(vault).as_posix() for p in (sub, dest))
                journal.add(f"{old_rel}/", f"{new_rel}/")
                mirror_move(old_rel, new_rel)
            except OSError as e:
                _fail(f"moving sub-folder {sub.relative_to(vault)}", e)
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


class _Journal:
    """``src<TAB>dest`` per move on the local volume (manual undo).

    Written move by move, so an interrupted run keeps its undo list, and in a
    file of its own per run.
    """

    def __init__(self) -> None:
        self.used = False
        self._path: Optional[Path] = None
        self._complete = True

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
        self.used = True
        try:
            if self._path is None:
                self._path = self._create()
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(f"{src}\t{dest}\n")
        except OSError as e:
            self._complete = False
            logger.warning(f"Could not journal {src} -> {dest}: {e}")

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

