"""Tests for storage/emergency_export.py (v1.12 vault-safety net)."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Isolate from any real vault/env on the dev machine.
_TMP = tempfile.mkdtemp(prefix="ee_vault_")
os.environ["OBSIDIAN_VAULT_PATH"] = _TMP
os.environ["EMERGENCY_EXPORT_DIR"] = os.path.join(_TMP, "emergency_export")

from storage.emergency_export import (  # noqa: E402
    HAZARDOUS_VAULT_DIRS,
    _guard_component,
    export_all,
    export_root,
    mirror_content,
    mirror_move,
    mirror_note,
    save_fallback,
    scan_hazardous_notes,
)


def _write(root, rel, content="hello"):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def test_mirror_note_basic():
    src = _write(_TMP, "Programming/new note.md", "data-1")
    rel = str(src.relative_to(_TMP))
    out_rel = mirror_note(rel)
    assert out_rel is not None
    dest = export_root() / out_rel
    assert dest.is_file()
    assert dest.read_text(encoding="utf-8") == "data-1"


def test_mirror_note_preserves_tree_and_unicode():
    src = _write(_TMP, "Books/Série pt/Livro — cap.md", "livro")
    out_rel = mirror_note(str(src.relative_to(_TMP)))
    assert out_rel is not None
    assert (export_root() / out_rel).read_text(encoding="utf-8") == "livro"


def test_mirror_note_rejects_unsafe_paths():
    assert mirror_note("../escape.md") is None
    assert mirror_note("/absolute/path.md") is None
    assert mirror_note("a//b.md") is None


def test_mirror_note_missing_source_is_none():
    assert mirror_note("Nope/not-there.md") is None


def test_guard_component_blocks_traversal():
    assert "/" not in _guard_component("a/b/c", "f")
    assert ".." not in _guard_component("../evil", "f")
    assert _guard_component("../evil", "fallback") == "evil"  # traversal stripped, safe


class _FreshVault:
    """Run a test against its own empty vault + export dir (inside the vault,
    the worst case: export_all must not re-mirror its own output)."""

    def __enter__(self):
        self.vault = tempfile.mkdtemp(prefix="ee_fresh_")
        self._old = (os.environ["OBSIDIAN_VAULT_PATH"], os.environ["EMERGENCY_EXPORT_DIR"])
        os.environ["OBSIDIAN_VAULT_PATH"] = self.vault
        os.environ["EMERGENCY_EXPORT_DIR"] = os.path.join(self.vault, "emergency_export")
        return self.vault

    def __exit__(self, *exc):
        os.environ["OBSIDIAN_VAULT_PATH"], os.environ["EMERGENCY_EXPORT_DIR"] = self._old
        return False


def test_export_all_mirrors_vault():
    with _FreshVault() as vault:
        _write(vault, "AI/note1.md", "a")
        _write(vault, "Finance/note2.md", "b")
        _write(vault, "90_Attachments/thumb.png", "img")
        # Vault internals must NOT be mirrored.
        _write(vault, ".obsidian/plugins/x/main.js", "plugin")
        _write(vault, ".git/HEAD", "ref")
        result = export_all()
        assert result["files"] == 3, result
        assert (export_root() / "AI" / "note1.md").is_file()
        assert not (export_root() / ".obsidian").exists()
        assert not (export_root() / ".git").exists()


def test_export_all_idempotent():
    with _FreshVault() as vault:
        _write(vault, "AI/note1.md", "a")
        r1 = export_all()
        r2 = export_all()
        assert r1["files"] == r2["files"] == 1, (r1, r2)


def test_scan_hazardous_notes_detects_backups():
    (Path(_TMP) / "_Backups").mkdir(exist_ok=True)
    # .git should already be there from previous test; assert detection
    found = scan_hazardous_notes(_TMP)
    assert any("_Backups" in x for x in found)


def test_mirror_note_uses_subdir_in_export():
    out = mirror_note("Programming/new note.md")
    assert out == "Programming/new note.md"


def test_save_fallback_writes_into_export():
    out = save_fallback("AI/2026-12-03-fallback.md", "---\ntitle: x\n---\nbody\n")
    assert out == "AI/2026-12-03-fallback.md"
    assert (export_root() / out).read_text(encoding="utf-8").endswith("body\n")


def test_save_fallback_rejects_unsafe_paths():
    assert save_fallback("../escape.md", "x") is None
    assert save_fallback("/abs.md", "x") is None


def test_write_note_to_vault_mirrors_note():
    from storage.vault_writer import write_note_to_vault

    rel = write_note_to_vault({"title": "Mirror Check", "categories": ["ai"], "content": "c"})
    assert rel is not None
    assert (Path(_TMP) / rel).is_file()
    assert (export_root() / rel).is_file(), "note was not mirrored to the emergency export"


def test_write_note_to_vault_falls_back_when_vault_unwritable():
    from storage import vault_writer

    # A regular file as vault root: mkdir under it fails like a dead FUSE mount.
    blocker = Path(_TMP) / "blocked_vault"
    blocker.write_text("not a dir", encoding="utf-8")
    old = os.environ["OBSIDIAN_VAULT_PATH"]
    os.environ["OBSIDIAN_VAULT_PATH"] = str(blocker)
    try:
        rel = vault_writer.write_note_to_vault(
            {"title": "Lost Note", "categories": ["finance"], "content": "keep me"}
        )
    finally:
        os.environ["OBSIDIAN_VAULT_PATH"] = old
    assert rel is None
    saved = list(export_root().rglob("*lost-note.md"))
    assert saved and "keep me" in saved[0].read_text(encoding="utf-8")


def test_mirror_content_does_not_reread_vault():
    # The vault copy may be unreadable right after the write (rclone EIO);
    # mirror_content must use the in-memory text.
    out = mirror_content("Social Media/eio-note.md", "from memory")
    assert out == "Social Media/eio-note.md"
    assert (export_root() / out).read_text(encoding="utf-8") == "from memory"
    assert not (Path(_TMP) / "Social Media" / "eio-note.md").exists()


def test_mirror_move_returns_bool():
    with _FreshVault():
        assert mirror_move("../escape.md", "AI/a.md") is False
        assert mirror_move("AI/a.md", "AI/a.md") is True
        # Nothing to move when the old export copy does not exist.
        assert mirror_move("Old/missing.md", "New/missing.md") is True

        # Old note exists, new copy is missing -> keep old and return False.
        _write(export_root(), "Old/n.md", "v1")
        assert mirror_move("Old/n.md", "New/n.md") is False
        assert (export_root() / "Old" / "n.md").is_file()

        # Once the new copy exists, old note is removed and True is returned.
        _write(export_root(), "New/n.md", "v2")
        assert mirror_move("Old/n.md", "New/n.md") is True
        assert not (export_root() / "Old" / "n.md").exists()

        # Folder move copies files, drops old folder, and returns True.
        _write(export_root(), "Old/Sub/s.md", "sub")
        assert mirror_move("Old/Sub", "New/Sub") is True
        assert not (export_root() / "Old" / "Sub").exists()
        assert (export_root() / "New" / "Sub" / "s.md").read_text(encoding="utf-8") == "sub"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    fails = 0
    for fn in fns:
        try:
            fn()
            print(f"✅ {fn.__name__}")
        except Exception as e:
            fails += 1
            import traceback
            print(f"❌ {fn.__name__}:")
            traceback.print_exc(limit=3)
    print(f"\n{len(fns) - fails}/{len(fns)} passed")
    sys.exit(1 if fails else 0)