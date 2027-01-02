"""Per-book checkpoint of finished chapter summaries (resume after failure).

A 60-chapter book makes 60+ LLM calls; when every free model is exhausted
halfway, the finished chapters are kept here so re-sending the same file
continues where it stopped instead of starting over (and re-spending quota).

Lives in data/ (the Docker volume), never inside the synced vault.
Files are written atomically (tmp + replace) so a crash can't corrupt them.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger(__name__)

_DEFAULT_DIR = Path(__file__).resolve().parent.parent / "data" / "book_progress"


@dataclass(frozen=True)
class ChapterProgress:
    """One checkpointed chapter summary plus content/chunk metadata."""

    summary: str
    hash: Optional[str] = None
    chunk_chars: int = 0


def _dir() -> Path:
    return Path(os.getenv("BOOK_PROGRESS_DIR", str(_DEFAULT_DIR)))


def progress_key(fingerprint: str, title: str, n_chars: int) -> str:
    """Stable id for one book: its file fingerprint, else title + text length."""
    basis = fingerprint or f"{title}|{n_chars}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:20]


def chapter_hash(title: str, text: str) -> str:
    """First 16 hex chars of sha256(title + '\\n' + text) for resume matching."""
    payload = f"{title}\n{text}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _path(key: str) -> Path:
    return _dir() / f"{key}.json"


def load_progress(key: str) -> Dict[int, ChapterProgress]:
    """Finished chapter entries {chapter_number: ChapterProgress}; {} if none/corrupt.

    Old-format checkpoints (plain string values) are read without crashing and
    returned with hash=None and chunk_chars=0 so callers never reuse them.
    """
    p = _path(key)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        raw_chapters = data.get("chapters", {})
        if not isinstance(raw_chapters, dict):
            return {}
        out: Dict[int, ChapterProgress] = {}
        for k, v in raw_chapters.items():
            num = int(k)
            if isinstance(v, dict):
                summary = v.get("summary")
                if not isinstance(summary, str):
                    continue
                raw_hash = v.get("hash")
                ch_hash = raw_hash if isinstance(raw_hash, str) and raw_hash else None
                raw_cc = v.get("chunk_chars", 0)
                try:
                    chunk_chars = int(raw_cc) if raw_cc is not None else 0
                except (TypeError, ValueError):
                    chunk_chars = 0
                out[num] = ChapterProgress(
                    summary=summary, hash=ch_hash, chunk_chars=chunk_chars
                )
            elif isinstance(v, str):
                out[num] = ChapterProgress(summary=v, hash=None, chunk_chars=0)
        return out
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as e:
        logger.warning("Ignoring unreadable book checkpoint %s: %s", p, e)
        return {}


def save_progress(key: str, chapters: Dict[int, ChapterProgress]) -> bool:
    """Atomically write checkpoint entries; returns True on success, False on OSError."""
    p = _path(key)
    payload = {
        "chapters": {
            str(k): {
                "summary": v.summary,
                "hash": v.hash,
                "chunk_chars": v.chunk_chars,
            }
            for k, v in chapters.items()
        }
    }
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
        return True
    except OSError as e:  # checkpointing is best-effort; processing continues
        logger.error("Could not save book checkpoint %s: %s", p, e)
        return False


def clear_progress(key: str) -> None:
    try:
        _path(key).unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("Could not delete book checkpoint %s: %s", key, e)
