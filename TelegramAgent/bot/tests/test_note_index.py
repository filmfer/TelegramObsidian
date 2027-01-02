#!/usr/bin/env python3
"""Local note index: accents, FTS safety, incremental sync, safe pruning, folders, privacy.

No network, no real vault: everything runs in temp dirs.

Run:
    cd TelegramAgent/bot && .venv/bin/python tests/test_note_index.py
"""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = Path(tempfile.mkdtemp(prefix="note-index-test-"))
os.environ["NOTE_INDEX_PATH"] = str(_TMP / "notes.db")
os.environ["ASK_PRIVATE_FOLDERS"] = "Finance,Personal"

from storage import note_index  # noqa: E402

PASS, FAIL = "✅", "❌"
results = []
_db_n = [0]


def check(name, cond):
    results.append((name, bool(cond)))
    print(f"{PASS if cond else FAIL} {name}")


def fresh_db():
    """Point the index at a new empty DB (the path is read on every call)."""
    _db_n[0] += 1
    os.environ["NOTE_INDEX_PATH"] = str(_TMP / f"notes{_db_n[0]}.db")
    os.environ["ASK_PRIVATE_FOLDERS"] = "Finance,Personal"


def add(rel, text, mtime=1.0):
    note_index.index_note(rel, text, mtime, len(text))


def write(root, rel, text, mtime=None):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))


def paths(hits):
    return sorted({h["path"] for h in hits})


def test_accents():
    fresh_db()
    add("Notes/a.md", "---\ntitle: Ação\n---\n\nPlanejar a ação do dia.")
    check("accent-insensitive: 'acao' finds 'Ação'", paths(note_index.search(["acao"])) == ["Notes/a.md"])
    check("accent-insensitive: 'AÇÃO' finds it too", paths(note_index.search(["AÇÃO"])) == ["Notes/a.md"])


def test_fts_safety():
    fresh_db()
    add("Notes/a.md", "---\ntitle: Foo\n---\n\nplanejar foo bar")
    nasty = ['foo" OR *', "NEAR(", "-x", '"', "a*b", "col:val", "(", ")", "^x", ""]
    ok = True
    for t in nasty:
        try:
            note_index.search([t])
            note_index.search([t, "planejar"])
        except Exception as e:
            ok = False
            print(f"   raised on {t!r}: {type(e).__name__}: {e}")
    check("FTS special characters never raise", ok)
    check("quote-only / empty terms give no hits", note_index.search(['"', ""]) == [])
    check("injection text is not FTS syntax (no wildcard match)",
          note_index.search(['zzz" OR *']) == [])
    check("nasty term beside a real term does not change the real match",
          paths(note_index.search(['foo" OR *', "planejar"])) == ["Notes/a.md"])


def test_sync_incremental():
    fresh_db()
    root = _TMP / "vault1"
    write(root, "Books/a.md", "---\ntitle: A\n---\n\nalpha content", mtime=1000)
    write(root, "Books/b.md", "---\ntitle: B\n---\n\nbeta content", mtime=1000)
    write(root, ".obsidian/x.md", "hidden zebra", mtime=1000)
    write(root, "99_Templates/t.md", "template zebra", mtime=1000)
    write(root, "Books/._junk.md", "appledouble zebra", mtime=1000)
    write(root, "Books/pic.png", "not markdown zebra", mtime=1000)
    c = note_index.sync_vault(str(root))
    check("first sync indexes only real notes", c["indexed"] == 2 and c["seen"] == 2
          and note_index.note_count() == 2 and note_index.search(["zebra"]) == [])
    c = note_index.sync_vault(str(root))
    check("second sync skips unchanged", c["indexed"] == 0 and c["skipped_unchanged"] == 2)

    write(root, "Books/a.md", "---\ntitle: A\n---\n\ngamma replaced content here", mtime=2000)
    c = note_index.sync_vault(str(root))
    check("changed note re-indexed", c["indexed"] == 1 and c["skipped_unchanged"] == 1)
    check("new text searchable, old text gone",
          paths(note_index.search(["gamma"])) == ["Books/a.md"] and note_index.search(["alpha"]) == [])

    (root / "Books" / "b.md").unlink()
    c = note_index.sync_vault(str(root))
    check("deleted note removed when the walk is clean",
          c["deleted"] == 1 and c["pruned"] and note_index.note_count() == 1
          and note_index.search(["beta"]) == [])


def test_no_wipe():
    fresh_db()
    root = _TMP / "vault2"
    write(root, "Books/a.md", "---\ntitle: A\n---\n\nalpha", mtime=1000)
    write(root, "Books/b.md", "---\ntitle: B\n---\n\nbeta", mtime=1000)
    note_index.sync_vault(str(root))
    check("setup: two notes indexed", note_index.note_count() == 2)

    c = note_index.sync_vault(str(_TMP / "missing-root"))
    check("missing root does not wipe the index",
          note_index.note_count() == 2 and not c["pruned"] and c["errors"] >= 1)

    empty = _TMP / "empty-mount"
    empty.mkdir()
    c = note_index.sync_vault(str(empty))
    check("empty (unmounted) root does not wipe the index",
          note_index.note_count() == 2 and not c["pruned"])

    def failing_walk(top, onerror=None, **_kw):
        if onerror:
            onerror(OSError("mount hung"))
        return iter([])

    with patch.object(note_index.os, "walk", failing_walk):
        c = note_index.sync_vault(str(root))
    check("os.walk onerror => nothing pruned", note_index.note_count() == 2 and not c["pruned"])

    real_walk = os.walk

    def partial_walk(top, onerror=None, **kw):
        if onerror:
            onerror(OSError("one folder failed"))
        return real_walk(top, onerror=onerror, **kw)

    (root / "Books" / "b.md").unlink()
    with patch.object(note_index.os, "walk", partial_walk):
        c = note_index.sync_vault(str(root))
    check("walk error + vanished file => still not pruned",
          note_index.note_count() == 2 and not c["pruned"] and c["deleted"] == 0)
    c = note_index.sync_vault(str(root))
    check("clean walk afterwards prunes the vanished note",
          c["pruned"] and note_index.note_count() == 1)


def test_folder_filter():
    fresh_db()
    add("Café/x.md", "---\ntitle: X\ncategories: [Culinária]\ntags: [Receitas, Jantar]\n---\n\nzebra one")
    add("Books/y.md", "---\ntitle: Y\n---\n\nzebra two")
    check("folder filter: accent/case-insensitive folder name",
          paths(note_index.search(["zebra"], folder_filter="CAFE")) == ["Café/x.md"]
          and paths(note_index.search(["zebra"], folder_filter="#café")) == ["Café/x.md"])
    check("folder filter: category word", paths(note_index.search(["zebra"], folder_filter="culinaria")) == ["Café/x.md"])
    check("folder filter: tag word", paths(note_index.search(["zebra"], folder_filter="RECEITAS")) == ["Café/x.md"])
    check("folder filter: plain folder", paths(note_index.search(["zebra"], folder_filter="books")) == ["Books/y.md"])
    check("folder filter: no match => empty", note_index.search(["zebra"], folder_filter="nothing") == [])
    check("no filter returns both", len(paths(note_index.search(["zebra"]))) == 2)


def test_private():
    fresh_db()
    add("Finance/bank.md", "---\ntitle: Bank\n---\n\nzebra finance")
    add("Books/fm.md", "---\ntitle: FM\nprivate: true\n---\n\nzebra frontmatter")
    add("Books/tag.md", "---\ntitle: Tagged\ntags: [Private, misc]\n---\n\nzebra tag")
    add("Books/pub.md", "---\ntitle: Pub\ntags: [misc]\n---\n\nzebra public")
    flags = {h["path"]: h["private"] for h in note_index.search(["zebra"])}
    check("private by folder (ASK_PRIVATE_FOLDERS)", flags.get("Finance/bank.md") is True)
    check("private by frontmatter private: true", flags.get("Books/fm.md") is True)
    check("private by tag 'private' (case-insensitive)", flags.get("Books/tag.md") is True)
    check("ordinary note is not private", flags.get("Books/pub.md") is False)
    check("include_private=False drops private hits",
          paths(note_index.search(["zebra"], include_private=False)) == ["Books/pub.md"])
    os.environ["ASK_PRIVATE_FOLDERS"] = "Books"
    flags = {h["path"]: h["private"] for h in note_index.search(["zebra"])}
    check("folder rule read at search time (no reindex)",
          flags.get("Finance/bank.md") is False and flags.get("Books/pub.md") is True)


def test_bad_yaml():
    fresh_db()
    try:
        add("Notes/bad.md", "---\ntitle: [unclosed\nfoo: : :\n---\n\nzebra body text")
        add("Notes/scalar.md", "---\njust a string\n---\n\nzebra scalar")
        raised = False
    except Exception as e:
        print(f"   raised: {type(e).__name__}: {e}")
        raised = True
    check("bad YAML frontmatter does not raise", not raised)
    hits = note_index.search(["zebra"])
    check("bad YAML note is still indexed and searchable",
          paths(hits) == ["Notes/bad.md", "Notes/scalar.md"] and note_index.note_count() == 2)
    check("title falls back to the file name",
          {h["title"] for h in hits if h["path"] == "Notes/bad.md"} == {"bad"})


def test_chunking():
    fresh_db()
    body = "\n\n".join(f"para{i} " + "word " * 100 for i in range(20))
    add("Notes/long.md", f"---\ntitle: Long\n---\n\n{body}")
    chunks = note_index._split_chunks(body)
    check("long body split into chunks <= ~1200 chars", len(chunks) > 1 and all(len(c) <= 1200 for c in chunks))
    check("at most 2 chunks per note in results", len(note_index.search(["word"])) <= 2)
    check("oversized paragraph is hard-split", all(len(c) <= 1200 for c in note_index._split_chunks("x" * 5000)))


def main():
    test_accents()
    test_fts_safety()
    test_sync_incremental()
    test_no_wipe()
    test_folder_filter()
    test_private()
    test_bad_yaml()
    test_chunking()
    print(f"\n{sum(1 for _, ok in results if ok)}/{len(results)} checks passed")
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
