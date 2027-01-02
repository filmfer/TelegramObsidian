"""Video handling: platform-link transcripts (YouTube) + uploaded-video audio.

- YouTube links: free caption/transcript API + oEmbed metadata (no key needed)
- Uploaded videos: ffmpeg extracts the audio track for transcription.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

_YT_PATTERNS = (
    r"(?:youtube\.com/watch\?(?:[^#]*&)?v=)([\w\-]{11})",
    r"(?:youtu\.be/)([\w\-]{11})",
    r"(?:youtube\.com/shorts/)([\w\-]{11})",
    r"(?:(?:m|music)\.youtube\.com/watch\?(?:[^#]*&)?v=)([\w\-]{11})",
    r"(?:youtube\.com/(?:embed|live|v)/)([\w\-]{11})",
)

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )
}


def is_youtube_url(url: str) -> bool:
    return any(re.search(p, url) for p in _YT_PATTERNS)


def extract_youtube_id(url: str) -> Optional[str]:
    for p in _YT_PATTERNS:
        m = re.search(p, url)
        if m:
            return m.group(1)
    return None


def fetch_youtube_metadata(video_id: str) -> Dict[str, Any]:
    """Title + channel via YouTube's public oEmbed endpoint (no key)."""
    try:
        r = httpx.get(
            "https://www.youtube.com/oembed",
            params={
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "format": "json",
            },
            headers=UA,
            timeout=15,
        )
        r.raise_for_status()
        d = r.json()
        return {"title": d.get("title", ""), "author": d.get("author_name", "")}
    except Exception as e:
        logger.warning(f"oEmbed metadata failed: {e}")
        return {}


def fetch_youtube_transcript(video_id: str) -> Optional[str]:
    """
    Fetch captions for a YouTube video (free, no key).
    Layer 1: youtube-transcript-api (fast, but blocked from datacenter IPs).
    Layer 2: yt-dlp subtitles download (different request path, bypasses
             the datacenter block for most videos).
    Returns plain text or None. Sync — call via asyncio.to_thread.
    """
    # Layer 1 — youtube-transcript-api
    text = _transcript_yt_api(video_id)
    if text:
        return text
    # Layer 2 — yt-dlp subtitles (works from VPS/datacenter IPs)
    text = _fetch_transcript_ytdlp(video_id)
    if text:
        logger.info(f"YouTube subtitles via yt-dlp for {video_id}: {len(text)} chars")
        return text
    logger.warning(f"YouTube transcript unavailable for {video_id}")
    return None


Cues = List[Tuple[float, str]]


def fetch_youtube_cues(video_id: str) -> Optional[Cues]:
    """Like fetch_youtube_transcript, but as (start_seconds, text) cues."""
    return _snippets_yt_api(video_id) or _cues_ytdlp(video_id)


def _join_cues(cues: Optional[Cues]) -> Optional[str]:
    return " ".join(t for _, t in cues or []).strip() or None


def _transcript_yt_api(video_id: str) -> Optional[str]:
    return _join_cues(_snippets_yt_api(video_id))


def _snippets_yt_api(video_id: str) -> Optional[Cues]:
    """youtube-transcript-api captions.

    Fallback order: manual captions in preferred languages → any available
    manual captions → auto-generated captions → automatic translation to EN.
    """
    try:
        from youtube_transcript_api import YouTubeTranscriptApi

        api = YouTubeTranscriptApi()
        preferred = ["en", "en-US", "pt", "pt-BR"]
        try:
            fetched = api.fetch(video_id, languages=preferred)
        except Exception:
            try:
                listing = list(api.list(video_id))
            except Exception:
                return None
            if not listing:
                return None
            # manual captions first, then auto-generated
            manual = [t for t in listing if getattr(t, "is_generated", False) is False]
            candidates = (manual or listing)[:3]
            fetched = None
            for t in candidates:
                try:
                    fetched = t.fetch()
                    break
                except Exception as inner:
                    logger.debug("caption track %s failed: %s", t.language_code, inner)
            if fetched is None:
                # last resort: translate the first available track to EN
                for t in listing[:2]:
                    try:
                        fetched = t.translate("en").fetch()
                        break
                    except Exception as inner:
                        logger.debug("translate %s failed: %s", t.language_code, inner)
            if fetched is None:
                return None

        cues = [(float(snip.start), snip.text.replace("\n", " ").strip())
                for snip in fetched]
        return [c for c in cues if c[1]] or None
    except Exception as e:
        logger.warning(f"YouTube transcript-api failed for {video_id}: {e}")
        return None


def _fetch_transcript_ytdlp(video_id: str, proxy: Optional[str] = None) -> Optional[str]:
    return _join_cues(_cues_ytdlp(video_id, proxy))


def _cues_ytdlp(video_id: str, proxy: Optional[str] = None) -> Optional[Cues]:
    """
    Layer 2 — download subtitles with yt-dlp (writesubtitles + writeautomaticsub,
    skip_download=True) and parse them out. Uses a different request path to
    YouTube than youtube-transcript-api, so it usually works when that is
    blocked from datacenter IPs. No duration limit (works for 90-min videos).
    """
    video_url = f"https://www.youtube.com/watch?v={video_id}"

    try:
        import yt_dlp

        ydl_opts = {"skip_download": True, "noplaylist": True}
        if proxy:
            ydl_opts["proxy"] = proxy
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
    except Exception as e:
        logger.warning(f"yt-dlp info for {video_id} failed: {e}")
        return None

    subtitles = info.get("subtitles") or {}
    auto_subs = info.get("automatic_captions") or {}
    # manual captions take priority — auto must NOT override them
    full_map = {**auto_subs, **subtitles}
    track = None
    preferred = ("en", "en-US", "en-GB", "pt", "pt-BR")
    for p in preferred:
        if p in full_map:
            track = full_map[p][-1]  # last is usually vtt/srt
            break
    if track is None:
        for key in ("en", "pt"):
            if key in full_map:
                track = full_map[key][0]
                break
    if track is None and full_map:
        track = next(iter(full_map.values()))[0]

    url = track.get("url") if track else None
    if url:
        return _fetch_vtt_cues(url, proxy)
    return None


def _fetch_and_parse_vtt(url: str, proxy: Optional[str] = None) -> Optional[str]:
    """Download a VTT/SRT transcript URL and strip timestamps/tags."""
    return _join_cues(_fetch_vtt_cues(url, proxy))


def _fetch_vtt_cues(url: str, proxy: Optional[str] = None) -> Optional[Cues]:
    try:
        extra = {"proxy": proxy} if proxy else {}
        r = httpx.get(url, headers=UA, timeout=60, **extra)
        r.raise_for_status()
        raw = r.text
    except Exception as e:
        logger.warning(f"Could not fetch subtitle URL: {e}")
        return None
    return _parse_vtt_cues(raw) or None


def _parse_vtt_cues(raw: str) -> Cues:
    """(start, text) cues, without the rolling repeats of auto-captions."""
    stamp = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})\s*-->")
    lines = [line.strip() for line in raw.splitlines()]
    cues: Cues = []
    start, previous = None, ""
    for i, line in enumerate(lines):
        m = stamp.match(line)
        if m:
            h, mins, secs, ms = (int(g or 0) for g in m.groups())
            start = h * 3600 + mins * 60 + secs + ms / 1000
            continue
        if start is None or not line or line.startswith("NOTE"):
            continue
        if line.isdigit() and i + 1 < len(lines) and stamp.match(lines[i + 1]):
            continue  # SRT index
        line = re.sub(r"<[^>]+>", "", line)
        line = line.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
        line = line.replace("&nbsp;", " ").strip()
        if line and line != previous:
            cues.append((start, line))
            previous = line
    return cues


def download_youtube_audio(video_id: str, dest_mp3: str, proxy: Optional[str] = None) -> Optional[str]:
    """
    Layer 3 — download just the audio track of a video (best free fallback
    for videos with no subtitles). The native container is kept, so the real
    path of the downloaded file is returned (None on failure / live stream).
    """
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    dest = Path(dest_mp3)

    def refuse_live(info, *, incomplete=False):
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            return "live streams are not supported"
        return None

    try:
        import yt_dlp

        opts = {
            "format": "worstaudio[abr>=48]/bestaudio/best",
            "outtmpl": str(dest.with_suffix("")) + ".%(ext)s",
            "noplaylist": True,
            "match_filter": refuse_live,
        }
        if proxy:
            opts["proxy"] = proxy
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([video_url])
        for path in sorted(dest.parent.glob(f"{dest.stem}.*")):
            if path.suffix not in (".part", ".ytdl") and path.stat().st_size > 0:
                return str(path)
    except Exception as e:
        logger.warning(f"yt-dlp audio download failed for {video_id}: {e}")
    return None


def extract_audio_track(video_path: str, out_mp3: str) -> str:
    """
    Extract the audio track from a video file using ffmpeg (sync — run in a thread).
    Returns path to the mp3. Raises RuntimeError on failure.
    """
    import subprocess

    cmd = [
        "ffmpeg", "-y", "-i", video_path, "-vn",
        "-acodec", "libmp3lame", "-b:a", "64k", out_mp3,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except FileNotFoundError:
        raise RuntimeError("ffmpeg is not installed on the host/container.")

    if proc.returncode != 0:
        tail = (proc.stderr or "")[-300:]
        raise RuntimeError(f"ffmpeg failed: {tail}")

    if Path(out_mp3).stat().st_size == 0:
        raise RuntimeError("ffmpeg produced an empty audio track.")
    return out_mp3