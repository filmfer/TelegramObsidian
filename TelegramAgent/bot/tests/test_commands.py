#!/usr/bin/env python3
"""Offline tests for the command registry, /help, /status, /detail, /queue and the
queue/note bugs around them.

Run:
    cd TelegramAgent/bot && .venv/bin/python tests/test_commands.py
"""
from __future__ import annotations

import asyncio
import errno
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = tempfile.mkdtemp(prefix="cmd_test_")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test:token")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.update({
    "OBSIDIAN_VAULT_PATH": os.path.join(_TMP, "vault"),
    "DEDUP_DB_PATH": os.path.join(_TMP, "data", "agent.db"),
    "AGENT_CONFIG_PATH": os.path.join(_TMP, "data", "config.json"),
    "EMERGENCY_EXPORT_DIR": os.path.join(_TMP, "data", "export"),
    "NOTE_INDEX_PATH": os.path.join(_TMP, "data", "notes.db"),
    "STAGING_DIR": os.path.join(_TMP, "data", "staging"),
    "TELEGRAM_CHAT_ID": "42",
})

import bot  # noqa: E402
import commands_registry as reg  # noqa: E402
from llm import provider  # noqa: E402
from storage import dedup_store as ds  # noqa: E402
from storage import note_index  # noqa: E402
from storage.emergency_export import export_root  # noqa: E402

CHAT = 42
failures = 0


def check(name, cond):
    global failures
    failures += not cond
    print(f"{'✅' if cond else '❌'} {name}")


def fake_update(text="", chat=CHAT, **media):
    """A message update; `replies` collects sent and edited texts, `markups` keyboards."""
    replies, markups = [], []

    async def edit_text(t, reply_markup=None, **kw):
        replies.append(t)

    async def reply_text(t, reply_markup=None, **kw):
        replies.append(t)
        markups.append(reply_markup)
        return SimpleNamespace(edit_text=edit_text, message_id=len(replies))

    fields = dict(text=text, caption=None, document=None, photo=[], video=None,
                  media_group_id=None, reply_text=reply_text)
    fields.update(media)
    message = SimpleNamespace(**fields)
    update = SimpleNamespace(message=message, effective_message=message,
                             effective_chat=SimpleNamespace(id=chat),
                             effective_user=SimpleNamespace(id=chat))
    return update, replies, markups


def button(data, chat=CHAT):
    """A button press: update.message is None, like in Telegram."""
    update, replies, markups = fake_update(chat=chat)

    async def edit(t=None, reply_markup=None, **kw):
        replies.append(t)
        markups.append(reply_markup)

    update.callback_query = SimpleNamespace(
        data=data, answer=AsyncMock(), edit_message_text=edit,
        edit_message_reply_markup=AsyncMock())
    update.message = None
    return update, replies, markups


def ctx(*args):
    return SimpleNamespace(user_data={}, args=list(args), bot_data={})


def buttons(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row] if markup else []


def handlers():
    found = []
    bot.register_commands(SimpleNamespace(add_handler=found.append))
    return found


def run(coro):
    return asyncio.run(coro)


# ---- registry and /help ----

def test_registry_matches_handlers():
    registered = [c for h in handlers() for c in h.commands]
    declared = [n for c in reg.COMMANDS for n in (c.name, *c.aliases)] + list(reg.HIDDEN)
    check("no command registered twice", len(registered) == len(set(registered)))
    check("handlers == visible commands + declared aliases", sorted(registered) == sorted(declared))
    by_name = {c: h for h in handlers() for c in h.commands}
    check("aliases share their command's handler",
          all(by_name[a].callback is by_name[c.name].callback
              for c in reg.COMMANDS for a in c.aliases))
    check("slow commands do not block", all(not by_name[n].block for n in ("status", "export", "dashboard")))
    check("menu descriptions fit Telegram", all(0 < len(c.description) <= 256 for c in reg.COMMANDS))
    order = [(list(reg.SECTIONS).index(c.section), c.name) for c in reg.COMMANDS]
    check("sections in order, names alphabetical", order == sorted(order))


def test_menu():
    app = SimpleNamespace(job_queue=None, bot=SimpleNamespace(set_my_commands=AsyncMock()))
    with patch.object(bot, "_maybe_send_disk_alert", AsyncMock()):
        run(bot.post_init(app))
        sent = [c.command for c in app.bot.set_my_commands.await_args.args[0]]
        check("menu lists the visible commands only", sent == [c.name for c in reg.COMMANDS])
        app.bot.set_my_commands = AsyncMock(side_effect=RuntimeError("no network"))
        run(bot.post_init(app))
    check("menu failure does not stop startup", True)


def test_help():
    update, replies, _ = fake_update("/help")
    run(bot.help_command(update, ctx()))
    text = replies[0]
    check("one message under 4096 characters", len(replies) == 1 and len(text) < 4096)
    check("every command listed", all(f"\n/{c.name} — " in text for c in reg.COMMANDS))
    positions = [text.index(t) for t in reg.SECTIONS.values()]
    check("sections in order", positions == sorted(positions))
    older = next(line for line in text.splitlines() if line.startswith("Older names still work:"))
    check("older names on one line",
          all(f"/{a}" in older for c in reg.COMMANDS for a in c.aliases) and "/start" not in older)
    update, replies, _ = fake_update("/help ask")
    run(bot.help_command(update, ctx("ask")))
    check("/help ask explains it", "Usage: /ask" in replies[0] and "Example: /ask" in replies[0])
    check("/help resolves aliases", "/status" in reg.command_help("/vaultsync"))
    check("unknown name gets a hint", "/help" in reg.command_help("nope"))
    update, replies, _ = fake_update("/start")
    run(bot.start_command(update, ctx()))
    check("/start is short and points to /help",
          len(replies[0].splitlines()) <= 8 and "/help" in replies[0])


# ---- /status ----

def status(text="/status", chat=CHAT, **patches):
    update, replies, _ = fake_update(text, chat=chat)
    with patch.multiple(bot, **{"_vault_mounted": lambda: True,
                               "_server_disk": lambda: ("50.0 GB free", False), **patches}):
        run(bot.status_command(update, ctx()))
    return replies


def test_status_healthy():
    bot.init_db()
    ds.record_processed("fp-status", "text", "x", "AI/a.md")
    replies = status()
    out = replies[-1]
    check("one message, edited when done", len(replies) == 2)
    check("healthy verdict", "All good" in out and "❌" not in out)
    check("saved notes and last time shown", "last 24 h: " in out and "(last: " in out)
    check("index still filling before the first pass", "still filling" in out)
    check("no probe left behind", not list(Path(bot.VAULT_PATH).glob(".status_probe_*")))
    with patch.object(bot, "_last_index_sync", {"errors": 0}):
        check("index note gone after the pass", "still filling" not in status()[-1])
    check("/syncstatus force explains itself", "nothing needs to be forced" in status("/syncstatus force")[-1])
    check("other chats are told", status(chat=7) == ["This command is only for the owner."])
    hazard = Path(bot.VAULT_PATH, "secrets")
    hazard.mkdir()
    out = status()[-1]
    check("risky folder reported", "secrets" in out and "1 problem" in out)
    hazard.rmdir()


def test_status_hanging_mount():
    def hang():
        time.sleep(0.6)

    ticks = []

    async def main():
        update, replies, _ = fake_update("/status")

        async def ticker():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.02)

        t = asyncio.ensure_future(ticker())
        started = time.monotonic()
        await bot.status_command(update, ctx())
        first = time.monotonic() - started
        await bot.status_command(update, ctx())  # joins the stuck probe
        t.cancel()
        return replies, first

    calls = []

    def probe():
        calls.append(1)
        hang()

    with patch.object(bot, "STATUS_CHECK_TIMEOUT", 0.1), patch.object(bot, "_write_probe", probe), \
            patch.object(bot, "_vault_mounted", lambda: True):
        replies, first = run(main())
    out = replies[-1]
    check("hanging mount reported", "Write test: not responding" in out and "systemctl restart rclone-mount" in out)
    check("answered within the limit", first < 0.5)
    check("bot keeps running meanwhile", len(ticks) > 4)
    check("stuck probe not started twice", len(calls) == 1)


def test_status_read_only():
    def read_only():
        raise OSError(errno.EROFS, "Read-only file system")

    out = status(_write_probe=read_only)[-1]
    check("read-only vault reported", "Write test: failed" in out and "Read-only" in out and "problem" in out)
    check("recreate hint", "docker compose up -d --force-recreate" in out)
    check("unmounted reported", "NOT mounted" in status(_vault_mounted=lambda: False)[-1])


# ---- /detail ----

def test_detail():
    update, replies, markups = fake_update("/detail")
    run(bot.detail_command(update, ctx()))
    check("six level buttons", buttons(markups[0]) == [f"det:{n}" for n in bot.DETAIL_CHOICES]
          and len(buttons(markups[0])) == 6)
    update, _, _ = fake_update("/detail precise")
    run(bot.detail_command(update, ctx("precise")))
    check("/detail precise persisted", provider.get_detail_level(CHAT) == "precise")
    check("stored in config.json", "precise" in Path(os.environ["AGENT_CONFIG_PATH"]).read_text())
    update, _, _ = fake_update("/raw@MyBot")
    run(bot.detail_command(update, ctx()))
    check("old level command sets it", provider.get_detail_level(CHAT) == "raw")
    update, replies, _ = button("det:book")
    run(bot.detail_callback(update, ctx()))
    check("button sets it", provider.get_detail_level(CHAT) == "book" and "book" in replies[0])
    check("helper reads it, default otherwise",
          bot._detail_level(update, "summarize") == "book"
          and bot._detail_level(fake_update(chat=5)[0], "summarize") == "summarize")
    update, replies, _ = fake_update("/detail nonsense")
    run(bot.detail_command(update, ctx("nonsense")))
    check("unknown level keeps the old one",
          "Unknown level" in replies[0] and provider.get_detail_level(CHAT) == "book")
    provider._save_config({})


# ---- queue ----

def queue_texts():
    return [i["content"] for i in ds.pending_list(CHAT, "text")]


def test_queue_view_and_clear():
    ds.init_db()
    ds.pending_clear(CHAT)
    update, replies, markups = fake_update("/queue")
    run(bot.queue_command(update, ctx()))
    check("empty queue has no buttons", markups[0] is None)
    for i in range(7):
        ds.pending_add(CHAT, "text", f"note {i} " + "z" * 100)
    update, replies, markups = fake_update("/queue")
    run(bot.queue_command(update, ctx()))
    preview = [line for line in replies[0].splitlines() if line.startswith("  • ")]
    check("at most 5 previews of 60 characters", len(preview) == 5 and all(len(p) == 64 for p in preview))
    check("only buttons for filled queues", buttons(markups[0]) == ["que:text", "que:clear"])
    update, replies, markups = button("que:clear")
    run(bot.queue_callback(update, ctx()))
    yes, no = buttons(markups[0])
    check("clear asks first", "Delete 7" in replies[0] and len(queue_texts()) == 7 and no == "que:no")
    ds.pending_add(CHAT, "text", "arrived later")
    update, replies, _ = button(yes)
    run(bot.queue_callback(update, ctx()))
    check("confirmed clear spares later arrivals", queue_texts() == ["arrived later"])


def test_queue_button_creates_note():
    ds.pending_clear(CHAT)
    ds.pending_add(CHAT, "text", "from a button")
    update, replies, _ = button("que:text")
    with patch.object(bot, "analyze_content", AsyncMock(return_value={"title": "Button note", "content": "body"})):
        run(bot.queue_callback(update, ctx()))
    check("button makes the note without update.message",
          any("Saved to vault" in r for r in replies) and queue_texts() == [])


def test_queue_kept_until_saved():
    ds.pending_clear(CHAT)
    ds.pending_add(CHAT, "text", "precious")
    for error in (RuntimeError("llm down"), provider.AllProvidersFailedError([])):
        update, replies, _ = fake_update("/text")
        with patch.object(bot, "analyze_content", AsyncMock(side_effect=error)), \
                patch.object(bot, "_offer_model_switch", AsyncMock()):
            run(bot.text_note_command(update, ctx()))
        check(f"kept after {type(error).__name__}", queue_texts() == ["precious"]
              and replies[-1] == "Your messages are still in the queue — try again with /text")
    update, replies, _ = fake_update("/text")
    note = {"title": "Kept", "content": "body"}
    with patch.object(bot, "analyze_content", AsyncMock(return_value=dict(note))), \
            patch.object(bot, "write_note_to_vault", lambda n: None):
        run(bot.text_note_command(update, ctx()))
    check("kept when the vault write fails", queue_texts() == ["precious"])
    with patch.object(bot, "analyze_content", AsyncMock(return_value=dict(note))):
        run(bot.text_note_command(fake_update("/text")[0], ctx()))
    check("cleared on success", queue_texts() == [])
    with patch.object(bot, "analyze_and_save", AsyncMock(return_value="duplicate")):
        ds.pending_add(CHAT, "text", "again")
        run(bot.text_note_command(fake_update("/text")[0], ctx()))
    check("cleared on duplicate", queue_texts() == [])


def audio(name):
    path = Path(_TMP, name)
    path.write_bytes(b"ogg")
    return path


def test_voice_queue_keeps_audio():
    ds.pending_clear(CHAT)
    good, bad = audio("good.oga"), audio("bad.oga")
    for p in (good, bad):
        ds.pending_add(CHAT, "voice", bot._staging_content(str(p)))

    def left():
        return [bot._staging_entry(i["content"])[0] for i in ds.pending_list(CHAT, "voice")]

    async def transcribe(path):
        if path.endswith("bad.oga"):
            raise bot.TranscriptionError("rate limit")
        return "hello"

    with patch.object(bot, "transcribe_audio", transcribe):
        with patch.object(bot, "analyze_content", AsyncMock(side_effect=RuntimeError("llm down"))):
            update, replies, _ = fake_update("/voice")
            run(bot.voice_note_command(update, ctx()))
        check("audio and files kept on failure",
              len(left()) == 2 and good.exists() and bad.exists() and replies[-1].endswith("/voice"))
        with patch.object(bot, "analyze_content", AsyncMock(return_value={"title": "V", "content": "c"})):
            run(bot.voice_note_command(fake_update("/voice")[0], ctx()))
        check("only the untranscribed audio stays",
              left() == [str(bad)] and bad.exists() and not good.exists())
        # an audio captioned /voice is queued if the note fails
        ds.pending_clear(CHAT)
        item = {"id": 0, "content": bot._staging_content(str(audio("now.oga"))), "received_at": "t"}
        with patch.object(bot, "analyze_content", AsyncMock(side_effect=RuntimeError("llm down"))):
            run(bot._process_queue("voice", fake_update()[0], ctx(), now=item))
        check("captioned audio queued after a failure", left() == [str(Path(_TMP, "now.oga"))])


# ---- video as a file, long text, single write ----

def test_video_document_routed():
    update, _, _ = fake_update(document=SimpleNamespace(mime_type="video/mp4", file_size=90 * 2**20))
    with patch.object(bot, "handle_video", AsyncMock()) as video, \
            patch.object(bot, "_rate_limited_reply", AsyncMock(return_value=False)) as limit:
        run(bot.handle_document(update, ctx()))
    check("video/* document goes to handle_video before any other check",
          video.await_count == 1 and not limit.await_count)


def test_learn_caption_routed():
    update, _, _ = fake_update(caption="/learn")
    with patch.object(bot, "learn_command", AsyncMock()) as learn:
        run(bot.handle_photo(update, ctx()))
    check("photo captioned /learn reaches /learn", learn.await_count == 1)


def test_long_text_and_single_write():
    ds.pending_clear(CHAT)
    text = "word " * 10000 + "THEVERYEND"
    ds.pending_add(CHAT, "text", text)
    seen = {}

    async def analyze(content, detail, **kw):
        seen["len"] = len(content)
        return {"title": "Long one", "content": "SUMMARY", "category": "ai"}

    real_write, real_save = bot.write_note_to_vault, bot.analyze_and_save

    def write(note):
        seen["path"] = real_write(note)
        return seen["path"]

    async def save(*a, **kw):
        seen["fingerprint"], seen["source"] = kw["fingerprint"], a[2]
        return await real_save(*a, **kw)

    update, replies, _ = fake_update("/text")
    with patch.object(bot, "analyze_content", analyze), patch.object(bot, "write_note_to_vault", write), \
            patch.object(bot, "analyze_and_save", save):
        run(bot.text_note_command(update, ctx()))
    check("analysis input cut at 40000", seen["len"] == bot.MAX_NOTE_CHARS == 40000)
    check("fingerprint from the full text",
          seen["fingerprint"] != bot.compute_text_fingerprint(seen["source"])
          and ds.check_duplicate(seen["fingerprint"]))
    rel = seen["path"]
    for label, path in (("vault note", Path(bot.VAULT_PATH, rel)), ("mirror", export_root() / rel)):
        body = path.read_text(encoding="utf-8")
        check(f"full original in the {label}", "## Full text" in body and "THEVERYEND" in body)
    check("full original in the index", bool(note_index.search(["THEVERYEND"])))
    preview = next(r for r in replies if "Saved to vault" in r)
    check("reply preview unchanged", "SUMMARY" in preview and "word word" not in preview)


# ---- /dashboard, /export ----

def test_dashboard_and_export():
    update, replies, _ = fake_update("/dashboard")
    run(bot.dashboard_command(update, ctx()))
    check("dashboard shows progress then result", len(replies) == 2 and "Dashboard" in replies[-1])
    update, replies, _ = fake_update("/export")
    run(bot.export_command(update, ctx()))
    check("export shows progress then result", len(replies) == 2 and "Export complete" in replies[-1])
    update, replies, _ = fake_update("/export", chat=7)
    run(bot.export_command(update, ctx()))
    check("export refused elsewhere", replies == ["This command is only for the owner."])


def test_attachments_keep_both():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d, "photo.jpg")
        bot.ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"one")
        first = bot._save_attachment(str(src))
        same = bot._save_attachment(str(src))
        src.write_bytes(b"another picture")
        second = bot._save_attachment(str(src))
    root = Path(bot.VAULT_PATH)
    check("same-named attachments don't overwrite each other",
          first == same and first != second and (root / first).read_bytes() == b"one"
          and (root / second).read_bytes() == b"another picture")


# ---- PR #13 review ----

def test_same_size_attachments_keep_both():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d, "scan.pdf")
        bot.ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"AAAA")
        first = bot._save_attachment(str(src))
        src.write_bytes(b"BBBB")
        second = bot._save_attachment(str(src))
    root = Path(bot.VAULT_PATH)
    check("same name and size, other content: both kept",
          first != second and (root / first).read_bytes() == b"AAAA"
          and (root / second).read_bytes() == b"BBBB")


def test_caption_keeps_saved_detail():
    from types import SimpleNamespace as NS
    seen = []

    async def job(update, context, document, caption, level, status):
        seen.append(level)

    async def save(update, context, text, level, *a, **kw):
        seen.append(level)
        return True

    async def download(media, folder, **kw):
        path = Path(folder, "pic.png")
        path.write_bytes(os.urandom(16))
        return path

    bot.set_detail_level(CHAT, "precise")
    try:
        with patch.object(bot, "_document_job", job), patch.object(bot, "analyze_and_save", save), \
                patch.object(bot, "_download_telegram_file", download), \
                patch.object(bot, "vision_extract", AsyncMock(return_value="text")), \
                patch.object(bot, "_rate_limited_reply", AsyncMock(return_value=False)):
            for mime in ("application/pdf", "image/png"):
                for caption in ("Invoice from March", "summary", None):
                    doc = NS(mime_type=mime, file_size=10, file_name="a.pdf")
                    run(bot.handle_document(fake_update(document=doc, caption=caption)[0], ctx()))
    finally:
        bot.set_detail_level(CHAT, None)
    check(f"caption without a level keeps the /detail choice, also for images ({seen})",
          seen == ["precise", "summarize", "precise"] * 2)


def test_captioned_audio_queued_first():
    ds.pending_clear(CHAT)
    path, during = audio("crash.oga"), []

    async def transcribe(p):
        during.extend(ds.pending_list(CHAT, "voice"))
        return "captioned words"

    item = {"content": bot._staging_content(str(path)), "received_at": "t"}
    with patch.object(bot, "transcribe_audio", transcribe), \
            patch.object(bot, "analyze_content", AsyncMock(return_value={"title": "N", "content": "c"})):
        run(bot._process_queue("voice", fake_update()[0], ctx(), now=item))
    check("captioned audio is in the queue while processed, gone once saved",
          len(during) == 1 and not ds.pending_list(CHAT, "voice"))


def test_owner_commands_without_chat_id():
    def allowed(ids, chat):
        update, replies, _ = fake_update("/export", chat=chat)
        with patch.object(bot, "TELEGRAM_CHAT_ID", None), patch.object(bot, "ALLOWED_IDS", ids):
            return run(bot._owner_only(update)), replies

    check("no chat id, several users: refused", allowed({42, 7}, 7)[0] is False)
    check("no chat id, one user: that user is the owner", allowed({42}, 42) == (True, []))
    check("no chat id, one user: other users refused", allowed({42}, 7)[0] is False)


def test_owner_is_the_sender_not_the_chat():
    def allowed(chat_id, ids, sender, chat):
        update, _, _ = fake_update("/export", chat=chat)
        update.effective_user.id = sender
        with patch.object(bot, "TELEGRAM_CHAT_ID", chat_id), patch.object(bot, "ALLOWED_IDS", ids):
            return run(bot._owner_only(update))

    group = -100
    check("group chat id, several users: refused", not allowed(group, frozenset({group, 42, 7}), 7, group))
    check("group chat id, one user: that user is the owner", allowed(group, frozenset({group, 42}), 42, group))
    check("the owner is recognised in a group", allowed(42, frozenset({42, 7}), 42, group))
    check("another allowed user in that group is refused", not allowed(42, frozenset({42, 7}), 7, group))


def test_status_counts_failed_checks():
    with patch.object(bot, "_last_index_sync", {"errors": 2}):
        report = run(bot._status_report(CHAT))
    check("index errors are a problem", "❌ Searchable notes" in report and "All good" not in report)
    with patch.object(bot, "_last_index_sync", {"errors": 0}), \
            patch.object(bot, "get_current_model", side_effect=RuntimeError("bad config")):
        report = run(bot._status_report(CHAT))
    check("a failed model check is a problem", "❌ AI model" in report and "All good" not in report)


def test_organize_callback():
    from types import SimpleNamespace as NS
    from storage.vault_organizer import MergeReport
    edits, calls = [], []

    async def edit(text, **kw):
        edits.append(text)

    def apply(vault, plan):
        calls.append(plan)
        return MergeReport(moved=1)

    update = NS(callback_query=NS(data="org:yes", answer=AsyncMock(), edit_message_text=edit))
    context = NS(user_data={"organize_plan": [("A", "B", 1)]})

    async def press_twice():
        await asyncio.gather(bot.organize_callback(update, context),
                             bot.organize_callback(update, context))

    with patch.object(bot, "apply_merge_report", apply):
        run(press_twice())
    check("a double press applies the plan once", len(calls) == 1)
    check("a missing undo list is not reported as saved",
          any("could not be saved" in e for e in edits) and not any("saved on the server" in e for e in edits))


# ---- PR #17 review, second part ----

def test_attachment_exclusive_create_race():
    import builtins
    real_open = builtins.open
    with tempfile.TemporaryDirectory() as d:
        src = Path(d, "race.txt")
        src.write_bytes(b"mine")
        bot.ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        target = bot.ATTACHMENTS_DIR / "race.txt"
        target.unlink(missing_ok=True)
        injected = False

        def racing_open(file, mode="r", *a, **kw):
            nonlocal injected
            if not injected and mode == "xb" and Path(file) == target:
                injected = True
                target.write_bytes(b"from-another-writer")
            return real_open(file, mode, *a, **kw)

        with patch.object(builtins, "open", racing_open):
            rel = bot._save_attachment(str(src))

    root = Path(bot.VAULT_PATH)
    check("exclusive create does not overwrite a racing file",
          rel is not None and Path(rel).name.startswith("race-") and Path(rel).suffix == ".txt"
          and target.read_bytes() == b"from-another-writer"
          and (root / rel).read_bytes() == b"mine")


def test_attachment_same_size_and_mtime_diff_content():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d, "stat_twin.bin")
        bot.ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        (bot.ATTACHMENTS_DIR / "stat_twin.bin").unlink(missing_ok=True)
        src.write_bytes(b"AAAA")
        first = bot._save_attachment(str(src))
        st = (Path(bot.VAULT_PATH) / first).stat()
        src.write_bytes(b"BBBB")
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
        second = bot._save_attachment(str(src))
    root = Path(bot.VAULT_PATH)
    check("equal size and mtime but different content keeps both files",
          first != second and (root / first).read_bytes() == b"AAAA"
          and (root / second).read_bytes() == b"BBBB")


def test_attachment_failed_copy_leaves_no_partial_file():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d, "partial_fail.bin")
        src.write_bytes(b"full payload")
        bot.ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        dest = bot.ATTACHMENTS_DIR / "partial_fail.bin"
        dest.unlink(missing_ok=True)

        def fail_copy(fsrc, fdst, *a, **kw):
            fdst.write(b"part")
            raise OSError("simulated I/O failure")

        with patch.object(bot.shutil, "copyfileobj", fail_copy):
            res = bot._save_attachment(str(src))
    check("failed copy returns None and removes partial destination",
          res is None and not dest.exists())


def test_voice_skips_captioned_audio_in_progress():
    ds.pending_clear(CHAT)
    bot._QUEUE_BUSY.clear()
    path = audio("in_flight.oga")
    calls = []

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_transcribe(p):
            calls.append(p)
            started.set()
            await release.wait()
            return "transcribed once"

        item = {"content": bot._staging_content(str(path)), "received_at": "t"}
        u1, _, _ = fake_update()
        u2, replies2, _ = fake_update("/voice")

        async def run_voice_after_start():
            await started.wait()
            await bot.voice_note_command(u2, ctx())
            release.set()

        with patch.object(bot, "transcribe_audio", slow_transcribe), \
                patch.object(bot, "analyze_content", AsyncMock(return_value={"title": "Once", "content": "body"})):
            await asyncio.gather(
                bot._process_queue("voice", u1, ctx(), now=item),
                run_voice_after_start(),
            )
        return replies2

    replies2 = run(scenario())
    check("/voice skips audio being processed by captioned handler",
          len(calls) == 1
          and any("already being processed" in r for r in replies2)
          and ds.pending_list(CHAT, "voice") == []
          and not bot._QUEUE_BUSY)


def test_queue_clear_keeps_processing_item():
    ds.pending_clear(CHAT)
    bot._QUEUE_BUSY.clear()
    idle_path = audio("idle_clear.oga")
    busy_path = audio("busy_clear.oga")
    ds.pending_add(CHAT, "voice", bot._staging_content(str(idle_path)))

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_transcribe(p):
            started.set()
            await release.wait()
            return "busy audio"

        busy_item = {"content": bot._staging_content(str(busy_path)), "received_at": "t"}
        u_proc, _, _ = fake_update()
        clear_replies, yes_replies = [], []
        kept_during = {}

        async def clear_while_busy():
            await started.wait()
            u_clr, r_clr, m_clr = button("que:clear")
            await bot.queue_callback(u_clr, ctx())
            clear_replies.extend(r_clr)
            u_yes, r_yes, _ = button(buttons(m_clr[0])[0])
            await bot.queue_callback(u_yes, ctx())
            yes_replies.extend(r_yes)
            kept_during["rows"] = ds.pending_list(CHAT, "voice")
            kept_during["busy_exists"] = busy_path.exists()
            kept_during["idle_exists"] = idle_path.exists()
            # Now only the busy item remains; que:clear must not ask to delete it.
            u_clr2, r_clr2, m_clr2 = button("que:clear")
            await bot.queue_callback(u_clr2, ctx())
            kept_during["all_busy_reply"] = r_clr2[0]
            kept_during["all_busy_markup"] = m_clr2[0]
            release.set()

        with patch.object(bot, "transcribe_audio", slow_transcribe), \
                patch.object(bot, "analyze_content", AsyncMock(return_value={"title": "Busy", "content": "body"})):
            await asyncio.gather(
                bot._process_queue("voice", u_proc, ctx(), now=busy_item),
                clear_while_busy(),
            )
        return clear_replies, yes_replies, kept_during

    clear_replies, yes_replies, kept_during = run(scenario())
    check("clear confirmation counts only non-busy items",
          "Delete 0 text message(s) and 1 audio(s)" in clear_replies[0])
    check("que:yes keeps processing item and its staging file",
          len(kept_during["rows"]) == 1
          and kept_during["busy_exists"]
          and not kept_during["idle_exists"]
          and "Removed 1 item(s)" in yes_replies[0])
    check("clear with only busy items does not ask to confirm",
          "already being processed" in kept_during["all_busy_reply"]
          and kept_during["all_busy_markup"] is None
          and not bot._QUEUE_BUSY)


def test_queue_clear_deletes_only_what_was_asked():
    ds.pending_clear(CHAT)
    bot._QUEUE_BUSY.clear()
    busy, idle, second = (ds.pending_add(CHAT, "text", t) for t in ("busy", "idle", "second"))

    def ask():
        update, _, markups = button("que:clear")
        run(bot.queue_callback(update, ctx()))
        return buttons(markups[0])[0]

    def press(data):
        update, replies, _ = button(data)
        run(bot.queue_callback(update, ctx()))
        return replies[0]

    bot._QUEUE_BUSY.add(busy)
    yes = ask()
    bot._QUEUE_BUSY.clear()          # its job failed: it is waiting again
    bot._QUEUE_BUSY.add(second)      # this one is being processed by now
    reply = press(yes)
    bot._QUEUE_BUSY.clear()
    check("clear deletes only the items it asked about, and says what it kept",
          queue_texts() == ["busy", "second"] and "Removed 1 item(s)" in reply
          and "1 is being processed and was kept" in reply)
    yes = ask()
    bot._QUEUE_CLEAR_ASKED.clear()   # a restart forgets the question
    check("a clear question from before a restart deletes nothing",
          "expired" in press(yes) and queue_texts() == ["busy", "second"])


def test_queue_clear_old_buttons_are_disarmed():
    ds.pending_clear(CHAT)
    bot._QUEUE_BUSY.clear()
    first, _ = (ds.pending_add(CHAT, "text", t) for t in ("first", "last"))

    def press(data):
        update, replies, markups = button(data)
        run(bot.queue_callback(update, ctx()))
        return replies[0], markups[0]

    def ask():
        return buttons(press("que:clear")[1])[0]

    bot._QUEUE_BUSY.add(first)
    old = ask()                      # asks about "last" only
    bot._QUEUE_BUSY.clear()
    new = ask()                      # asks about both; same highest id
    check("a newer clear question disarms the older button",
          "expired" in press(old)[0] and queue_texts() == ["first", "last"])
    press("que:no")
    check("'Keep them' disarms the Yes button",
          "expired" in press(new)[0] and queue_texts() == ["first", "last"])


def test_expired_audio_file_is_deleted():
    ds.pending_clear(CHAT)
    bot._QUEUE_BUSY.clear()
    old, fresh = audio("expired.oga"), audio("fresh.oga")
    old_id = ds.pending_add(CHAT, "voice", bot._staging_content(str(old)))
    ds.pending_add(CHAT, "voice", bot._staging_content(str(fresh)))
    with ds._connect() as conn:
        conn.execute("UPDATE pending_items SET received_at = '2020-01-01T00:00:00' WHERE id = ?", (old_id,))
    left = bot._queue_count(CHAT, "voice")
    check("an expired audio leaves no file behind", left == 1 and not old.exists() and fresh.exists())
    ds.pending_clear(CHAT)


def test_expiry_waits_for_a_claim():
    import threading
    ds.pending_clear(CHAT)
    bot._QUEUE_BUSY.clear()
    item_id = ds.pending_add(CHAT, "text", "claimed")
    listed, go_on = threading.Event(), threading.Event()
    real_list = ds.pending_list

    def slow_list(*a):
        rows = real_list(*a)
        with ds._connect() as conn:  # it passes its limit right now
            conn.execute("UPDATE pending_items SET received_at = '2020-01-01T00:00:00'")
        listed.set()
        go_on.wait(5)
        return rows

    with patch.object(bot, "pending_list", slow_list):
        claim = threading.Thread(target=bot._claim_queue, args=(CHAT, "text"))
        claim.start()
        listed.wait(5)
        expire = threading.Thread(target=bot._expire_queue)
        expire.start()
        expire.join(0.3)             # must still be waiting for the claim
        go_on.set()
        claim.join(5)
        expire.join(5)
    kept = queue_texts() == ["claimed"] and bot._QUEUE_BUSY == {item_id}
    bot._QUEUE_BUSY.clear()
    check("an item can't expire while it is being claimed", kept)
    ds.pending_clear(CHAT)


def test_busy_items_do_not_expire():
    ds.pending_clear(CHAT)
    bot._QUEUE_BUSY.clear()
    ids = [ds.pending_add(CHAT, "text", t) for t in ("busy", "idle")]
    with ds._connect() as conn:
        conn.execute("UPDATE pending_items SET received_at = '2020-01-01T00:00:00'")
    bot._QUEUE_BUSY.add(ids[0])
    bot._queue_count(CHAT, "text")
    left = queue_texts()
    bot._QUEUE_BUSY.clear()
    check("an item being processed never expires", left == ["busy"])


def test_queue_unmarks_ids_after_failure_for_retry():
    ds.pending_clear(CHAT)
    bot._QUEUE_BUSY.clear()
    path = audio("retry_me.oga")
    ds.pending_add(CHAT, "voice", bot._staging_content(str(path)))
    attempts = []

    async def flaky_transcribe(p):
        attempts.append(p)
        if len(attempts) == 1:
            raise bot.TranscriptionError("temporary error")
        return "recovered transcript"

    with patch.object(bot, "transcribe_audio", flaky_transcribe), \
            patch.object(bot, "analyze_content", AsyncMock(return_value={"title": "Retried", "content": "body"})):
        run(bot.voice_note_command(fake_update("/voice")[0], ctx()))
        still_queued = len(ds.pending_list(CHAT, "voice")) == 1 and not bot._QUEUE_BUSY
        run(bot.voice_note_command(fake_update("/voice")[0], ctx()))
    check("failed transcription unmarks id so second /voice retries and succeeds",
          still_queued and len(attempts) == 2 and ds.pending_list(CHAT, "voice") == []
          and not path.exists() and not bot._QUEUE_BUSY)


def test_research_audio_queued_and_cleaned_only_on_success():
    def run_research_case(name, transcribe_fn, research_fn):
        ds.pending_clear(CHAT)
        bot._QUEUE_BUSY.clear()
        staged: list[Path] = []

        async def fake_download(media, folder, **kw):
            p = Path(folder, f"{name}.oga")
            p.write_bytes(b"ogg-research")
            staged.append(p)
            return p

        voice_obj = SimpleNamespace(file_size=100, file_id=f"fid-{name}")
        update, replies, _ = fake_update(caption="research", voice=voice_obj, audio=None)
        with patch.object(bot, "_rate_limited_reply", AsyncMock(return_value=False)), \
                patch.object(bot, "_download_telegram_file", fake_download), \
                patch.object(bot, "transcribe_audio", transcribe_fn), \
                patch.object(bot, "_research_topic", research_fn):
            run(bot.handle_voice(update, ctx()))
        return staged[0], ds.pending_list(CHAT, "voice"), replies

    during: list[dict] = []

    async def ok_transcribe(p):
        during.extend(ds.pending_list(CHAT, "voice"))
        return "quantum computing"

    p_ok, left_ok, _ = run_research_case(
        "ok", ok_transcribe, AsyncMock(return_value=True))
    check("research audio is queued during job and removed with file on success",
          len(during) == 1 and left_ok == [] and not p_ok.exists() and not bot._QUEUE_BUSY)

    p_tr, left_tr, rep_tr = run_research_case(
        "tr_fail", AsyncMock(side_effect=bot.TranscriptionError("bad")), AsyncMock(return_value=True))
    check("research audio kept on failed transcription",
          len(left_tr) == 1 and p_tr.exists()
          and any("still in the queue" in r for r in rep_tr) and not bot._QUEUE_BUSY)

    p_res, left_res, rep_res = run_research_case(
        "res_fail", AsyncMock(return_value="topic"), AsyncMock(return_value=False))
    check("research audio kept when _research_topic returns False",
          len(left_res) == 1 and p_res.exists()
          and any("still in the queue" in r for r in rep_res) and not bot._QUEUE_BUSY)

    p_exc, left_exc, rep_exc = run_research_case(
        "exc_fail", AsyncMock(return_value="topic"), AsyncMock(side_effect=RuntimeError("crash")))
    check("research audio kept when _research_topic raises",
          len(left_exc) == 1 and p_exc.exists()
          and any("still in the queue" in r for r in rep_exc) and not bot._QUEUE_BUSY)


def test_organize_finishes_pending_moves():
    calls = []
    with patch.object(bot, "finish_pending_moves", calls.append), \
            patch.object(bot, "build_merge_plan", lambda *a: []):
        run(bot.organize_command(fake_update("/organize")[0], ctx("preview")))
        in_preview = len(calls)
        run(bot.organize_command(fake_update("/organize")[0], ctx()))
    check("/organize retries unfinished moves even with nothing to merge, a preview does not",
          in_preview == 0 and calls == [bot.VAULT_PATH])


def test_organize_waits_for_a_running_one():
    calls = []

    async def scenario():
        await bot._organize_lock.acquire()
        update, replies, _ = fake_update("/organize")
        second = asyncio.create_task(bot.organize_command(update, ctx()))
        await asyncio.sleep(0.05)
        before = len(calls)
        bot._organize_lock.release()
        await second
        return before

    with patch.object(bot, "_organize_lock", asyncio.Lock()), \
            patch.object(bot, "finish_pending_moves", calls.append), \
            patch.object(bot, "build_merge_plan", lambda *a: []):
        before = run(scenario())
    check("a second /organize waits, then retries unfinished moves",
          before == 0 and calls == [bot.VAULT_PATH])


def test_queued_count_reply_uses_real_count():
    ds.pending_clear(CHAT)
    # Bump SQLite AUTOINCREMENT well past 2 so row id != queue length.
    for i in range(10):
        rid = ds.pending_add(CHAT, "voice", f"dummy-{i}")
        ds.pending_delete([rid])

    counter = {"n": 0}

    async def fake_download(media, folder, **kw):
        counter["n"] += 1
        p = Path(folder, f"cnt_{counter['n']}.oga")
        p.write_bytes(b"ogg")
        return p

    voice_replies = []
    with patch.object(bot, "_rate_limited_reply", AsyncMock(return_value=False)), \
            patch.object(bot, "_download_telegram_file", fake_download):
        for i in range(2):
            u, r, _ = fake_update(
                caption="",
                voice=SimpleNamespace(file_size=50, file_id=f"f{i}"),
                audio=None,
            )
            run(bot.handle_voice(u, ctx()))
            voice_replies.append(r[-1])

    text_replies = []
    for i in range(2):
        u, r, _ = fake_update(f"plain note {i}")
        run(bot.handle_text(u, ctx()))
        text_replies.append(r[-1])

    check("audio queue reply shows real count, not row id",
          "(1 in the queue)" in voice_replies[0] and "(2 in the queue)" in voice_replies[1])
    check("text queue reply shows real count, not row id",
          "(1 in the queue)" in text_replies[0] and "(2 in the queue)" in text_replies[1])


if __name__ == "__main__":
    bot.init_db()
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("\n🎉 ALL COMMAND TESTS PASSED" if not failures else f"\n💥 {failures} FAILURES")
    sys.exit(1 if failures else 0)
