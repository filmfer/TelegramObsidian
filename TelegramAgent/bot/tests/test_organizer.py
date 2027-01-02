#!/usr/bin/env python3
"""Tests for storage/vault_organizer.py (Task 3 — /organize).

Run:
    cd TelegramAgent/bot && .venv/bin/python tests/test_organizer.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Fast, isolated runs: no pacing, journal + emergency export in temp dirs.
_SIDE = tempfile.mkdtemp(prefix="organize-side-")
os.environ["ORGANIZE_DELAY_S"] = "0"
os.environ["ORGANIZE_JOURNAL_DIR"] = os.path.join(_SIDE, "journal")
os.environ["EMERGENCY_EXPORT_DIR"] = os.path.join(_SIDE, "export")

from storage.vault_organizer import (  # noqa: E402
    apply_merge,
    apply_merge_report,
    build_merge_plan,
    finish_pending_moves,
    load_taxonomy,
    make_keyword_suggester,
    scan_categories,
)

failures = 0


def check(name: str, cond: bool) -> None:
    global failures
    print(("✅" if cond else "❌"), name)
    if not cond:
        failures += 1


TMP = tempfile.mkdtemp(prefix="organize-test-")
vault = Path(TMP) / "vault"
vault.mkdir()


def make_note(folder: str, name: str, category: str) -> None:
    d = vault / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(
        f"---\ntitle: {name}\ncategory: {category}\ntags: [test]\n---\n\nBody of {name}.\n",
        encoding="utf-8",
    )


# Big keepers (>= threshold), tiny candidates, protected folder
for i in range(5):
    make_note("Programming", f"p{i}.md", "Programming")
for i in range(4):
    make_note("Finance", f"f{i}.md", "Finance")
make_note("Books", "b1.md", "Books")  # protected, only 1 note
make_note("OddStuff", "o1.md", "OddStuff")
make_note("OddStuff", "o2.md", "OddStuff")

# Custom taxonomy: threshold 3, Books protected, manual OddStuff→Finance
tax = Path(TMP) / "taxonomy.yaml"
tax.write_text(
    "protected:\n  - Books\nmanual:\n  OddStuff: Finance\nthreshold: 3\n",
    encoding="utf-8",
)
os.environ["CATEGORY_TAXONOMY_PATH"] = str(tax)

check("Taxonomy loads", load_taxonomy()["threshold"] == 3)
counts = scan_categories(str(vault))
check("Scan counts all folders",
      counts == {"Programming": 5, "Finance": 4, "Books": 1, "OddStuff": 2})

plan = build_merge_plan(str(vault))
check("Protected folder is not merged", ("Books", "Finance", 1) not in plan)
check("Big folders are not merged", ("Programming", "Finance", 5) not in plan)
check("Manual merge applied", ("OddStuff", "Finance", 2) in plan)

moved = apply_merge(str(vault), plan)
check("Merge moved the right number of notes", moved == 2)
check("Source folder removed", not (vault / "OddStuff").exists())
check("Notes landed in target", len(list((vault / "Finance").glob("*.md"))) == 6)

note = vault / "Finance" / "o1.md"
text = note.read_text(encoding="utf-8")
check("Frontmatter category updated", "category: Finance" in text)
check("Old category kept as tag", "oddstuff" in text.lower())
check("Note body preserved", "Body of o1" in text)

log = vault / "10_Categories" / "_organize_log.md"
check("Organize log written", log.is_file() and "OddStuff" in log.read_text(encoding="utf-8"))

# ---- v1.6: recursive counting · sub-folder preservation · keyword suggester ----
# The earlier blocks point CATEGORY_TAXONOMY_PATH at a minimal temp taxonomy;
# restore the repo default (with manual mappings + keywords) for these blocks.
os.environ.pop("CATEGORY_TAXONOMY_PATH", None)

with tempfile.TemporaryDirectory() as td:
    vault = Path(td)
    # Notes only inside sub-folders → must still be counted (rglob)
    (vault / "ML" / "Papers").mkdir(parents=True)
    (vault / "ML" / "Papers" / "a.md").write_text("---\ncategory: ML\n---\nx\n")
    (vault / "ML" / "Papers" / "b.md").write_text("---\ncategory: ML\n---\nx\n")
    (vault / "ML" / "Papers" / "c.md").write_text("---\ncategory: ML\n---\nx\n")
    (vault / "ML" / "Papers" / "d.md").write_text("---\ncategory: ML\n---\nx\n")
    counts = scan_categories(str(vault))
    check("Recursive count sees sub-folder notes", counts.get("ML") == 4)

with tempfile.TemporaryDirectory() as td:
    vault = Path(td)
    # Broad keeper + sparse folder with a sub-category inside
    (vault / "Programming").mkdir()
    for i in range(4):
        (vault / "Programming" / f"p{i}.md").write_text("---\ncategory: Programming\n---\nx\n")
    (vault / "Kubernetes").mkdir()
    (vault / "Kubernetes" / "k.md").write_text("---\ncategory: Kubernetes\n---\nx\n")
    (vault / "Kubernetes" / "Clusters").mkdir()
    (vault / "Kubernetes" / "Clusters" / "c1.md").write_text("---\ncategory: Kubernetes\n---\nx\n")
    plan = build_merge_plan(str(vault), make_keyword_suggester())
    kmerge = [m for m in plan if m[0] == "Kubernetes"]
    check("Manual merge planned for Kubernetes", bool(kmerge) and kmerge[0][1] == "Programming")
    moved = apply_merge(str(vault), plan)
    check("Notes moved", moved == 1)
    check("Sparse folder removed", not (vault / "Kubernetes").exists())
    check("Sub-folder preserved under target", (vault / "Programming" / "Clusters" / "c1.md").is_file())
    note = vault / "Programming" / "k.md"
    check("Merged note exists in target", note.is_file())
    check("Sub-folder note intact", "category" in (vault / "Programming" / "Clusters" / "c1.md").read_text(encoding="utf-8"))

with tempfile.TemporaryDirectory() as td:
    vault = Path(td)
    # Keyword-based suggestion (no manual entry): LLM-Notes → AI
    (vault / "AI").mkdir()
    for i in range(4):
        (vault / "AI" / f"a{i}.md").write_text("---\ncategory: AI\n---\nx\n")
    (vault / "LLM-Notes").mkdir()
    (vault / "LLM-Notes" / "n.md").write_text("---\ncategory: LLM-Notes\n---\nx\n")
    plan = build_merge_plan(str(vault), make_keyword_suggester())
    check("Keyword suggestion LLM-Notes → AI", any(m[0] == "LLM-Notes" and m[1] == "AI" for m in plan))

# ---- FUSE safety: cap per run, abort on repeated errors, no git ----
FIN_NOTE = "---\ncategory: Finance\n---\nx\n"
ODD_NOTE = "---\ncategory: OddStuff\n---\nbody\n"


def _sparse_vault(td: str, n_odd: int) -> Path:
    v = Path(td)
    (v / "Finance").mkdir()
    for i in range(4):
        (v / "Finance" / f"f{i}.md").write_text(FIN_NOTE, encoding="utf-8")
    (v / "OddStuff").mkdir()
    for i in range(n_odd):
        (v / "OddStuff" / f"o{i}.md").write_text(ODD_NOTE, encoding="utf-8")
    return v

PLAN = [("OddStuff", "Finance", 3)]

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 3)
    os.environ["ORGANIZE_MAX_NOTES"] = "2"
    r = apply_merge_report(str(v), PLAN)
    os.environ.pop("ORGANIZE_MAX_NOTES")
    check("Cap: only ORGANIZE_MAX_NOTES moved", r.moved == 2 and r.remaining == 1)
    check("Cap: unmoved note stays in source", len(list((v / "OddStuff").glob("*.md"))) == 1)
    check("No .git created in vault", not (v / ".git").exists())
    check("Journal written outside the vault",
          r.journal is not None and Path(r.journal).is_file() and not r.journal.startswith(str(v)))
    check("Moved note mirrored to emergency export",
          (Path(os.environ["EMERGENCY_EXPORT_DIR"]) / "Finance" / "o0.md").is_file())

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 5)
    orig_open = Path.open

    def _broken_open(self, mode="r", *a, **k):  # dead rclone mount: no writes to the vault
        if str(self).startswith(str(v)) and mode != "r":
            raise OSError(5, "Input/output error")
        return orig_open(self, mode, *a, **k)

    Path.open = _broken_open  # type: ignore[method-assign]
    try:
        r = apply_merge_report(str(v), PLAN)
    finally:
        Path.open = orig_open  # type: ignore[method-assign]
    check("Abort after 3 consecutive errors", r.aborted and r.failed == 3 and r.moved == 0)
    check("Abort: no note lost (all still in source)",
          len(list((v / "OddStuff").glob("*.md"))) == 5)

# ---- PR #13 review: no overwrite, resumable moves, undo list, export follows ----
EXPORT = Path(os.environ["EMERGENCY_EXPORT_DIR"])

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    (v / "Finance" / "o0.md").write_text("first", encoding="utf-8")
    (v / "Finance" / "o0-moved.md").write_text("second", encoding="utf-8")
    r = apply_merge_report(str(v), PLAN)
    texts = [(v / "Finance" / n).read_text(encoding="utf-8")
             for n in ("o0.md", "o0-moved.md", "o0-moved-2.md")]
    check("An existing -moved note is never overwritten",
          r.moved == 1 and texts[:2] == ["first", "second"] and "body" in texts[2])

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    src = v / "OddStuff" / "o0.md"
    orig_unlink = Path.unlink

    def _broken_unlink(self, *a, **k):
        if self == src:
            raise OSError(5, "Input/output error")
        return orig_unlink(self, *a, **k)

    Path.unlink = _broken_unlink  # type: ignore[method-assign]
    try:
        r1 = apply_merge_report(str(v), PLAN)
    finally:
        Path.unlink = orig_unlink  # type: ignore[method-assign]
    r2 = apply_merge_report(str(v), PLAN)
    check("A move interrupted before the delete is finished, not duplicated",
          r1.failed == 1 and r2.moved == 1 and not src.exists()
          and len(list((v / "Finance").glob("o0*.md"))) == 1)

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 2)
    (v / "OddStuff" / "Sub").mkdir()
    (v / "OddStuff" / "Sub" / "s.md").write_text(ODD_NOTE, encoding="utf-8")
    for rel in ("OddStuff/o0.md", "OddStuff/o1.md", "OddStuff/Sub/s.md"):
        (EXPORT / rel).parent.mkdir(parents=True, exist_ok=True)
        (EXPORT / rel).write_text(ODD_NOTE, encoding="utf-8")
    first = apply_merge_report(str(v), PLAN)
    check("Export follows moved notes and sub-folders",
          not (EXPORT / "OddStuff").exists() and (EXPORT / "Finance" / "o1.md").is_file()
          and (EXPORT / "Finance" / "Sub" / "s.md").is_file())
    rows = Path(first.journal).read_text(encoding="utf-8").splitlines()
    check("Undo list has every move", rows == [
        "source\tdestination", "OddStuff/o0.md\tFinance/o0.md",
        "OddStuff/o1.md\tFinance/o1.md", "OddStuff/Sub/\tFinance/Sub/"])

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 2)
    import storage.vault_organizer as vo
    orig_move, calls = vo._move_note, []

    def _crash(*a):  # the process dies on the second note
        calls.append(a)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return orig_move(*a)

    before = set(Path(os.environ["ORGANIZE_JOURNAL_DIR"]).glob("*.tsv"))
    vo._move_note = _crash
    try:
        apply_merge_report(str(v), PLAN)
    except KeyboardInterrupt:
        pass
    finally:
        vo._move_note = orig_move
    new = set(Path(os.environ["ORGANIZE_JOURNAL_DIR"]).glob("*.tsv")) - before
    check("An interrupted run keeps its own undo list",
          len(new) == 1 and "OddStuff/o0.md" in new.pop().read_text(encoding="utf-8"))

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    blocker = Path(td) / "file"
    blocker.write_text("x", encoding="utf-8")
    good_dir = os.environ["ORGANIZE_JOURNAL_DIR"]
    os.environ["ORGANIZE_JOURNAL_DIR"] = str(blocker / "journal")
    r = apply_merge_report(str(v), PLAN)
    os.environ["ORGANIZE_JOURNAL_DIR"] = good_dir
    check("Nothing moves while the undo list can't be saved",
          r.moved == 0 and r.failed == 1 and r.journal is None
          and (v / "OddStuff" / "o0.md").is_file()
          and not list((v / "Finance").glob("o0*.md")))

# ---- PR #17 review: no incomplete notes, no lost export copies ----
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    orig_open = Path.open

    class _FullDisk:
        """Creates the file, writes half of it, then fails."""
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

        def write(self, text):
            self.fh.write(text[:5])
            raise OSError(5, "Input/output error")

    def _half_open(self, mode="r", *a, **k):
        fh = orig_open(self, mode, *a, **k)
        return _FullDisk(fh) if mode == "x" and str(self).startswith(str(v)) else fh

    Path.open = _half_open  # type: ignore[method-assign]
    try:
        r1 = apply_merge_report(str(v), PLAN)
    finally:
        Path.open = orig_open  # type: ignore[method-assign]
    left = list((v / "Finance").glob("o0*.md"))
    r2 = apply_merge_report(str(v), PLAN)
    check("A failed write leaves no incomplete note behind",
          r1.failed == 1 and not left and r2.moved == 1
          and [p.name for p in (v / "Finance").glob("o0*.md")] == ["o0.md"])

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    (v / "OddStuff" / "Keep").mkdir()
    (v / "OddStuff" / "Keep" / "k.md").write_text(ODD_NOTE, encoding="utf-8")
    shutil.rmtree(EXPORT)
    for rel, text in (("OddStuff/o0.md", ODD_NOTE), ("OddStuff/Keep/k.md", ODD_NOTE),
                      ("Finance/o0.md", "only copy"), ("Finance/Keep/k.md", "only sub copy")):
        (EXPORT / rel).parent.mkdir(parents=True, exist_ok=True)
        (EXPORT / rel).write_text(text, encoding="utf-8")
    apply_merge_report(str(v), PLAN)
    got = {p.relative_to(EXPORT).as_posix(): p.read_text(encoding="utf-8")
           for p in EXPORT.rglob("*.md")}
    check("Different notes already in the export are kept",
          got.get("Finance/o0-2.md") == "only copy" and "body" in got.get("Finance/o0.md", "")
          and got.get("Finance/Keep/k-2.md") == "only sub copy"
          and got.get("Finance/Keep/k.md") == ODD_NOTE and len(got) == 4)

# ---- PR #17 review, second part ----
PENDING_FILE = Path(os.environ["ORGANIZE_JOURNAL_DIR"]) / "pending.json"


def _pending_for(vault_path: Path) -> list:
    if not PENDING_FILE.is_file():
        return []
    return [e for e in json.loads(PENDING_FILE.read_text(encoding="utf-8"))
            if e["vault"] == str(vault_path)]


# (1) Separate note with identical retagged text is NOT merged; both remain.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    import storage.vault_organizer as vo
    retagged = vo._retag(ODD_NOTE, "Finance", "OddStuff")
    assert retagged is not None
    (v / "Finance" / "o0.md").write_text(retagged, encoding="utf-8")
    r = apply_merge_report(str(v), PLAN)
    check("Separate note with identical retagged text is not merged",
          r.moved == 1 and not (v / "OddStuff" / "o0.md").exists()
          and (v / "Finance" / "o0.md").read_text(encoding="utf-8") == retagged
          and (v / "Finance" / "o0-moved.md").read_text(encoding="utf-8") == retagged)

# A failure right after a taken name was seen must not mark that note as ours.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    (v / "Finance" / "o0.md").write_text(retagged, encoding="utf-8")
    orig_open = Path.open

    def _no_new_files(self, mode="r", *a, **k):
        if mode == "x" and str(self).startswith(str(v)):
            raise OSError(5, "Input/output error")
        return orig_open(self, mode, *a, **k)

    Path.open = _no_new_files  # type: ignore[method-assign]
    try:
        r1 = apply_merge_report(str(v), PLAN)
    finally:
        Path.open = orig_open  # type: ignore[method-assign]
    r2 = apply_merge_report(str(v), PLAN)
    check("Another note's file is never on record as our own",
          r1.failed == 1 and r2.moved == 1
          and sorted(p.name for p in (v / "Finance").glob("o0*.md")) == ["o0-moved.md", "o0.md"])

# Interrupted move whose dest was -moved is reused directly on retry.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    (v / "Finance" / "o0.md").write_text("unrelated", encoding="utf-8")
    src = v / "OddStuff" / "o0.md"
    orig_unlink = Path.unlink

    def _fail_unlink_moved(self, *a, **k):
        if self == src:
            raise OSError(5, "Input/output error")
        return orig_unlink(self, *a, **k)

    Path.unlink = _fail_unlink_moved  # type: ignore[method-assign]
    try:
        r1 = apply_merge_report(str(v), PLAN)
    finally:
        Path.unlink = orig_unlink  # type: ignore[method-assign]
    r2 = apply_merge_report(str(v), PLAN)
    check("Interrupted -moved destination is reused directly on retry",
          r1.failed == 1 and r2.moved == 1 and not src.exists()
          and sorted(p.name for p in (v / "Finance").glob("o0*.md")) == ["o0-moved.md", "o0.md"])

# (3) Crash after source delete, before export update: undo row exists and recovery finishes export.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    import storage.vault_organizer as vo
    shutil.rmtree(EXPORT, ignore_errors=True)
    (EXPORT / "OddStuff").mkdir(parents=True, exist_ok=True)
    (EXPORT / "OddStuff" / "o0.md").write_text(ODD_NOTE, encoding="utf-8")
    before_tsvs = set(Path(os.environ["ORGANIZE_JOURNAL_DIR"]).glob("*.tsv"))
    orig_mc = vo.mirror_content

    def _die_before_export(*a, **k):
        raise KeyboardInterrupt

    vo.mirror_content = _die_before_export
    try:
        apply_merge_report(str(v), PLAN)
    except KeyboardInterrupt:
        pass
    finally:
        vo.mirror_content = orig_mc

    new_tsvs = set(Path(os.environ["ORGANIZE_JOURNAL_DIR"]).glob("*.tsv")) - before_tsvs
    has_undo = len(new_tsvs) == 1 and "OddStuff/o0.md\tFinance/o0.md" in new_tsvs.pop().read_text(encoding="utf-8")
    still_pending = len(_pending_for(v)) == 1
    finished = finish_pending_moves(str(v))
    check("Crash before export keeps undo row and recovery finishes export",
          has_undo and still_pending and finished == 1
          and not (EXPORT / "OddStuff" / "o0.md").exists()
          and (EXPORT / "Finance" / "o0.md").is_file()
          and not _pending_for(v))

# (4) Export update fails once (mirror_content returns None): retried on next run.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    import storage.vault_organizer as vo
    shutil.rmtree(EXPORT, ignore_errors=True)
    (EXPORT / "OddStuff").mkdir(parents=True, exist_ok=True)
    (EXPORT / "OddStuff" / "o0.md").write_text(ODD_NOTE, encoding="utf-8")
    orig_mc = vo.mirror_content
    vo.mirror_content = lambda *a, **k: None
    try:
        r1 = apply_merge_report(str(v), PLAN)
    finally:
        vo.mirror_content = orig_mc
    pending_after_fail = len(_pending_for(v)) == 1 and (EXPORT / "OddStuff" / "o0.md").is_file()
    apply_merge_report(str(v), PLAN)
    check("Failed note export update is retried on next run",
          r1.moved == 1 and pending_after_fail
          and not (EXPORT / "OddStuff" / "o0.md").exists()
          and (EXPORT / "Finance" / "o0.md").is_file()
          and not _pending_for(v))

# (5) Sub-folder export update fails once (mirror_move returns False): retried on next run.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 0)
    (v / "OddStuff" / "Sub").mkdir()
    (v / "OddStuff" / "Sub" / "s.md").write_text(ODD_NOTE, encoding="utf-8")
    shutil.rmtree(EXPORT, ignore_errors=True)
    (EXPORT / "OddStuff" / "Sub").mkdir(parents=True, exist_ok=True)
    (EXPORT / "OddStuff" / "Sub" / "s.md").write_text(ODD_NOTE, encoding="utf-8")
    import storage.vault_organizer as vo
    orig_mm = vo.mirror_move
    vo.mirror_move = lambda *a, **k: False
    try:
        apply_merge_report(str(v), PLAN)
    finally:
        vo.mirror_move = orig_mm
    sub_pending = (
        len(_pending_for(v)) == 1
        and _pending_for(v)[0]["kind"] == "folder"
        and (EXPORT / "OddStuff" / "Sub" / "s.md").is_file()
    )
    apply_merge_report(str(v), PLAN)
    check("Failed sub-folder export update is retried on next run",
          sub_pending and not (EXPORT / "OddStuff" / "Sub").exists()
          and (EXPORT / "Finance" / "Sub" / "s.md").is_file()
          and not _pending_for(v))

# (6) Crash mid-write leaves a partial destination: next run completes it with no extra note.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    import storage.vault_organizer as vo
    retagged = vo._retag(ODD_NOTE, "Finance", "OddStuff")
    orig_open = Path.open

    class _CrashMidWrite:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

        def write(self, text):
            self.fh.write(text[:10])
            self.fh.flush()
            raise KeyboardInterrupt

    def _crash_open(self, mode="r", *a, **k):
        fh = orig_open(self, mode, *a, **k)
        return _CrashMidWrite(fh) if mode == "x" and str(self).startswith(str(v)) else fh

    Path.open = _crash_open  # type: ignore[method-assign]
    try:
        apply_merge_report(str(v), PLAN)
    except KeyboardInterrupt:
        pass
    finally:
        Path.open = orig_open  # type: ignore[method-assign]

    partial_left = (v / "Finance" / "o0.md").is_file() and len((v / "Finance" / "o0.md").read_text(encoding="utf-8")) == 10
    r2 = apply_merge_report(str(v), PLAN)
    check("Crash mid-write partial destination is completed with no extra note",
          partial_left and r2.moved == 1 and not (v / "OddStuff" / "o0.md").exists()
          and [p.name for p in (v / "Finance").glob("o0*.md")] == ["o0.md"]
          and (v / "Finance" / "o0.md").read_text(encoding="utf-8") == retagged
          and not _pending_for(v))

# (7) Failed source delete leaves no undo row (both single-note and multi-note runs).
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    src = v / "OddStuff" / "o0.md"
    before_tsvs = set(Path(os.environ["ORGANIZE_JOURNAL_DIR"]).glob("*.tsv"))
    orig_unlink = Path.unlink

    def _fail_unlink_single(self, *a, **k):
        if self == src:
            raise OSError(5, "Input/output error")
        return orig_unlink(self, *a, **k)

    Path.unlink = _fail_unlink_single  # type: ignore[method-assign]
    try:
        r = apply_merge_report(str(v), PLAN)
    finally:
        Path.unlink = orig_unlink  # type: ignore[method-assign]
    new_tsvs = set(Path(os.environ["ORGANIZE_JOURNAL_DIR"]).glob("*.tsv")) - before_tsvs
    check("Failed source delete leaves no undo row",
          r.failed == 1 and r.moved == 0 and r.journal is None and not new_tsvs)

with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 2)
    bad_src = v / "OddStuff" / "o1.md"
    orig_unlink = Path.unlink

    def _fail_second_unlink(self, *a, **k):
        if self == bad_src:
            raise OSError(5, "Input/output error")
        return orig_unlink(self, *a, **k)

    Path.unlink = _fail_second_unlink  # type: ignore[method-assign]
    try:
        r = apply_merge_report(str(v), PLAN)
    finally:
        Path.unlink = orig_unlink  # type: ignore[method-assign]
    rows = Path(r.journal).read_text(encoding="utf-8").splitlines() if r.journal else []
    check("Failed second delete keeps first undo row and drops failed row",
          r.moved == 1 and r.failed == 1
          and rows == ["source\tdestination", "OddStuff/o0.md\tFinance/o0.md"])

# (8) Recovery on an unreadable/missing or empty vault root keeps the entries.
with tempfile.TemporaryDirectory() as td:
    missing_vault = Path(td) / "missing_vault"
    empty_vault = Path(td) / "empty_vault"
    empty_vault.mkdir()
    file_vault = Path(td) / "not_a_dir"
    file_vault.write_text("x", encoding="utf-8")
    seed = [
        {"vault": str(missing_vault), "src": "OddStuff/a.md", "dest": "Finance/a.md", "kind": "note"},
        {"vault": str(empty_vault), "src": "OddStuff/b.md", "dest": "Finance/b.md", "kind": "note"},
        {"vault": str(file_vault), "src": "OddStuff/c.md", "dest": "Finance/c.md", "kind": "note"},
    ]
    PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
    PENDING_FILE.write_text(json.dumps(seed), encoding="utf-8")
    res = [finish_pending_moves(p) for p in (missing_vault, empty_vault, file_vault)]
    after = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
    check("Recovery on missing, empty, or non-dir vault root keeps pending entries",
          res == [0, 0, 0] and after == seed)

# ---- PR #19 review ----

# (1) Undo row can't be written: the source stays, and the next run finishes the same move.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    orig_add = vo._Journal.add

    def _no_row(self, src, dest):
        raise OSError(28, "No space left on device")

    vo._Journal.add = _no_row
    try:
        r1 = apply_merge_report(str(v), PLAN)
    finally:
        vo._Journal.add = orig_add
    kept = (v / "OddStuff" / "o0.md").is_file()
    r2 = apply_merge_report(str(v), PLAN)
    check("A move without an undo row does not happen and is resumed later",
          r1.moved == 0 and r1.failed == 1 and kept and r2.moved == 1
          and [p.name for p in (v / "Finance").glob("o0*.md")] == ["o0.md"])

# (2) Crash before the destination was created: a file that appears there later is not ours.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 1)
    orig_open = Path.open

    def _crash_before_create(self, mode="r", *a, **k):
        if mode == "x" and str(self).startswith(str(v)):
            raise KeyboardInterrupt
        return orig_open(self, mode, *a, **k)

    Path.open = _crash_before_create  # type: ignore[method-assign]
    try:
        apply_merge_report(str(v), PLAN)
    except KeyboardInterrupt:
        pass
    finally:
        Path.open = orig_open  # type: ignore[method-assign]
    planned = len(_pending_for(v)) == 1
    (v / "Finance" / "o0.md").write_text(retagged[:10], encoding="utf-8")
    r = apply_merge_report(str(v), PLAN)
    check("A file made by someone else at a planned destination is not overwritten",
          planned and r.moved == 1
          and (v / "Finance" / "o0.md").read_text(encoding="utf-8") == retagged[:10]
          and (v / "Finance" / "o0-moved.md").read_text(encoding="utf-8") == retagged)

# (3) A failed sub-folder move leaves no partial copy, and the next run moves it.
with tempfile.TemporaryDirectory() as td:
    v = _sparse_vault(td, 0)
    (v / "OddStuff" / "Sub").mkdir()
    (v / "OddStuff" / "Sub" / "s.md").write_text(ODD_NOTE, encoding="utf-8")
    orig_rename = os.rename

    def _fail_rename(*a, **k):
        raise OSError(5, "Input/output error")

    os.rename = _fail_rename
    try:
        r1 = apply_merge_report(str(v), PLAN)
    finally:
        os.rename = orig_rename
    untouched = (v / "OddStuff" / "Sub" / "s.md").is_file() and not (v / "Finance" / "Sub").exists()
    apply_merge_report(str(v), PLAN)
    check("A failed sub-folder move leaves no partial copy and is retried",
          r1.failed == 1 and untouched and (v / "Finance" / "Sub" / "s.md").is_file()
          and not (v / "OddStuff" / "Sub").exists())

# ---- PR #20 review ----

# A damaged recovery file is kept under another name, never overwritten.
for label, damaged in (("broken JSON", '[{"vault": "/old", "src"'), ("not a list", '{"a": 1}'),
                       ("a bad entry", '[{"vault": "/old"}]')):
    with tempfile.TemporaryDirectory() as td:
        v = _sparse_vault(td, 1)
        PENDING_FILE.write_text(damaged, encoding="utf-8")
        before = set(PENDING_FILE.parent.glob("pending-damaged-*.json"))
        r = apply_merge_report(str(v), PLAN)
        new = set(PENDING_FILE.parent.glob("pending-damaged-*.json")) - before
        check(f"Damaged recovery file ({label}) is set aside and /organize goes on",
              r.moved == 1 and len(new) == 1 and new.pop().read_text(encoding="utf-8") == damaged)

# Removing a record never loses the good ones next to a damaged entry.
with tempfile.TemporaryDirectory() as td:
    good = [{"vault": td, "src": s, "dest": "x.md", "kind": "note"} for s in ("a.md", "b.md")]
    PENDING_FILE.write_text(json.dumps(good + [{"vault": "/old"}]), encoding="utf-8")
    p = vo._Pending(Path(td))
    p.remove("missing.md")
    after_missing = [e["src"] for e in p.entries()]
    p.remove("a.md")
    check("Removing a record keeps the other ones of a damaged file",
          after_missing == ["a.md", "b.md"] and [e["src"] for e in p.entries()] == ["b.md"])
    PENDING_FILE.unlink()

# A half-written undo row that can't be taken back: the list is not reported as complete.
with tempfile.TemporaryDirectory() as td:
    j = vo._Journal()
    j.add("a.md", "b.md")
    orig_open, orig_truncate = Path.open, os.truncate

    class _HalfRow:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

        def write(self, text):
            self.fh.write(text[:3])
            raise OSError(28, "No space left on device")

    def _no_truncate(*a, **k):
        raise OSError(5, "Input/output error")

    Path.open = lambda self, *a, **k: _HalfRow(orig_open(self, *a, **k))  # type: ignore[method-assign]
    os.truncate = _no_truncate
    raised = False
    try:
        j.add("c.md", "d.md")
    except OSError:
        raised = True
    finally:
        Path.open, os.truncate = orig_open, orig_truncate  # type: ignore[method-assign]
    check("A damaged undo list is not reported as complete", raised and j.saved_path() is None)

suggest = make_keyword_suggester()
check("Keyword suggester no match → None", suggest("MiscNotes", ["AI", "Programming"]) is None)

print("\n🎉 ALL ORGANIZER TESTS PASSED" if failures == 0 else f"\n💥 {failures} FAILURES")
sys.exit(1 if failures else 0)
