"""Image ingestion: LLM vision extraction (schemas, bullets, diagrams) + OCR fallback.

Pipeline (called from bot.py):
1. ``prepare_image_bytes`` — Pillow: convert to RGB, downscale to ≤1600px, JPEG bytes.
2. ``vision_extract(images)`` — tries an LLM with vision support (VISION_MODEL) via
   ``chat_vision``; a failed or empty chunk falls back to local Tesseract OCR
   (already installed in the Docker image, zero tokens) for THAT chunk only.
   ``vision_extract_detailed`` returns the same data per image, so callers can
   tell which images could not be read.
3. The extracted text is fed to the regular ``analyze_and_save`` pipeline, so the
   image content gets the same categorisation / detail-level handling as documents.

Albums (multiple photos in one Telegram message) are handled upstream in bot.py —
here we just accept a list of image paths.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import time
from typing import Dict, List, Optional, Tuple

from PIL import Image

logger = logging.getLogger(__name__)

VISION_MAX_DIMENSION = 1600  # enough for slides / diagrams, small for token cost
VISION_STORE_FALLBACK_TO_OCR = True

# "### Image 3" style labels (the model is asked to emit them per image)
_LABEL_RE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?[*_]{0,2}Image[ \t]+(\d+)[*_]{0,2}[ \t]*:?[*_]{0,2}[ \t]*$",
    re.I | re.M,
)
_NO_TEXT_RE = re.compile(r"^\(?\s*no\s+(?:readable\s+|visible\s+)?text[^\n]{0,40}$", re.I)


def prepare_image_bytes(
    path: str, max_dimension: int = VISION_MAX_DIMENSION
) -> bytes:
    """Open an image, normalise and return JPEG bytes (base64-ready for LLM APIs)."""
    with Image.open(path) as im:
        im.thumbnail((max_dimension, max_dimension))
        if im.mode != "RGB":
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def image_to_base64_data_uri(path: str) -> str:
    """Return a data:image/jpeg;base64,… URI suitable for OpenAI-style vision APIs."""
    data = prepare_image_bytes(path)
    return "data:image/jpeg;base64," + base64.b64encode(data).decode()


def ocr_image(path: str) -> str:
    """Local Tesseract OCR — offline, no tokens. Returns '' on failure."""
    try:
        import pytesseract

        with Image.open(path) as im:
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            text = pytesseract.image_to_string(im)
        text = (text or "").strip()
        if text:
            logger.info("Tesseract OCR extracted %d chars from %s", len(text), path)
        return text
    except Exception as e:
        logger.error("Tesseract OCR failed on %s: %s", path, e)
        return ""


def _split_labeled(text: str, indices: List[int]) -> Dict[int, str]:
    """Split a vision reply on '### Image N' labels → {N: text} ('' = no text)."""
    wanted = set(indices)
    marks = [m for m in _LABEL_RE.finditer(text) if int(m.group(1)) in wanted]
    out: Dict[int, str] = {}
    for n, m in enumerate(marks):
        end = marks[n + 1].start() if n + 1 < len(marks) else len(text)
        body = text[m.end():end].strip()
        idx = int(m.group(1))
        if idx not in out:
            out[idx] = "" if _NO_TEXT_RE.match(body) else body
    return out


async def vision_extract_detailed(
    image_paths: List[str],
    prompt_topic: str = "image",
    detailed: bool = False,
    *,
    concurrency: int = 1,
    deadline: Optional[float] = None,
    chunk_timeout: Optional[float] = None,
) -> List[Tuple[int, Optional[str]]]:
    """Read images per chunk; returns ``[(index, text or None)]`` (1-based, in order).

    - Chunks of ``VISION_MAX_IMAGES_PER_CALL`` go to ``chat_vision`` (up to
      ``concurrency`` at a time); the model labels each image "Image N".
    - A failed/empty chunk falls back to Tesseract OCR for THAT chunk only.
    - ``None`` means nothing could be read from that image (never a guess).
    - ``deadline`` (``time.monotonic()`` value): chunks not finished by then
      are abandoned, everything already read is kept.
    """
    from llm.provider import chat_vision  # lazy: avoids import cycles

    n = len(image_paths)
    if not n:
        return []
    max_per_call = max(1, int(os.getenv("VISION_MAX_IMAGES_PER_CALL", "4")))
    texts: List[Optional[str]] = [None] * n
    chunks = [(s, image_paths[s:s + max_per_call]) for s in range(0, n, max_per_call)]
    sem = asyncio.Semaphore(max(1, concurrency))

    def out_of_time() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    async def ocr_into(idx: int, path: str) -> None:
        if VISION_STORE_FALLBACK_TO_OCR and not out_of_time():
            texts[idx - 1] = (await asyncio.to_thread(ocr_image, path)) or None

    async def run_chunk(start: int, chunk: List[str], number: int) -> None:
        idxs = list(range(start + 1, start + len(chunk) + 1))
        async with sem:
            if out_of_time():
                logger.warning("Vision chunk %d/%d skipped: deadline reached", number, len(chunks))
                return
            text = ""
            try:
                uris = [await asyncio.to_thread(image_to_base64_data_uri, p) for p in chunk]
                system = (
                    "You extract ALL readable information from the provided image/s. "
                    "Images often contain diagrams, boxes, bullet lists and schemas. "
                    "Transcribe every piece of text, then add a short section describing "
                    "any diagrams/relationships you can infer. Preserve bullet structure "
                    "with '-' lines. Be exhaustive, do not paraphrase away details. "
                    "Label every image: start its section with a line exactly like "
                    f"'### Image {idxs[0]}' using the image numbers given in the request, "
                    "in order. If an image has no readable text, write '(no text)' under its label."
                )
                if detailed:
                    system += (
                        " Then produce a DETAILED ANALYSIS: main topic, every key "
                        "fact/number, relationships between elements, and practical "
                        "takeaways — as deep as a well-researched note."
                    )
                numbering = (
                    f"This is Image {idxs[0]}." if len(idxs) == 1
                    else f"The images are numbered Image {idxs[0]} to Image {idxs[-1]}, in the order attached."
                )
                prompt = (
                    f"Extract the complete content from this {prompt_topic} as structured "
                    "Markdown. Keep the labels of boxes/diagrams and their grouping. "
                    + numbering
                )
                limits = [t for t in (
                    None if deadline is None else deadline - time.monotonic(), chunk_timeout
                ) if t is not None]
                result = await asyncio.wait_for(
                    chat_vision(system, prompt, uris), min(limits) if limits else None
                )
                text = result[0].strip() if result else ""
            except asyncio.TimeoutError:
                logger.warning("Vision chunk %d/%d timed out", number, len(chunks))
            except Exception as e:
                logger.error("Vision extraction failed (chunk %d/%d): %s", number, len(chunks), e)

            if not text:  # failed or empty chunk → OCR for this chunk only
                for i, p in zip(idxs, chunk):
                    await ocr_into(i, p)
                return
            logger.info(
                "Vision LLM extracted %d chars from %d image(s) (chunk %d/%d)",
                len(text), len(chunk), number, len(chunks),
            )
            parsed = _split_labeled(text, idxs)
            if not parsed:  # model ignored the labels
                texts[idxs[0] - 1] = text
                for i in idxs[1:]:
                    texts[i - 1] = f"(read together with Image {idxs[0]} above)"
                return
            for i, p in zip(idxs, chunk):
                if i in parsed:
                    texts[i - 1] = parsed[i] or None
                else:  # the model skipped this image → try OCR on it
                    await ocr_into(i, p)

    await asyncio.gather(*(run_chunk(s, c, k) for k, (s, c) in enumerate(chunks, 1)))
    return [(i, t) for i, t in enumerate(texts, 1)]


async def vision_extract(
    image_paths: List[str],
    prompt_topic: str = "image",
    detailed: bool = False,
) -> Optional[str]:
    """Best-effort transcription of one or more images into structured text.

    - Tries ``chat_vision`` (LLM capable of image input; free tiers → paid
      Gemini fallback) first. Sets larger than ``VISION_MAX_IMAGES_PER_CALL``
      are processed in chunks and merged; each failed chunk falls back to
      Tesseract OCR on its own images.
    - Several images are labelled "Image 1", "Image 2", … in order; images
      nothing could be read from say so explicitly.
    Returns combined text ('' if everything failed) — callers surface a
    meaningful error if even OCR produced nothing.
    """
    results = await vision_extract_detailed(image_paths, prompt_topic, detailed)
    if not any(t for _, t in results):
        return ""
    if len(results) == 1:
        return results[0][1]
    return "\n\n".join(
        f"## Image {i}\n{t or '(no text could be read)'}" for i, t in results
    )
