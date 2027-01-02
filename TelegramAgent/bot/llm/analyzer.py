"""AI analysis: turns shared content into structured Obsidian knowledge notes.

Uses the multi-provider layer (llm/provider.py) with automatic fallback.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

# NOTE: only `chat` is imported here — the provider-specific exceptions
# (AllProvidersFailedError, ProviderRateLimitError) are raised through and
# handled by bot.py's analyze_and_save, not in this module.
import os

from llm.provider import chat

# Interactive notes may wait this long for a per-minute rate limit to reset
# (longer than the default 60 s cool-down; they already run under the 10-min deadline with a status message).
try:
    INTERACTIVE_MAX_WAIT = float(os.getenv("LLM_INTERACTIVE_MAX_WAIT", "75"))
except ValueError:
    INTERACTIVE_MAX_WAIT = 75.0

logger = logging.getLogger(__name__)

CATEGORIES = (
    "travel, car, mechanics, finance, programming, ai, religion, bible, "
    "politics, iot, database, data_analysis, web_scraping, exercise, diet, "
    "food, cooking, books, uncategorized"
)

# --------------------------------------------------------------- prompts ---

DETAIL_SPECS = {
    "summarize": (
        "Produce ONLY the Overview and Key Concepts sections. Keep it brief "
        "(max ~150 words total). This is a quick-reference note."
    ),
    "detailed": (
        "Produce ALL sections of the knowledge template below, fully fleshed "
        "out. This is the default deep-study format."
    ),
    "precise": (
        "Focus on exact facts: numbers, dates, names, commands, formulas. "
        "Preserve them verbatim; skip narrative filler."
    ),
}

KNOWLEDGE_TEMPLATE = """You are an expert study-notes author building a personal knowledge base in Obsidian.

Write the note in this exact Markdown structure:

## 📌 Overview
(2-4 sentences: what this is and why it matters)

## 🔑 Key Concepts
(bulleted list of the main ideas, each explained in 1-2 sentences)

## 📊 Facts & Data
(all concrete facts: numbers, dates, names, versions, commands, formulas)

## 💡 Insights & Implications
(what this means, why it matters, connections to broader topics)

## ❓ Open Questions
(what is unclear or worth researching further)

Rules:
- Use ## headers exactly as shown above.
- Skip a section ONLY if there is truly nothing for it.
- Never invent facts that are not in the source material.
- IMPORTANT: Your reply MUST START with this exact single line (then a blank \
line, then the note):
META_JSON: {"title": "...", "category": "...", "tags": ["...", "..."]}
"""

PERSONAL_NOTE_EXTRA = """The user is sharing their OWN raw thought or idea written \
casually. Transform it into a clean structured note WITHOUT changing their \
meaning or inventing facts. Where their idea connects to known concepts, you \
may add helpful context clearly marked as "(context: ...)". Short thoughts \
get short sections — do not pad."""


def build_prompt(kind: str, source_kind: str) -> str:
    """System prompt for the requested detail kind and source kind."""
    detail = DETAIL_SPECS.get(kind, DETAIL_SPECS["detailed"])
    extra = PERSONAL_NOTE_EXTRA if source_kind == "text" else ""
    return f"{KNOWLEDGE_TEMPLATE}\n{detail}\n{extra}".strip()


METADATA_ONLY_PROMPT = """Read the content and reply ONLY with raw JSON (no fences):
{{"title": "concise English title", "category": "one of: __CATS__", "tags": ["t1","t2","t3"]}}
Valid categories: __CATS__"""

RESEARCH_PROMPT = """You are a research analyst creating a study note for an Obsidian \
knowledge base on the topic: "{topic}"

Below are web sources (title, URL, extracted content). Synthesize them into a \
comprehensive, well-structured note. Compare sources; note disagreements.

Structure:
## 📌 Topic Overview
## 🔑 Key Findings
(the substance — what is known/claimed, with specifics)
## 📊 Facts & Data
(concrete numbers, dates, versions, commands from the sources)
## 💡 Analysis & Insights
(interpretation, implications, expert opinions found)
## ⚠️ Points of Contention
(where sources disagree or are uncertain)
## 🔗 Sources
- [Title](URL) — one line each

Rules: cite which source supports key claims as (Source: title). Never invent \
facts not present in the sources. If sources are thin, say so honestly.

End with:
META_JSON: {{"title": "Research: {topic}", "category": "best fit from: {categories}", "tags": ["research", "..."]}}
"""

CHAPTER_PROMPT = """This is chapter {chapter_num} of {total} — "{chapter_title}" — from the \
book "{book_title}" by {authors}.

Write a DETAILED study summary of this chapter (up to ~1200 words) in Markdown:

**Overview** — 3-5 sentences on what the chapter covers.
**Key Concepts** — each important concept with a clear, self-contained explanation.
**Important Details** — facts, numbers, examples, names, commands worth remembering.
**Actionable Lessons** — methods or advice the reader can apply (if any).

Rules: preserve concrete details; this summary should replace reading the chapter. \
Never invent content that is not in the text. Do not include page furniture, \
headers/footers or table of contents.

End with exactly one line:
KEYWORD: <3-6 comma-separated topic keywords for this chapter>"""

BOOK_SYNTHESIS_PROMPT = """You are given one short digest per chapter of the book \
"{book_title}" by {authors}, in order. Write ONLY the opening sections of a \
comprehensive study note (per-chapter sections are added separately):

## 🎯 Synopsis
(4-8 sentences: what the book covers, its central thesis, who it is for)

## 💡 Core Ideas
(the 5-10 most important concepts of the whole book, each well explained)

## 🛠️ Practical Takeaways
(actionable lessons and methods distilled across the book)

Do NOT write per-chapter sections. End with:
META_JSON: {{"title": "{book_title} — Study Notes", "category": "books", "categories": ["books", "<1-2 topic categories matching the book's subject, e.g. programming, hacking, finance"], "tags": ["book", "...3-6 topic tags"]}}"""

VIDEO_PROMPT = """You are given the transcript of a video. Create a study note \
so the user can learn from it without watching:

## 📌 Video Overview
(what the video covers, style/audience)

## 🔑 Key Points
(the substance, in order — explained, not just listed)

## 📊 Facts & Data
(numbers, tools, commands, names mentioned)

## 💡 Takeaways
(actionable lessons)

End with:
META_JSON: {{"title": "🎬 <video title or topic>", "category": "best fit from: {categories}", "tags": ["video", "..."]}}
"""


# ------------------------------------------------------------ main entry ---

async def analyze_content(
    content: str,
    detail: str,
    source_url: str = "",
    source_kind: str = "document",
) -> Optional[Dict[str, Any]]:
    """
    Transform shared content into a structured knowledge-note dict.
    Returns {title, category, content, tags, detail_level} or None on failure.

    Raises AllProvidersFailedError when every provider/model fails, so the
    bot can trigger the model-selection flow in Telegram.
    """
    if not content or not content.strip():
        logger.warning("analyze_content called with empty content")
        return None

    # 'raw' level: keep text verbatim; ask AI only for cheap metadata.
    if detail == "raw":
        meta = await _extract_metadata(content)
        if meta is None:
            return None
        meta["content"] = content
        meta["detail_level"] = detail
        return meta

    prompt = build_prompt(detail, source_kind)
    payload = f"Source URL: {source_url}\n\n---\n\n{content}" if source_url else content

    note_text, meta_info = await chat(prompt, payload, max_tokens=8192,
                                      max_wait=INTERACTIVE_MAX_WAIT)
    note_dict = _parse_response(note_text)
    if note_dict is None:
        return None

    # Auto-repair: some models omit the META_JSON line → recover metadata cheaply
    if note_dict.get("title") in (None, "", "Untitled") or note_dict.get(
        "category"
    ) in (None, "", "uncategorized"):
        try:
            meta = await _extract_metadata(content)
            if meta:
                if note_dict.get("title", "Untitled") == "Untitled":
                    note_dict["title"] = meta.get("title", "Untitled")
                if note_dict.get("category", "uncategorized") == "uncategorized":
                    note_dict["category"] = meta.get("category", "uncategorized")
                if not note_dict.get("tags"):
                    note_dict["tags"] = meta.get("tags", [])
        except Exception as e:
            logger.warning(f"Metadata recovery skipped: {e}")

    note_dict.setdefault("content", "")
    note_dict["detail_level"] = detail
    note_dict["_meta_info"] = meta_info
    return note_dict


async def _extract_metadata(content: str) -> Optional[Dict[str, Any]]:
    """Cheap metadata-only extraction (title/category/tags)."""
    try:
        raw, meta_info = await chat(
            METADATA_ONLY_PROMPT.replace("__CATS__", CATEGORIES),
            content[:6000],
            max_tokens=200,
            max_wait=INTERACTIVE_MAX_WAIT,
        )
        return _parse_response(raw)
    except Exception as e:
        logger.error(f"Metadata extraction failed: {e}")
        return None


# -------------------------------------------------------------- parsing ----

def _parse_response(note_text: str) -> Optional[Dict[str, Any]]:
    """
    Split the LLM reply into Markdown body + META_JSON metadata.
    Robust to: JSON at start or end, code fences, missing META_JSON
    (salvages any {...} containing "category" anywhere in the text).
    """
    import re as _re

    text = note_text.strip()
    note_dict: Dict[str, Any] = {}
    meta_candidates = []

    marker = "META_JSON:"
    if marker in text:
        _, meta_part = text.split(marker, 1)
        meta_candidates.append(meta_part.strip().strip("`"))
        # Body = everything before the marker line
        head = text.split(marker, 1)[0]
        # If marker was at position 0, head is empty → body is after JSON block
        body_from_head = head.strip()
    else:
        body_from_head = None

    # Salvage: any JSON object mentioning category/title anywhere in the text
    for m in _re.finditer(r"\{[^{}]*\"(?:category|title)\"[^{}]*\}", text):
        meta_candidates.append(m.group(0))

    for cand in meta_candidates:
        try:
            parsed = json.loads(cand.strip().strip("`"))
            if isinstance(parsed, dict) and parsed.get("title"):
                note_dict.update(parsed)
                break
        except json.JSONDecodeError:
            continue

    if body_from_head:
        note_dict["content"] = body_from_head
    elif "content" not in note_dict:
        # Marker was at start; drop the JSON block from the body
        body = _re.sub(
            r"^\s*META_JSON:\s*\{[^{}]*\}\s*", "", text
        ).strip()
        note_dict["content"] = body

    title = note_dict.get("title") or ""
    if not title or title.lower() == "untitled":
        # Derive a usable title from the first markdown heading or first line
        for line in (note_dict.get("content") or "").splitlines():
            s = line.lstrip("# ").strip()
            if len(s) >= 6:
                title = s[:80]
                break
        note_dict["title"] = title or "Untitled"

    note_dict.setdefault("category", "uncategorized")
    note_dict.setdefault("tags", [])
    if isinstance(note_dict["tags"], str):
        note_dict["tags"] = [
            t.strip() for t in note_dict["tags"].split(",") if t.strip()
        ]
    return note_dict