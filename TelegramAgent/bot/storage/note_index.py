"""Local SQLite (FTS5) index of the Obsidian vault.

The vault lives on a slow, sometimes-hanging network mount, so questions are
answered from this local index and never by reading the mount at question
time. The index is filled by sync_vault() (periodic job) and index_note()
(right after the bot writes a note).

All functions are synchronous; async callers wrap them in asyncio.to_thread.
"""
import logging
import os
import re
import sqlite3
import threading
import unicodedata
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()  # serializes writers
_CHUNK_CHARS = 1200
_SKIP_DIRS = {"99_Templates"}
_DEFAULT_PRIVATE = "Finance,Personal,Health,Medical,Legal,Private"
_FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_CANDIDATES = 600  # FTS rows fetched before Python-side filtering


def _db_path() -> str:
    env = os.getenv("NOTE_INDEX_PATH", "").strip()
    return env or str(Path(__file__).resolve().parent.parent / "data" / "notes.db")


def _connect() -> sqlite3.Connection:
    path = _db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS notes(path TEXT PRIMARY KEY, title TEXT, folder TEXT, "
        "tags TEXT, categories TEXT, source TEXT, date TEXT, mtime REAL, size INTEGER, "
        "private INTEGER)"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5("
        "title, tags, body, path UNINDEXED, tokenize='unicode61 remove_diacritics 2')"
    )
    return conn


def _norm(s: Any) -> str:
    """Accent- and case-insensitive form of a string."""
    s = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(c for c in s if not unicodedata.combining(c)).casefold()


def _slug(s: Any) -> str:
    """Filter form of a folder/tag name: "AI Tools", "ai_tools" and "ai-tools" are equal."""
    return re.sub(r"[\s_]+", "-", _norm(s).strip())


def _as_words(value: Any) -> str:
    """Frontmatter list or comma/space string -> space-joined words."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        items = [str(v) for v in value if v is not None]
    else:
        items = re.split(r"[,\n]", str(value))
    return " ".join(w.strip().lstrip("#").replace(" ", "-") for w in items if w.strip())


def _parse(text: str) -> tuple:
    """Return (frontmatter dict, body). Bad YAML => ({}, whole text)."""
    m = _FRONTMATTER.match(text or "")
    if not m:
        return {}, text or ""
    try:
        meta = yaml.safe_load(m.group(1))
    except Exception:
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    return meta, text[m.end():]


def _split_chunks(body: str, limit: int = _CHUNK_CHARS) -> List[str]:
    """Pack paragraphs into ~limit-char chunks; hard-split only oversized paragraphs."""
    chunks: List[str] = []
    cur = ""
    for para in re.split(r"\n\s*\n", body or ""):
        para = para.strip()
        if not para:
            continue
        while len(para) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(para[:limit])
            para = para[limit:]
        if cur and len(cur) + 2 + len(para) > limit:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        chunks.append(cur)
    return chunks or [""]


def index_note(rel_path: str, text: str, mtime: float, size: int) -> None:
    """(Re)index one note: notes row + chunks in a single transaction."""
    rel = rel_path.replace("\\", "/").lstrip("/")
    meta, body = _parse(text)
    parts = rel.split("/")
    folder = parts[0] if len(parts) > 1 else ""
    title = str(meta.get("title") or "").strip() or Path(parts[-1]).stem
    tags = _as_words(meta.get("tags"))
    cats = _as_words(meta.get("categories") or meta.get("category"))
    priv_val = meta.get("private")
    private = priv_val is True or str(priv_val).strip().lower() == "true" \
        or "private" in tags.lower().split()
    row = (rel, title, folder, tags, cats, str(meta.get("source") or ""),
           str(meta.get("date") or ""), float(mtime), int(size), 1 if private else 0)
    with _LOCK, closing(_connect()) as conn:
        with conn:  # one transaction
            conn.execute("DELETE FROM chunks WHERE path = ?", (rel,))
            conn.execute("DELETE FROM notes WHERE path = ?", (rel,))
            conn.execute("INSERT INTO notes VALUES (?,?,?,?,?,?,?,?,?,?)", row)
            conn.executemany(
                "INSERT INTO chunks(title, tags, body, path) VALUES (?,?,?,?)",
                [(title, tags, c, rel) for c in _split_chunks(body)],
            )


def sync_vault(root: str) -> Dict[str, Any]:
    """Incrementally sync the index with the vault on disk (never raises on bad files)."""
    counts = {"seen": 0, "indexed": 0, "skipped_unchanged": 0, "deleted": 0,
              "errors": 0, "pruned": False}
    walk_errors = []
    with closing(_connect()) as conn:
        known = {p: (m, s) for p, m, s in conn.execute("SELECT path, mtime, size FROM notes")}
    seen = set()

    def onerror(exc: OSError) -> None:
        walk_errors.append(exc)
        logger.warning("Vault walk error: %s", exc)

    if not os.path.isdir(root):
        walk_errors.append(FileNotFoundError(root))
    for dirpath, dirs, files in os.walk(root, onerror=onerror):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _SKIP_DIRS]
        for fn in files:
            if fn.startswith("._") or fn.startswith(".") or not fn.lower().endswith(".md"):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            seen.add(rel)
            try:
                st = os.stat(full)
                old = known.get(rel)
                if old and old[0] is not None and abs(old[0] - st.st_mtime) < 1e-3 \
                        and old[1] == st.st_size:
                    counts["skipped_unchanged"] += 1
                    continue
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
                index_note(rel, text, st.st_mtime, st.st_size)
                counts["indexed"] += 1
            except Exception as e:
                counts["errors"] += 1
                logger.warning("Could not index %s: %s", rel, e)
    counts["seen"] = len(seen)
    counts["errors"] += len(walk_errors)

    vanished = [p for p in known if p not in seen]
    if vanished:
        if not walk_errors and len(seen) * 2 >= len(known):
            with _LOCK, closing(_connect()) as conn:
                with conn:
                    for p in vanished:
                        conn.execute("DELETE FROM chunks WHERE path = ?", (p,))
                        conn.execute("DELETE FROM notes WHERE path = ?", (p,))
            counts["deleted"] = len(vanished)
            counts["pruned"] = True
        else:
            logger.warning(
                "Index pruning refused: %d vanished notes, %d seen of %d indexed, %d walk errors",
                len(vanished), len(seen), len(known), len(walk_errors))
    return counts


def _fts_token(term: str) -> str:
    """Safe FTS5 phrase: words only, always double-quoted ("self-hosted" -> "self hosted")."""
    tok = " ".join(re.findall(r"\w+", str(term or "")))
    return f'"{tok}"' if tok else ""


def _private_dirs() -> set:
    raw = os.getenv("ASK_PRIVATE_FOLDERS")
    raw = _DEFAULT_PRIVATE if raw is None else raw
    return {p.strip().casefold() for p in raw.split(",") if p.strip()}


def search(terms: List[str], folder_filter: Optional[str] = None, limit: int = 8,
           include_private: bool = True) -> List[Dict[str, Any]]:
    """BM25 search over chunks (title/tags weigh more than body). <=2 chunks per note."""
    toks = [t for t in (_fts_token(x) for x in terms or []) if t]
    if not toks:
        return []
    want = _slug(folder_filter).lstrip("#") if folder_filter else ""
    priv_dirs = _private_dirs()
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT path, body FROM chunks WHERE chunks MATCH ? "
            "ORDER BY bm25(chunks, 10.0, 5.0, 1.0, 0.0) LIMIT ?",
            (" OR ".join(toks), _CANDIDATES),
        ).fetchall()
        meta_cache: Dict[str, Any] = {}
        out: List[Dict[str, Any]] = []
        per_note: Dict[str, int] = {}
        for path, body in rows:
            if path not in meta_cache:
                meta_cache[path] = conn.execute(
                    "SELECT title, folder, tags, categories, source, date, private "
                    "FROM notes WHERE path = ?", (path,)).fetchone()
            m = meta_cache[path]
            if m is None:
                continue
            title, folder, tags, cats, source, date, priv_flag = m
            if want:
                words = {_slug(folder)} | {_slug(w) for w in f"{cats} {tags}".split()}
                if want not in words:
                    continue
            dirs = {d.casefold() for d in path.split("/")[:-1]}
            private = bool(priv_flag) or bool(dirs & priv_dirs)
            if private and not include_private:
                continue
            if per_note.get(path, 0) >= 2:
                continue
            if path not in per_note and len(per_note) >= limit:
                continue
            per_note[path] = per_note.get(path, 0) + 1
            out.append({"path": path, "title": title, "folder": folder, "source": source,
                        "date": date, "private": private, "body": body})
    return out


def note_count() -> int:
    with closing(_connect()) as conn:
        return conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]

