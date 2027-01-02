"""Transcribe public YouTube videos through the Gemini API.

YouTube refuses caption and audio downloads from datacenter addresses (the
VPS). The Gemini API accepts a public YouTube link directly, also for a time
range, so long videos are transcribed part by part without any download.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from parsers.audio_parser import PART_FAILED, video_part_seconds

logger = logging.getLogger(__name__)

_API = "https://generativelanguage.googleapis.com/v1beta/models/"
MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")  # free tier, fastest first
AUDIO_TOKENS_PER_SECOND = 32  # fixed rate, so a token count gives the exact length
MIN_TAIL_SECONDS = 120
CONCURRENCY = 2
TIMEOUT = 120
RATE_LIMIT_WAIT = 30
_FPS = 0.1  # the speech matters, not the picture: keeps token use low
_PROMPT = (
    "Transcribe everything that is said in this video segment, word for word, in the "
    "original language. Break the text into paragraphs. No timestamps, no comments. "
    "Output only the transcript. If nobody speaks, output exactly: (no speech)"
)
_STAMP = re.compile(r"^\s*\[?\d{1,3}(?::\d{2}){1,2}\]?\s*", re.M)


def _video_part(video_id: str, start: Optional[int] = None, end: Optional[int] = None) -> Dict[str, Any]:
    meta: Dict[str, Any] = {"fps": _FPS}
    if end is not None:
        meta.update(startOffset=f"{start}s", endOffset=f"{end}s")
    return {"fileData": {"fileUri": f"https://www.youtube.com/watch?v={video_id}"},
            "videoMetadata": meta}


async def _post(client: httpx.AsyncClient, model: str, method: str, body: dict) -> httpx.Response:
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
    return await client.post(f"{_API}{model}:{method}", json=body,
                             headers={"x-goog-api-key": key})  # header: never in a logged URL


async def _duration(client: httpx.AsyncClient, video_id: str) -> int:
    """Video length in seconds, from its audio token count (0 = not available)."""
    model = MODELS[0]
    r = await _post(client, model, "countTokens", {"generateContentRequest": {
        "model": f"models/{model}", "contents": [{"parts": [_video_part(video_id)]}]}})
    if r.status_code != 200:
        logger.warning("Gemini cannot open YouTube video %s: HTTP %s", video_id, r.status_code)
        return 0
    for d in r.json().get("promptTokensDetails", []):
        if d.get("modality") == "AUDIO":
            return round(d.get("tokenCount", 0) / AUDIO_TOKENS_PER_SECOND)
    return 0


def _ranges(duration: int, limit: int) -> List[Tuple[int, int]]:
    out = [(s, min(s + limit, duration)) for s in range(0, duration, limit)]
    if len(out) > 1 and out[-1][1] - out[-1][0] < min(MIN_TAIL_SECONDS, limit / 4):
        out[-2:] = [(out[-2][0], duration)]
    return out


async def _transcribe_range(client, video_id: str, start: int, end: int) -> Optional[str]:
    body = {
        "contents": [{"parts": [_video_part(video_id, start, end), {"text": _PROMPT}]}],
        "generationConfig": {"maxOutputTokens": 40000, "mediaResolution": "MEDIA_RESOLUTION_LOW",
                             "thinkingConfig": {"thinkingLevel": "low"}},
    }
    for attempt in (1, 2):
        limited = False
        for model in MODELS:
            try:
                r = await _post(client, model, "generateContent", body)
                if r.status_code != 200:
                    limited = limited or r.status_code in (429, 503)
                    logger.warning("Gemini transcription %s %d-%ds: HTTP %s",
                                   model, start, end, r.status_code)
                    continue
                cand = (r.json().get("candidates") or [{}])[0]
                text = "".join(p.get("text", "") for p in
                               (cand.get("content") or {}).get("parts", [])
                               if not p.get("thought"))
                text = _STAMP.sub("", text).strip()
                # Anything but STOP is cut off or stuck in a loop: try the next model.
                if text and cand.get("finishReason") == "STOP":
                    return text
                logger.warning("Gemini transcription %s %d-%ds incomplete (%s)",
                               model, start, end, cand.get("finishReason"))
            except (httpx.HTTPError, ValueError) as e:
                logger.warning("Gemini transcription %s %d-%ds: %s", model, start, end, type(e).__name__)
        if not limited or attempt == 2:
            return None
        await asyncio.sleep(RATE_LIMIT_WAIT)
    return None


async def transcribe_youtube(video_id: str, progress_cb=None) -> Optional[tuple]:
    """(cues, duration, part_seconds) with one (start, text) cue per part, or None."""
    if not video_id or not (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")):
        return None
    limit = video_part_seconds()
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            duration = await _duration(client, video_id)
        except (httpx.HTTPError, ValueError) as e:
            logger.warning("Gemini YouTube lookup failed: %s", type(e).__name__)
            return None
        if not duration:
            return None
        ranges, done = _ranges(duration, limit), 0
        sem = asyncio.Semaphore(CONCURRENCY)

        async def one(start: int, end: int) -> Optional[str]:
            nonlocal done
            async with sem:
                text = await _transcribe_range(client, video_id, start, end)
            done += 1
            if progress_cb:
                await progress_cb(f"🎙 Transcribed {done}/{len(ranges)} parts…")
            return text

        texts = await asyncio.gather(*(one(s, e) for s, e in ranges))
    if not any(texts):
        return None
    return [(s, t or PART_FAILED) for (s, _), t in zip(ranges, texts)], duration, limit
