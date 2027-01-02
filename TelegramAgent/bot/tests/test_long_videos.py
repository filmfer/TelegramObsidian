#!/usr/bin/env python3
"""Offline tests for long videos (llm/video_summarizer.py + video jobs in bot.py).

No network, no ffmpeg: the LLM, yt-dlp, ffmpeg and Whisper are faked.

Run:
    cd TelegramAgent/bot && .venv/bin/python tests/test_long_videos.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test:token")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.pop("VIDEO_PART_MINUTES", None)
os.environ.pop("VIDEO_PART_MAX_MB", None)
os.environ["OBSIDIAN_VAULT_PATH"] = tempfile.mkdtemp(prefix="agent_test_vault_")
os.environ["DEDUP_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="agent_test_db_"), "agent.db")

import bot  # noqa: E402
from llm import video_summarizer as vs  # noqa: E402
from llm.provider import AllProvidersFailedError  # noqa: E402
from parsers import audio_parser as ap  # noqa: E402
from parsers import video_parser as vp  # noqa: E402

failures = 0


def check(name: str, cond: bool) -> None:
    global failures
    print(("✅" if cond else "❌"), name)
    if not cond:
        failures += 1


def cues(minutes: int):
    return [(float(s), f"cue{s}.") for s in range(0, minutes * 60, 10)]


FINAL = ('META_JSON: {"title": "🎬 Long", "category": "ai", "tags": ["video"]}\n\n'
         "## 📌 Overall summary\nOVERALL")


def fake_chat(calls, fail_part=0, fail_final=False, fail_all=False, max_chars=0):
    async def chat(system, user, max_tokens=0, max_wait=0.0):
        calls.append((system, user))
        if fail_all or (fail_part and f"part {fail_part} of" in system):
            raise AllProvidersFailedError("boom")
        if max_chars and len(user) > max_chars:
            raise AllProvidersFailedError("big", too_large=True)
        if "summaries of consecutive parts" in system:
            if fail_final:
                raise AllProvidersFailedError("final")
            return FINAL, {}
        if "You are given part " in system:
            return f"SUMMARY {len(calls)}", {}
        return FINAL, {}
    return chat


def run_summary(parts, **kw):
    calls = []
    with patch.object(vs, "chat", fake_chat(calls, **kw)):
        note = asyncio.run(vs.summarize_video({"title": "My video"}, parts, "ai"))
    return note, calls


# ------------------------------------------------------------------ split ---
parts = vs.split_parts(cues(65))
check("65 minutes → 4 parts", len(parts) == 4)
check("boundaries at 20 min", [p.start for p in parts] == [0, 1200, 2400, 3600]
      and parts[0].end == 1200 and parts[-1].end is None)
check("61 minutes → 3 parts (merged tail)", len(vs.split_parts(cues(61))) == 3)
check("text kept exactly once",
      " ".join(p.text for p in parts) == " ".join(t for _, t in cues(65)))
check("long audio cue tail is not merged without duration",
      len(vs.split_parts([(0, "a"), (1200, "b")])) == 2)
check("short tail merged with duration",
      len(vs.split_parts([(0, "a"), (1200, "b")], duration=1260)) == 1)
os.environ["VIDEO_PART_MINUTES"] = "-1"
check("invalid VIDEO_PART_MINUTES → default", ap.video_part_minutes() == 20)
del os.environ["VIDEO_PART_MINUTES"]
plain = " ".join(f"Sentence number {i}." for i in range(3000))
tp = vs.split_parts(plain)
check("plain text split on sentences",
      len(tp) > 2 and all(len(p.text) <= 18000 and p.text.endswith(".") for p in tp)
      and " ".join(p.text for p in tp) == plain and tp[0].start is None)
check("text without boundaries still advances",
      "".join(p.text for p in vs.split_parts("x" * 40000)) == "x" * 40000)

# -------------------------------------------------------------- summarize ---
note, calls = run_summary(vs.split_parts(cues(10)))
check("short video → one chat call", len(calls) == 1 and note["parts_total"] == 1)

note, calls = run_summary(parts)
body = note["content"]
check("long video → n+1 calls", len(calls) == 5 and note["parts_ok"] == 4)
check("note order: overall, parts, full transcript",
      body.index("OVERALL") < body.index("## Part 1 (0:00–20:00)")
      < body.index("## Part 4 (1:00:00–end)") < body.index("## Full transcript")
      < body.index("### Part 1 (0:00–20:00)"))
check("full transcript complete", all(p.text in body for p in parts))

note, calls = run_summary(parts, fail_part=2)
check("one failed part does not stop the others",
      note["parts_ok"] == 3 and "summary of this part is missing" in note["content"]
      and parts[1].text in note["content"])

note, calls = run_summary(parts, fail_final=True)
check("failed final call → note from part summaries",
      note["title"] == "My video" and note["category"] == "uncategorized"
      and "SUMMARY 1" in note["content"])

try:
    run_summary(parts, fail_all=True)
    check("all parts failing raises", False)
except AllProvidersFailedError:
    check("all parts failing raises", True)

big = vs.Part(1, 0, 1200, "word " * 3000)
note, calls = run_summary([big, vs.Part(2, 1200, None, "end.")], max_chars=10000)
check("too_large part is halved and retried", note["parts_ok"] == 2 and len(calls) == 5)
note, calls = run_summary([big], max_chars=10000)
check("too_large single call falls back to pieces", note["parts_ok"] == 1 and len(calls) == 5)

# -------------------------------------------------------------------- VTT ---
VTT = """WEBVTT
Kind: captions

00:00:00.000 --> 00:00:02.000 align:start
 
hello<00:00:00.400><c> there</c>

00:00:02.000 --> 00:00:02.010
hello there
 

01:00:02.010 --> 01:00:04.000
hello there
general kenobi
"""
check("VTT cues with timestamps, duplicates removed",
      vp._parse_vtt_cues(VTT) == [(0.0, "hello there"), (3602.01, "general kenobi")])


# ---------------------------------------------------------- audio download ---
class FakeYDL:
    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def download(self, urls):
        if not self.opts["match_filter"]({"is_live": LIVE}):
            Path(self.opts["outtmpl"].replace("%(ext)s", "webm")).write_bytes(b"audio")


with patch.dict(sys.modules, {"yt_dlp": SimpleNamespace(YoutubeDL=FakeYDL)}):
    with tempfile.TemporaryDirectory() as d:
        LIVE = False
        got = vp.download_youtube_audio("abcdefghijk", os.path.join(d, "audio.mp3"))
        check("native audio extension found", got == os.path.join(d, "audio.webm"))
    with tempfile.TemporaryDirectory() as d:
        LIVE = True
        check("live stream refused",
              vp.download_youtube_audio("abcdefghijk", os.path.join(d, "audio.mp3")) is None)

# ---------------------------------------------------------------- segments ---
made = []


def fake_split(path, seconds, out_dir):
    made.clear()
    for i in range(3):
        p = Path(out_dir) / f"seg_{i:03d}.mp3"
        p.write_bytes(b"x")
        made.append(str(p))
    return list(made)


async def fake_groq(path, language=None):
    if path.endswith("001.mp3"):
        raise ap.TranscriptionError("groq down")
    return "text " + Path(path).stem


def fake_local(path, language=None):
    raise ap.TranscriptionError("local down")


with tempfile.NamedTemporaryFile(suffix=".mp3") as f, \
        patch.object(ap, "audio_duration_seconds", return_value=3600), \
        patch.object(ap, "split_audio_segments", fake_split), \
        patch.object(ap, "transcribe_audio", fake_groq), \
        patch.object(ap, "transcribe_audio_local", fake_local):
    out = asyncio.run(ap.transcribe_audio_parts(f.name))
    check("failed segment gets a placeholder, others kept",
          out == [(0, "text seg_000"), (1200, ap.PART_FAILED), (2400, "text seg_002")])
    check("segment temp files removed", made and not any(os.path.exists(p) for p in made))
    with patch.object(ap, "transcribe_audio", AsyncMock(side_effect=ap.TranscriptionError("x"))):
        try:
            asyncio.run(ap.transcribe_audio_parts(f.name))
            check("all segments failing raises", False)
        except ap.TranscriptionError:
            check("all segments failing raises", True)


# ---------------------------------------------------------------- bot jobs ---
def fake_update(video):
    replies, edits = [], []

    async def reply_text(text, **kw):
        replies.append(text)

        async def edit_text(t):
            edits.append(t)

        return SimpleNamespace(edit_text=edit_text)

    message = SimpleNamespace(video=video, document=None, caption="", reply_text=reply_text)
    update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=1))
    return update, replies, edits


async def run_upload(video):
    tasks = []
    context = SimpleNamespace(user_data={}, application=SimpleNamespace(
        create_task=lambda coro, update=None: tasks.append(asyncio.ensure_future(coro))))
    update, replies, edits = fake_update(video)
    await bot.handle_video(update, context)
    await asyncio.gather(*tasks)
    return replies, edits


async def download(dest):  # PTB takes a FILE path
    p = Path(dest)
    p.write_bytes(b"same video bytes")
    return p


video = SimpleNamespace(
    file_size=1024, file_name="clip.mp4", file_unique_id="u1",
    get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download)),
)
bot.init_db()
written = []
real_write = bot.write_note_to_vault


def counting_write(note):
    written.append(note)
    return real_write(note)


with patch.object(bot, "_rate_limited_reply", AsyncMock(return_value=False)), \
        patch.object(bot, "extract_audio_track", lambda src, out: out), \
        patch.object(bot, "audio_duration_seconds", return_value=3900), \
        patch.object(bot, "transcribe_audio_parts", AsyncMock(return_value=cues(65))), \
        patch.object(bot, "write_note_to_vault", counting_write), \
        patch.object(vs, "chat", fake_chat([], fail_part=2)):
    replies, edits = asyncio.run(run_upload(video))
    check("long upload writes exactly one note", len(written) == 1)
    check("final message reports parts", edits[-1].endswith("3 of 4 parts summarized"))
    replies, edits = asyncio.run(run_upload(video))
    check("duplicate upload rejected",
          len(written) == 1 and any("already saved" in r for r in replies))
    replies, _ = asyncio.run(run_upload(SimpleNamespace(file_size=30 * 1024 * 1024)))
    check("over-20-MB message",
          "lets bots" in replies[0] and "under 20 MB" in replies[0])


async def youtube():
    update, _, edits = fake_update(None)
    status = bot.StatusMessage(await update.message.reply_text("…"))
    await bot._youtube_job(update, SimpleNamespace(user_data={}),
                           "https://youtu.be/abcdefghijk", "abcdefghijk",
                           "summarize", "fp-yt", status)
    return edits


written.clear()
with patch.object(bot, "fetch_youtube_metadata", return_value={"title": "T", "author": "C"}), \
        patch.object(bot, "fetch_youtube_cues", return_value=cues(65)), \
        patch.object(bot, "_fetch_thumbnail", AsyncMock(return_value="")), \
        patch.object(bot, "write_note_to_vault", counting_write), \
        patch.object(vs, "chat", fake_chat([])):
    edits = asyncio.run(youtube())
    check("long YouTube video → one note with link and full transcript",
          len(written) == 1 and written[0]["content"].startswith("🔗 https://youtu.be/")
          and "cue3890." in written[0]["content"] and "parts_ok" not in written[0]
          and edits[-1].endswith("4 of 4 parts summarized"))

# ---- file-size rule, repeated sends, Gemini on the YouTube link ----
import httpx  # noqa: E402
import parsers.youtube_gemini as yg  # noqa: E402

MB = 1024 * 1024
check("18 MB short video → two parts", ap.video_part_seconds(18 * MB, 180) == 90
      and len(vs.split_parts([(0, "a"), (90, "b")], 180, 90)) == 2)
check("small short video is not split", ap.video_part_seconds(5 * MB, 180) == 1200)
check("20-minute rule still wins for long small files", ap.video_part_seconds(5 * MB, 4000) == 1200)


async def twice():
    gate = asyncio.Event()

    async def slow():
        await gate.wait()

    job = asyncio.ensure_future(bot._once("k", slow()))
    await asyncio.sleep(0)
    busy = "k" in bot._videos_running
    bot._videos_running.add("fp-busy")
    update, replies, _ = fake_update(None)
    with patch.object(bot, "compute_url_fingerprint", return_value="fp-busy"):
        await bot._process_youtube(update, SimpleNamespace(user_data={}), "https://youtu.be/abcdefghijk")
    bot._videos_running.discard("fp-busy")
    gate.set()
    await job
    return busy, "k" not in bot._videos_running, replies


busy, freed, replies = asyncio.run(twice())
check("same video sent twice is processed once", busy and freed and replies == [bot.VIDEO_BUSY_TEXT])
check("ranges: 65 min → 4, 61 min → 3, exact end", len(yg._ranges(3900, 1200)) == 4
      and yg._ranges(3660, 1200)[-1] == (2400, 3660) and yg._ranges(300, 1200) == [(0, 300)])

posts = []


async def fake_post(client, model, method, body):
    posts.append((model, method, body))
    if method == "countTokens":
        return httpx.Response(200, json={"promptTokensDetails": [
            {"modality": "VIDEO", "tokenCount": 5}, {"modality": "AUDIO", "tokenCount": 3000 * 32}]})
    start = body["contents"][0]["parts"][0]["videoMetadata"]["startOffset"]
    if start == "1200s" and model == yg.MODELS[0]:
        return httpx.Response(200, json={"candidates": [
            {"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "loop loop"}]}}]})
    if start == "2400s":
        return httpx.Response(400, json={})
    return httpx.Response(200, json={"candidates": [
        {"finishReason": "STOP", "content": {"parts": [{"text": f"[0:01] said at {start}"}]}}]})


with patch.object(yg, "_post", fake_post), patch.dict(os.environ, {"GEMINI_API_KEY": "x"}):
    got = asyncio.run(yg.transcribe_youtube("abcdefghijk"))
check("Gemini: parts in order, timestamps removed, cut-off reply retried, failure marked",
      got == ([(0, "said at 0s"), (1200, "said at 1200s"), (2400, ap.PART_FAILED)], 3000, 1200))


async def blocked(client, model, method, body):
    return httpx.Response(400, json={})


with patch.object(yg, "_post", blocked), patch.dict(os.environ, {"GEMINI_API_KEY": "x"}):
    check("Gemini: private or missing video → None", asyncio.run(yg.transcribe_youtube("abcdefghijk")) is None)

print("\n🎉 ALL LONG VIDEO TESTS PASSED" if failures == 0 else f"\n💥 {failures} FAILURES")
sys.exit(1 if failures else 0)
