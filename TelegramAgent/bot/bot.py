"""Telegram → Gemini → Obsidian Knowledge Agent."""
import asyncio
import hashlib
import json
import logging
import os
import shutil
import secrets
import tempfile
import threading
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import List, Optional

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    AIORateLimiter,
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from access_control import load_allowed_ids, make_guard, parse_chat_id, require_allowlist
from commands_registry import COMMANDS, command_help, help_text

from parsers.document_parser import parse_document
from parsers.link_parser import parse_link, parse_link_with_meta, parse_link_with_images, download_thumbnail
from parsers.x_thread import fetch_x_thread_full, is_x_url
from parsers.social_images import (
    combine_post_text,
    dedupe_urls,
    is_social_url,
    read_post_images,
)
from parsers.book_parser import (
    book_to_markdown,
    clean_book_text,
    extract_book_metadata,
    extract_chapters,
    is_book_file,
    safe_book_filename,
    split_into_chunks,
)
from parsers.audio_parser import (
    TranscriptionError,
    transcribe_audio,
    transcribe_audio_parts,
    audio_duration_seconds,
    video_part_seconds,
)
from parsers.search_parser import search_web
from parsers.image_parser import vision_extract
from parsers.handwriting_parser import (
    save_handwriting_reference,
    transcribe_handwritten,
)
from parsers.video_parser import (
    download_youtube_audio,
    extract_audio_track,
    extract_youtube_id,
    fetch_youtube_metadata,
    fetch_youtube_cues,
    is_youtube_url,
)
from llm.analyzer import (
    BOOK_SYNTHESIS_PROMPT,
    CHAPTER_PROMPT,
    INTERACTIVE_MAX_WAIT,
    RESEARCH_PROMPT,
    CATEGORIES,
    _parse_response,
    analyze_content,
)
from llm.provider import chat
from llm.health import HEALTH
from llm import vault_qa
from llm.video_summarizer import split_parts, summarize_video
from parsers.youtube_gemini import transcribe_youtube
from storage import note_index
from llm.free_pool import AUTO_MODEL
from llm.model_refresh import run_model_refresh
from llm.model_registry import free_models, paid_models
from llm.provider import (
    AllProvidersFailedError,
    ProviderRateLimitError,
    _provider_from_model,
    get_current_model,
    get_detail_level,
    get_refresh_snapshot,
    list_available_models,
    probe_candidates,
    probe_models,
    set_current_model,
    set_detail_level,
    set_refresh_snapshot,
    usable_providers,
    validate_and_autoswitch,
)
from log_redaction import install as redact_logs, redact
from llm.book_summarizer import BOOK_CHUNK_CHARS, BOOK_MAX_WAIT, summarize_chapter
from model_menu import (
    model_choice_callback,
    model_tools_callback,
    models_command,
    offer_model_switch,
)
from storage.book_progress import (
    ChapterProgress,
    chapter_hash,
    clear_progress,
    load_progress,
    progress_key,
    save_progress,
)
from storage.vault_writer import (
    match_detail_level,
    get_vault_root,
    warn_if_not_mountpoint,
    write_note_to_vault,
)
from storage.vault_organizer import (
    apply_merge_report, build_merge_plan, finish_pending_moves, make_keyword_suggester,
)
from storage.dashboard import write_dashboard
from storage.emergency_export import (
    export_all,
    export_root,
    scan_hazardous_notes,
)
from storage.dedup_store import (
    acheck_duplicate,
    arecord_processed,
    compute_file_fingerprint,
    compute_text_fingerprint,
    compute_url_fingerprint,
    data_dir,
    init_db,
    pending_add,
    pending_delete,
    pending_expire,
    pending_list,
    saved_stats,
)
from notifications import (
    StatusMessage,
    TIMEOUT,
    on_error,
    run_with_deadline,
    setup_error_logging,
)
from disk_health import (
    DEFAULT_ALERT_MINUTES,
    disk_alert_text,
    format_disk,
    low_disk,
)

DISK_JOB_HOURS = 6  # proactive re-check interval
try:
    MODEL_REFRESH_HOURS = max(0.0, float(os.getenv("MODEL_REFRESH_HOURS", "24")))
except ValueError:
    MODEL_REFRESH_HOURS = 24.0

try:
    NOTE_INDEX_MINUTES = max(0.0, float(os.getenv("NOTE_INDEX_MINUTES", "30")))
except ValueError:
    NOTE_INDEX_MINUTES = 30.0
ASK_MEMORY = vault_qa.AskMemory(50)  # /ask-family answers, for follow-up replies

redact_logs()  # before any log line: keys must never reach bot.log
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)

# Silence noisy INFO logs from HTTP libraries (they spam every 10s polling loop)
for _noisy in ("httpx", "httpcore", "urllib3", "asyncio"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
# Vault root — single source of truth in storage.vault_writer. Falls back to
# /data/vault (the docker-compose bind mount contract), never a relative path.
VAULT_PATH = get_vault_root()
# Owner chat for proactive alerts + /status and /export guard. Normalized to int: Telegram
# chat ids are ints, and `int != str` would silently block those commands
# even when TELEGRAM_CHAT_ID is correctly configured in .env.
TELEGRAM_CHAT_ID = parse_chat_id(os.getenv("TELEGRAM_CHAT_ID"))
if TELEGRAM_CHAT_ID is None:
    logger.warning("TELEGRAM_CHAT_ID not set — proactive disk alerts are disabled.")
# Sender allowlist (TELEGRAM_ALLOWED_USERS + TELEGRAM_CHAT_ID). Enforced for
# EVERY update by a group -1 guard registered in main(); empty = refuse to start
# unless ALLOW_ANY_USER=true.
ALLOWED_IDS = load_allowed_ids()

if not TELEGRAM_TOKEN:
    raise RuntimeError("Set TELEGRAM_BOT_TOKEN in .env")

# Fail LOUD before any write: if /data/vault isn't the bind mount, notes would
# silently vanish into the container's ephemeral layer (bot still reports OK).
warn_if_not_mountpoint(VAULT_PATH)
logger.info("Vault root resolved to: %s", VAULT_PATH)

Path(VAULT_PATH).mkdir(parents=True, exist_ok=True)
ATTACHMENTS_DIR = Path(VAULT_PATH, "90_Attachments")
ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
THUMBNAILS_DIR = Path(VAULT_PATH, "90_Attachments", "thumbnails")
THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
init_db()  # dedup + pending-queue SQLite store (data/agent.db)

DETAIL_CHOICES = {
    "summarize": "quick overview",
    "detailed": "full study note",
    "precise": "keep every number and fact",
    "raw": "your text as it is",
    "book": "chapter by chapter",
    "handwritten": "transcribe handwriting",
}
MAX_NOTE_CHARS = 40000  # text/voice characters sent to the AI; longer originals are kept in the note
STATUS_CHECK_TIMEOUT = 10  # s per /status check
_blocking_tasks: dict = {}  # name -> thread job that may be stuck on the vault mount
_last_index_sync: Optional[dict] = None  # result of the last note_index_job run
# Book pipeline tuning
BOOK_MAX_CHAPTERS = int(os.getenv("BOOK_MAX_CHAPTERS", "60"))
BOOK_FULLTEXT = os.getenv("BOOK_FULLTEXT", "true").strip().lower() in ("1", "true", "yes")
BOOK_MAX_CONSECUTIVE_FAILS = 3
BOOK_MAX_FAILED_RATIO = 0.1  # pause when failed chapters exceed 10% of total
_active_book_keys: set[str] = set()  # progress keys currently being processed
# Recent-notes dashboard (silent weekly refresh — no Telegram messages)
try:
    DASHBOARD_DAYS = max(1, int(os.getenv("DASHBOARD_DAYS", "7")))
except ValueError:
    DASHBOARD_DAYS = 7
USER_COOLDOWN_SECONDS = 10
_user_last_request: dict = {}
_user_last_warning: dict = {}  # suppress repeated rate-limit warnings per user
_COOLDOWN_PRUNE_AT = 256  # prune expired cooldown entries past this size

# Telegram Bot API hard limit for getFile() downloads
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # 20 MB

# /text + /voice pending queue (Task 4) — survives restarts via SQLite
STAGING_DIR = Path(os.getenv("STAGING_DIR", "data/staging"))
PENDING_QUEUE_TTL_HOURS = int(os.getenv("PENDING_QUEUE_TTL_HOURS", "24"))
_QUEUE_BUSY: set[int] = set()  # pending_items ids currently being processed
_QUEUE_LOCK = asyncio.Lock()
_QUEUE_CLAIM = threading.Lock()  # claiming and expiring run in threads and must not overlap
_QUEUE_CLEAR_ASKED: dict[int, tuple[str, frozenset[int]]] = {}  # chat -> (token, ids) of the open "Delete?" question
# Disk-warning cooldown (Task: low-disk alerts)
_last_disk_alert: float = 0.0
DISK_ALERT_SECONDS = DEFAULT_ALERT_MINUTES * 60
# Long videos are transcribed and summarised part by part.
VIDEO_TIMEOUT_SECONDS = 7200
_videos_running: set = set()  # fingerprints being processed (jobs run in the background)


def _wants_force(text: Optional[str]) -> bool:
    """True when the user appended '--force' to a caption/message."""
    return bool(text) and "--force" in text.lower()


def _msg(update):
    """The message to answer: also works for button presses (no update.message)."""
    return getattr(update, "effective_message", None) or update.message


def _detail_level(update, default: str) -> str:
    """The chat's /detail choice, or the caller's default when none was made."""
    chat = getattr(update, "effective_chat", None)
    return (get_detail_level(chat.id) if chat else None) or default


def _caption_detail(update, caption: Optional[str], default: str = "detailed") -> str:
    """The level named in the caption, else the chat's /detail choice, else the default."""
    return match_detail_level(caption) or _detail_level(update, default)


def _blocking(name: str, fn, *args):
    """Run fn in a thread. A call still stuck on the mount is joined, not repeated,
    so hung threads can't pile up and starve the bot."""
    task = _blocking_tasks.get(name)
    if task is None or task.done():
        task = _blocking_tasks[name] = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return asyncio.shield(task)


async def _owner_only(update) -> bool:
    """False (after saying so) unless the sender is the owner, whatever the chat.

    A private TELEGRAM_CHAT_ID is the owner's user id. When it is unset or a
    group (negative: it names no one), the owner is the only allowed user; with
    several nobody can be told apart, so the command is refused.
    """
    owner = TELEGRAM_CHAT_ID if (TELEGRAM_CHAT_ID or 0) > 0 else None
    users = [i for i in ALLOWED_IDS if i > 0]
    if owner is None and len(users) == 1:
        owner = users[0]
    if owner is None:
        await _msg(update).reply_text(
            "This command is only for the owner: set TELEGRAM_CHAT_ID in .env "
            "to your own (private chat) id first.")
        return False
    if update.effective_user and update.effective_user.id == owner:
        return True
    await _msg(update).reply_text("This command is only for the owner.")
    return False


async def _reject_duplicate(update: Update, fingerprint: str, force: bool) -> bool:
    """Return True (and notify the user) if this content was already saved."""
    if not fingerprint or force:
        return False
    dup = await acheck_duplicate(fingerprint)
    if not dup:
        return False
    await _msg(update).reply_text(
        "⚠️ This content was already saved:\n"
        f"📂 {dup['note_path']} ({dup['created_at']})\n\n"
        "Send it again with `--force` in the caption to create it anyway."
    )
    return True


async def _fetch_thumbnail(img_url: str, slug: str) -> str:
    """Download a thumbnail into 90_Attachments/thumbnails/; vault-rel path or ''."""
    if not img_url:
        return ""
    dest = THUMBNAILS_DIR / f"{slug[:60]}.jpg"
    if await download_thumbnail(img_url, dest):
        try:
            return str(dest.relative_to(VAULT_PATH))
        except ValueError:
            return ""
    return ""



# ---- Command handlers ----

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "🤖 Obsidian Knowledge Agent is ready.\n"
        "Send me a link, document, photo, video, voice or text and I'll make a note.\n"
        "Send /help to see every command."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = command_help(context.args[0]) if context.args else help_text()
    await update.effective_message.reply_text(text)


# ---- /status: one health report; no check may block the bot ----

def _vault_mounted() -> Optional[bool]:
    """True/False from /proc/mounts, None where there is no /proc (local dev)."""
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            target = str(Path(VAULT_PATH))
            return any(line.split()[1:2] == [target] for line in f)
    except FileNotFoundError:
        return None


def _write_probe() -> None:
    probe = Path(VAULT_PATH, f".status_probe_{time.time_ns()}")
    probe.write_text("ok", encoding="utf-8")
    probe.unlink()


def _delete_staged_audio(items: list) -> None:
    """Delete the audio files of voice items that left the queue."""
    for it in items:
        path = _staging_entry(it["content"])[0] if it["item_type"] == "voice" else None
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError as e:
                logger.warning("Could not delete staging file: %s", e)


def _expire_queue() -> None:
    """Drop queued items past their limit, never one that is being processed."""
    with _QUEUE_CLAIM:
        gone = pending_expire(PENDING_QUEUE_TTL_HOURS, keep=tuple(_QUEUE_BUSY))
    _delete_staged_audio(gone)


def _claim_queue(chat_id: int, kind: str) -> tuple:
    """Mark this chat's waiting items as being processed: (all items, claimed items)."""
    _expire_queue()
    with _QUEUE_CLAIM:
        all_items = pending_list(chat_id, kind)
        items = [it for it in all_items if it["id"] not in _QUEUE_BUSY]
        _QUEUE_BUSY.update(it["id"] for it in items)
    return all_items, items


def _queue_count(chat_id: int, kind: str) -> int:
    """Current number of non-expired queued items of `kind` for this chat."""
    _expire_queue()
    return len(pending_list(chat_id, kind))


def _queue_counts(chat_id: int) -> tuple:
    _expire_queue()
    return len(pending_list(chat_id, "text")), len(pending_list(chat_id, "voice"))


def _count_copies() -> int:
    root = export_root()
    return sum(1 for _ in root.rglob("*.md")) if root.is_dir() else 0


def _server_disk() -> tuple:
    """(summary, low) of the server volume; the Drive mount would report Google's numbers."""
    path = str(data_dir())
    return format_disk(path), low_disk(path)


async def _status_check(name: str, fn, *args) -> tuple:
    """(value, None), or (None, why it failed) within STATUS_CHECK_TIMEOUT seconds."""
    try:
        return await asyncio.wait_for(_blocking(name, fn, *args), STATUS_CHECK_TIMEOUT), None
    except asyncio.TimeoutError:
        return None, "not responding"
    except Exception as e:
        logger.warning("Status check %s failed: %s", name, e)
        return None, f"failed ({redact(e)})"


async def _status_report(chat_id: int) -> str:
    checks = (
        ("mounted", _vault_mounted), ("write", _write_probe), ("saved", saved_stats),
        ("index", note_index.note_count), (f"queue-{chat_id}", _queue_counts, chat_id),
        ("copies", _count_copies), ("disk", _server_disk),
        ("hazards", scan_hazardous_notes, VAULT_PATH), ("model", get_current_model),
    )
    mounted, write, saved, index, queue, copies, disk, hazards, model = await asyncio.gather(
        *(_status_check(*c) for c in checks))
    lines, hints = [], []
    remount = ("On the server run: systemctl restart rclone-mount, "
               "then docker compose up -d --force-recreate")

    def add(ok: bool, text: str, hint: str = "") -> None:
        lines.append(f"{'✅' if ok else '❌'} {text}")
        if not ok and hint and hint not in hints:
            hints.append(hint)

    drive_hint = f"The Google Drive folder is not working. {remount}"
    if mounted[1]:
        add(False, f"Vault drive: {mounted[1]}", drive_hint)
    elif mounted[0] is None:
        lines.append("ℹ️ Vault drive: mount check not available on this system")
    else:
        add(mounted[0], "Vault drive: mounted" if mounted[0] else "Vault drive: NOT mounted", drive_hint)
    add(not write[1], f"Write test: {write[1] or 'passed'}", drive_hint)

    if saved[1]:
        add(False, f"Saved notes: {saved[1]}", "The bot's own database has a problem — check its logs.")
    else:
        count, last = saved[0]
        when = f" (last: {last[:16].replace('T', ' ')})" if last else ""
        add(True, f"Notes saved in the last 24 h: {count}{when}")

    if index[1]:
        add(False, f"Searchable notes: {index[1]}", "Search (/ask, /find) may not work for now.")
    else:
        note = ""
        if NOTE_INDEX_MINUTES <= 0:
            note = " (automatic indexing is off)"
        elif _last_index_sync is None:
            note = " (still filling — the first indexing pass has not finished)"
        elif _last_index_sync.get("errors"):
            note = " (the last indexing pass could not read everything)"
        failed = bool(_last_index_sync and _last_index_sync.get("errors"))
        add(not failed, f"Searchable notes: {index[0]}{note}",
            "Some notes may be missing from /ask and /find — check the bot's logs.")

    if queue[1]:
        add(False, f"Queue: {queue[1]}", "The bot's own database has a problem — check its logs.")
    else:
        add(True, f"Queued: {queue[0][0]} text, {queue[0][1]} audio")
    add(not copies[1], f"Emergency copies: {copies[1] or copies[0]}",
        "The backup copies on the server could not be read — check its logs.")

    if disk[1]:
        add(False, f"Server disk: {disk[1]}", "Check the server's disk.")
    else:
        add(not disk[0][1], f"Server disk: {disk[0][0]}",
            "Free up space on the server, or new notes may fail to save.")

    if hazards[1]:
        add(False, f"Risky folders check: {hazards[1]}", drive_hint)
    else:
        found = ", ".join(hazards[0])
        add(not found, f"Risky folders in the vault: {found or 'none'}",
            "Those folders are synced to Google Drive and may hold passwords — move them out.")

    if model[1]:
        add(False, f"AI model: {model[1]}", "Run /models to check the AI providers.")
    else:
        current = "Auto" if model[0] == AUTO_MODEL else model[0]
        lines.append(f"🤖 AI model: {current} · last answer from: {HEALTH.last_ok or 'none since restart'}")

    problems = sum(line.startswith("❌") for line in lines)
    verdict = f"⚠️ {problems} problem(s)" if problems else "✅ All good"
    text = f"🏥 Status: {verdict}\n\n" + "\n".join(lines)
    if hints:
        text += "\n\nWhat to do:\n" + "\n".join(f"• {h}" for h in hints)
    return text


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _owner_only(update):
        return
    message = _msg(update)
    status = StatusMessage(await message.reply_text("🔍 Checking…"))
    report = await _status_report(update.effective_chat.id)
    words = (message.text or "").lower().split()
    if words and words[0].startswith("/syncstatus") and "force" in words[1:]:
        report += ("\n\nℹ️ Notes go to Google Drive automatically — "
                   "nothing needs to be forced.")
    await status.update(report)


async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manual /export — mirror the whole vault into the persistent volume."""
    if not await _owner_only(update):
        return
    status = StatusMessage(
        await _msg(update).reply_text("📦 Copying the vault to the server's disk…"))
    try:
        await run_with_deadline(status, _export_job(status))
    except Exception as e:
        logger.error(f"Export command failed: {e}", exc_info=True)
        await status.fail("Export failed. The error was logged.")


async def _export_job(status):
    result = await _blocking("export", export_all)
    if result["errors"]:
        await status.update(
            f"🛟 Export finished with {len(result['errors'])} error(s): "
            f"{result['files']} files, {result['bytes']} bytes total.\n"
            f"First error: {result['errors'][0]}"
        )
    else:
        await status.update(
            f"🛟 Export complete: {result['files']} files, "
            f"{(result['bytes'] / 1048576):.1f} MB → {export_root()}"
        )


def _save_detail(chat_id: int, level: str) -> str:
    if not set_detail_level(chat_id, level):
        return "❌ Could not save the detail level — the server's disk may be full."
    return f"✅ Detail level set to: {level} ({DETAIL_CHOICES[level]})"


async def detail_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/detail [level]; the old /precise, /raw, … set their level directly."""
    message = _msg(update)
    chat_id = update.effective_chat.id
    words = (message.text or "").split()
    level = words[0].lstrip("/").split("@")[0].lower() if words else ""
    if level not in DETAIL_CHOICES:
        level = context.args[0].lower() if context.args else ""
    if level in DETAIL_CHOICES:
        await message.reply_text(_save_detail(chat_id, level))
        return
    current = get_detail_level(chat_id) or "not chosen (depends on what you send)"
    head = f"Unknown level “{level[:20]}”.\n" if level else ""
    rows = [[InlineKeyboardButton(f"{name} — {hint}", callback_data=f"det:{name}")]
            for name, hint in DETAIL_CHOICES.items()]
    await message.reply_text(
        f"{head}Current detail level: {current}\nTap one to change it:",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def detail_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    level = query.data.split(":", 1)[1]
    if level in DETAIL_CHOICES:
        await query.edit_message_text(_save_detail(update.effective_chat.id, level))


# ---- Message handlers ----

def _prune_cooldowns(now: float) -> None:
    """Drop expired cooldown entries so the dicts don't grow without bound."""
    if len(_user_last_request) + len(_user_last_warning) < _COOLDOWN_PRUNE_AT:
        return
    for d in (_user_last_request, _user_last_warning):
        for uid in [k for k, t in d.items() if now - t >= USER_COOLDOWN_SECONDS]:
            del d[uid]


def _check_rate_limit(user_id: int) -> bool:
    """Return True if the user is allowed to proceed (cooldown elapsed)."""
    now = time.monotonic()
    _prune_cooldowns(now)
    last = _user_last_request.get(user_id)
    if last is None:  # first request ever — always allowed
        _user_last_request[user_id] = now
        return True
    if now - last < USER_COOLDOWN_SECONDS:
        return False
    _user_last_request[user_id] = now
    return True


def _too_large(media) -> bool:
    """True if a Telegram media object exceeds the Bot API download limit."""
    size = getattr(media, "file_size", None) or 0
    return size > TELEGRAM_DOWNLOAD_LIMIT


def _too_large_text(media) -> str:
    size_mb = (getattr(media, "file_size", None) or 0) / (1024 * 1024)
    return (
        f"❌ This file is {size_mb:.0f}MB — Telegram's Bot API only allows "
        "bots to download files up to 20MB.\n"
        "Tip: compress it, split it, or send a platform link (YouTube etc.) instead."
    )


async def _rate_limited_reply(update: Update, user_id: int) -> bool:
    """Cooldown gate. Warns at most once per cooldown window per user.

    Returns True when the request must be dropped (still in cooldown).
    """
    if _check_rate_limit(user_id):
        return False
    now = time.monotonic()
    last_warn = _user_last_warning.get(user_id)
    if last_warn is None or now - last_warn >= USER_COOLDOWN_SECONDS:
        _user_last_warning[user_id] = now
        try:
            await update.message.reply_text(
                f"⏳ Please wait {USER_COOLDOWN_SECONDS}s between uploads."
            )
        except Exception as e:
            logger.warning("Could not send rate-limit warning: %s", e)
    return True


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document if update.message else None
    logger.info(
        "Received DOCUMENT: mime=%s size=%s media_group=%s",
        getattr(doc, "mime_type", None), getattr(doc, "file_size", None),
        getattr(update.message, "media_group_id", None),
    )
    # A video sent "as a file" belongs to the video pipeline (which rate-limits itself).
    if (getattr(doc, "mime_type", None) or "").lower().startswith("video/"):
        await handle_video(update, context)
        return
    user_id = update.effective_user.id if update.effective_user else 0
    if await _rate_limited_reply(update, user_id):
        return

    document = update.message.document
    if _too_large(document):
        logger.info(
            "Rejected oversized document: %.1fMB",
            (document.file_size or 0) / (1024 * 1024),
        )
        await update.message.reply_text(_too_large_text(document))
        return

    caption = update.message.caption
    detail_level = _caption_detail(update, caption)

    # --- MIME routing: audio/image files sent as documents go to the right pipeline ---
    mime = (update.message.document.mime_type or "").lower()
    if mime.startswith("audio/"):
        await _queue_document_as_voice(update, context)
        return
    if mime.startswith("image/"):
        status = StatusMessage(await update.message.reply_text("🖼️ Reading image…"))
        await run_with_deadline(
            status, _document_image_job(update, context, update.message.document, status)
        )
        return

    status = StatusMessage(await update.message.reply_text("🔄 Processing document…"))
    try:
        await run_with_deadline(
            status, _document_job(update, context, document, caption, detail_level, status)
        )
    except Exception as e:
        logger.error("Document processing failed: %s", e, exc_info=True)
        await status.fail(
            "Something went wrong while processing this document. "
            "The error was logged. Try sending it again — if it keeps failing, "
            "run /models to check AI providers."
        )


async def _queue_incoming_audio(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    media,
    label: str = "audio",
) -> None:
    """Download an incoming voice/audio file to staging and route or queue it."""
    if _too_large(media):
        logger.info(
            "Rejected oversized %s: %.1fMB",
            label,
            (media.file_size or 0) / (1024 * 1024),
        )
        await update.message.reply_text(_too_large_text(media))
        return
    chat_id = update.effective_chat.id
    staging = STAGING_DIR / str(chat_id)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        local_path = await _download_telegram_file(media, staging, what=label)
    except Exception as e:
        logger.error("Could not download %s: %s", label, e, exc_info=True)
        await update.message.reply_text(_download_error_text("audio", e))
        return

    caption = (update.message.caption or "").strip()
    content = _staging_content(str(local_path), getattr(media, "file_id", ""))
    # 'research' check comes BEFORE '/audio' or '/voice' so captions like
    # '/voice research' still trigger deep research while safely queued first.
    if "research" in caption.lower():
        item = {
            "content": content,
            "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        await _process_queue("voice", update, context, now=item, research=True)
        return
    # Caption /audio or /voice → transcribe & create the note immediately (like /image).
    if caption.lower().lstrip("/").startswith(("audio", "voice")):
        item = {
            "content": content,
            "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        await _process_queue("voice", update, context, now=item)
        return
    await asyncio.to_thread(pending_add, chat_id, "voice", content)
    n = await asyncio.to_thread(_queue_count, chat_id, "voice")
    await update.message.reply_text(
        f"🎙️ Audio queued ({n} in the queue).\n"
        "Keep sending more, or /voice to transcribe and create the note."
    )


async def _queue_document_as_voice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Audio files sent as documents join the /voice queue (same as voice notes)."""
    await _queue_incoming_audio(update, context, update.message.document, label="audio document")


async def _document_image_job(update, context, document, status):
    """Image sent as a document → download → vision/OCR → note."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            local_path = await _download_telegram_file(
                document, tmp, what="image document"
            )
        except Exception as e:
            logger.error("Image document download failed: %s", e, exc_info=True)
            await status.fail(_download_error_text("image", e))
            return
        try:
            fingerprint = await asyncio.to_thread(compute_file_fingerprint, local_path)
            force = _wants_force(update.message.caption or "")
            if await _reject_duplicate(update, fingerprint, force):
                return
            attachment_rel = _save_attachment(local_path)
            detail = _caption_detail(update, update.message.caption)
            extracted = await vision_extract([str(local_path)])
        except Exception as e:
            logger.error("Image processing failed: %s", e, exc_info=True)
            await status.fail(
                "The vision model could not process this image "
                "(unsupported format, too large, or provider error)."
            )
            return
        if not extracted:
            await status.fail("Could not read any content from this image.")
            return
        prev_model = get_current_model()
        attachments = [attachment_rel] if attachment_rel else []
        await status.update("🧠 Interpreting image content…")
        # analyze_and_save() sends its own "✅ Saved" / duplicate replies;
        # its return value needs no handling here.
        await analyze_and_save(
            update,
            context,
            extracted,
            detail,
            source=f"telegram-image::{Path(local_path).name}",
            source_type="image",
            source_kind="image",
            attachment=attachment_rel,
            attachments=attachments,
            fingerprint=fingerprint,
            force=force,
        )
        if get_current_model() != prev_model:
            set_current_model(prev_model)
            logger.info("Restored previous text model after image note: %s", prev_model)


async def _document_job(update, context, document, caption, detail_level, status):
    """Download → dedup-check → parse/book-route → analyze (under deadline)."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            try:
                local_path = await _download_telegram_file(document, tmp, what="document")
            except Exception as e:
                logger.error("Document download failed: %s", e, exc_info=True)
                await status.fail(_download_error_text("document", e))
                return
            fingerprint = await asyncio.to_thread(compute_file_fingerprint, local_path)
            force = _wants_force(caption)
            if await _reject_duplicate(update, fingerprint, force):
                return
            attachment_rel = _save_attachment(local_path)

            # --- E-BOOK ROUTE ---
            if detail_level == "book" or is_book_file(local_path):
                book_meta = extract_book_metadata(local_path)
                if not book_meta:
                    await update.message.reply_text(
                        "❌ Could not extract book metadata. The file is still saved as an attachment."
                    )
                    return
                # Copy to a persistent location for the background task
                # (temp dir will be deleted when this function returns)
                persistent_path = ATTACHMENTS_DIR / Path(local_path).name
                try:
                    shutil.copy2(local_path, persistent_path)
                except Exception as e:
                    logger.warning("Could not copy book to persistent storage: %s", e)
                    persistent_path = Path(local_path)  # fallback to temp path
                book_meta["path"] = str(persistent_path)
                await _save_book_note(
                    update,
                    context,
                    book_meta,
                    detail_level=detail_level,
                    source=f"telegram-book::{Path(local_path).name}",
                    attachment=attachment_rel,
                    fingerprint=fingerprint,
                    force=force,
                )
                return

            # --- STANDARD DOCUMENT ROUTE ---
            content_text = parse_document(local_path)

        if not content_text:
            await update.message.reply_text("❌ Could not parse document content.")
            return

        await analyze_and_save(
            update,
            context,
            content_text,
            detail_level,
            source=f"telegram-doc::{Path(local_path).name}",
            source_type="document",
            source_kind="document",
            attachment=attachment_rel,
            fingerprint=fingerprint,
            force=force,
        )
    except Exception as e:
        logger.error("_document_job failed: %s", e, exc_info=True)
        await status.fail(
            "Something went wrong while processing this document. "
            "The error was logged. Try sending it again — if it keeps failing, "
            "run /models to check AI providers."
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """URLs are scraped+summarized; plain text becomes a personal knowledge note."""
    # --- Command guard: catch /text, /voice, /audio etc. that slipped through
    # the CommandHandler layer (group chats, @mention syntax /text@Bot, etc.).
    # Prevents commands from being queued as plain text.
    if (
        update.message
        and update.message.text
        and update.message.text.startswith("/")
        and " " not in update.message.text.strip()
        and chr(10) not in update.message.text
    ):
        await update.message.reply_text(
            'ℹ️ That is a command — it has no text argument.\n'
            "Use /text, /voice or /audio alone to process queued items."
        )
        return


    text = (update.message.text or "").strip()
    user_id = update.effective_user.id if update.effective_user else 0
    # Only URL processing is rate-limited; plain text queueing is cheap and must
    # never drop user content mid-burst (that breaks /text batching).
    if text.startswith(("http://", "https://")) and await _rate_limited_reply(
        update, user_id
    ):
        return

    # --- /learn two-step: photo with /learn, then plain text = reference ---
    if context.user_data.get("_hw_pending_ref"):
        img_path = context.user_data.pop("_hw_pending_ref", None)
        try:
            saved = await asyncio.to_thread(
                save_handwriting_reference, img_path, text
            )
        except Exception as e:
            logger.error("Could not save handwriting reference: %s", e)
            await update.message.reply_text(
                "❌ Could not save the reference. Try /learn again."
            )
            return
        # clean up temp image regardless
        import os as _os

        if img_path and _os.path.isfile(img_path):
            try:
                _os.remove(img_path)
            except Exception:
                pass
        await update.message.reply_text(
            f"✅ Handwriting sample saved! The bot will use your handwriting\n"
            f"to transcribe future notes more accurately ({saved.name}).\n"
            "Send future notes with caption 'handwritten' (or /handwritten)."
        )
        return

    # --- Reply to one of our /ask answers = follow-up question, not a note ---
    follow_key = _ask_followup_key(update)
    if follow_key and text:
        history = ASK_MEMORY.get_history(*follow_key, turns=3)
        await _ask_run(update, text, None, "ask", history=history, prev=follow_key, context=context)
        return

    if text.startswith(("http://", "https://")):
        if is_youtube_url(text):
            await _process_youtube(update, context, text)
            return
        status = StatusMessage(await update.message.reply_text("🔄 Reading link…"))
        # social posts read many images: they get a longer deadline
        kw = {"timeout": SOCIAL_JOB_TIMEOUT} if is_social_url(text) else {}
        await run_with_deadline(status, _link_job(update, context, text, status), **kw)
        return

    # --- Queue plain text for /text (Task 4): nothing is lost, user batches ---
    await asyncio.to_thread(pending_add, update.effective_chat.id, "text", text)
    n = await asyncio.to_thread(_queue_count, update.effective_chat.id, "text")
    await update.message.reply_text(
        f"📝 Text queued ({n} in the queue).\n"
        "Keep sending messages to accumulate, or /text to create the note now."
    )


async def learn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Two-step handwriting trainer: /learn (with photo) → text with correct transcript."""
    photo = None
    if update.message and update.message.photo:
        photo = update.message.photo[-1]
    if not photo:
        await update.message.reply_text(
            "✍️ To teach me your handwriting, send a PHOTO of a handwritten note "
            "with the caption /learn.\n"
            "Then, in the NEXT message, write the correct verbatim text.\n"
            "I'll use it to recognize your writing better on future notes."
        )
        return
    # Save the photo to staging for the upcoming text step
    staging = STAGING_DIR / "hw_learn"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        file_obj = await photo.get_file()
        hw_path = await _download_into(photo, file_obj, staging)
    except Exception as e:
        logger.error(f"/learn photo download failed: {e}")
        await update.message.reply_text("❌ Could not download the photo. Try again.")
        return
    context.user_data["_hw_pending_ref"] = str(hw_path)
    await update.message.reply_text(
        "✅ Photo received. Now send the CORRECT verbatim text of this note "
        "as your next message (no command).\n"
        "I'll store it as a handwriting reference sample."
    )


async def text_note_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Combine every queued text message into one structured note."""
    await _process_queue("text", update, context)


async def voice_note_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Transcribe every queued audio, merge, and create one note."""
    await _process_queue("voice", update, context)


async def _process_queue(
    kind: str,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    now: Optional[dict] = None,
    research: bool = False,
) -> None:
    """Turn the queued texts/audios (or `now`, an audio captioned /voice or research) into one note.

    Items leave the queue only once they are in a note or already saved; after
    any failure they stay (until they expire) so nothing the user sent is lost.
    """
    message = _msg(update)
    chat_id = update.effective_chat.id
    if now is None:
        async with _QUEUE_LOCK:
            all_items, items = await asyncio.to_thread(_claim_queue, chat_id, kind)
        if not all_items:
            what = "text messages. Send me plain text" if kind == "text" \
                else "audio messages. Send me a voice note"
            await message.reply_text(f"📭 No queued {what} first, then /{kind}.")
            return
        if not items:
            await message.reply_text("⏳ Your queued messages are already being processed.")
            return
        start = (f"📝 Creating your note from {len(items)} messages…" if kind == "text"
                 else f"🎙️ Transcribing {len(items)} audio(s)…")
    else:
        # Queued first, so a crash while it is processed can't lose the audio.
        async with _QUEUE_LOCK:
            now["id"] = await asyncio.to_thread(pending_add, chat_id, kind, now["content"])
            _QUEUE_BUSY.add(now["id"])
        items, start = [now], "🎙️ Transcribing audio…"

    claimed_ids = [it["id"] for it in items]
    try:
        status = StatusMessage(await message.reply_text(start))
        logger.info("Queue[%s] chat=%s: processing %d item(s) (ids=%s)",
                    kind, chat_id, len(items), claimed_ids)
        result = None
        try:
            if kind == "text":
                combined = "\n\n---\n\n".join(
                    f"[{it['received_at']}]\n{it['content']}" for it in items)
                job = _text_note_job(
                    update, context, combined, _detail_level(update, "detailed"), status)
            elif research:
                job = _voice_research_job(update, context, items[0], status)
            else:
                job = _voice_queue_job(update, context, items, status)
            # Returns the TIMEOUT sentinel (never raises) when the deadline is hit.
            result = await run_with_deadline(status, job)
        except Exception as e:
            logger.error("Queue[%s] chat=%s: failed — items kept", kind, chat_id, exc_info=True)
            why = "" if getattr(e, "handled", False) else f": {redact(e)}"
            await status.fail(f"Could not create the note{why}")

        saved = result is True or result == "duplicate"
        done = [it for it in items if saved and not it.get("failed")]
        keep = [it for it in items if it not in done]
        await asyncio.to_thread(pending_delete, [it["id"] for it in done])
        logger.info("Queue[%s] chat=%s: removed %d, kept %d (outcome=%r)",
                    kind, chat_id, len(done), len(keep), "timeout" if result is TIMEOUT else result)
        if keep:
            if research:
                await message.reply_text(
                    "Your audio is still in the queue: /voice makes a plain note from it, "
                    "or send it again with 'research' to retry."
                )
            else:
                await message.reply_text(
                    f"Your messages are still in the queue — try again with /{kind}")
    finally:
        _QUEUE_BUSY.difference_update(claimed_ids)


async def _voice_queue_job(update, context, items, status):
    """Transcribe queued audio files sequentially, then build a merged note.

    Each item's content may be a plain path (legacy) or JSON with
    {"path": ..., "file_id": ...}. If the local file is gone, the bot
    re-downloads it from Telegram via file_id so a container restart or
    volume rebuild can never turn queued audio into "missing files".
    """
    transcripts = []
    any_transcribed = False
    for i, item in enumerate(items, 1):
        path, file_id = _staging_entry(item.get("content", ""))
        if not path or not Path(path).is_file():
            re_path = await _redownload_staging(update, context, file_id, i)
            if re_path:
                path = re_path
            else:
                item["failed"] = True
                transcripts.append(
                    f"[{item.get('received_at', '?')}]\n"
                    "(staging file missing and not re-downloadable)"
                )
                continue
        try:
            await status.update(f"🎙️ Transcribing audio {i}/{len(items)}…")
            text = await transcribe_audio(path)
            if text and text.strip():
                any_transcribed = True
            transcripts.append(f"[{item.get('received_at', '?')}]\n{text}")
        except TranscriptionError as e:
            item["failed"] = True
            logger.error(f"Queued audio {i} transcription failed: {e}")
            transcripts.append(
                f"[{item.get('received_at', '?')}]\n(transcription failed: {e})"
            )

    # Never create a bogus "missing staging files" note.
    if not any_transcribed:
        await status.fail(
            "None of the audio could be transcribed — the files are missing "
            "or transcription failed."
        )
        return False

    full_transcript = "\n\n---\n\n".join(transcripts).strip()
    summary_src = full_transcript[:MAX_NOTE_CHARS]  # bounded excerpt for the LLM
    detail = _detail_level(update, "detailed")
    await status.update("✍️ Creating your note…")
    result = await analyze_and_save(
        update, context, summary_src, detail,
        source="telegram-voice::queued batch",
        source_type="voice",
        source_kind="text",
        fingerprint=compute_text_fingerprint(full_transcript),
        raw_text=full_transcript,
    )

    # Cleanup staging files ONLY if success
    if result:
        for item in items:
            p, _ = _staging_entry(item.get("content", ""))
            if not p or item.get("failed"):
                continue
            try:
                Path(p).unlink(missing_ok=True)
            except OSError as e:
                logger.warning("Could not delete staging file: %s", e)
    return result


def _queue_view(texts: list, voices: list) -> tuple:
    """(text, buttons) for /queue."""
    lines = ["📋 Queued for this chat:", f"📝 Text: {len(texts)}"]
    lines += [f"  • {' '.join(it['content'].split())[:60]}" for it in texts[:5]]
    if len(texts) > 5:
        lines.append(f"  … and {len(texts) - 5} more")
    lines += [f"🎙️ Audio: {len(voices)}", "", f"Items expire after {PENDING_QUEUE_TTL_HOURS}h."]
    rows = []
    if texts:
        rows.append([InlineKeyboardButton("Create text note", callback_data="que:text")])
    if voices:
        rows.append([InlineKeyboardButton("Create audio note", callback_data="que:voice")])
    if rows:
        rows.append([InlineKeyboardButton("Clear queue", callback_data="que:clear")])
    return "\n".join(lines), InlineKeyboardMarkup(rows) if rows else None


async def _queued(chat_id: int) -> tuple:
    await asyncio.to_thread(_expire_queue)
    return (await asyncio.to_thread(pending_list, chat_id, "text"),
            await asyncio.to_thread(pending_list, chat_id, "voice"))


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the /text and /voice queues, with buttons to process or clear them."""
    text, markup = _queue_view(*await _queued(update.effective_chat.id))
    await _msg(update).reply_text(text, reply_markup=markup)


async def queue_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """que:text|voice — make the note; que:clear → que:yes:<token> or que:no."""
    query = update.callback_query
    await query.answer()
    action, _, arg = query.data[4:].partition(":")
    if action in ("text", "voice"):
        await query.edit_message_reply_markup(None)  # no double taps
        await _process_queue(action, update, context)
        return
    chat_id = update.effective_chat.id
    if action == "clear":
        texts, voices = await _queued(chat_id)
        if not (texts or voices):
            text, markup = _queue_view(texts, voices)
            await query.edit_message_text(text, reply_markup=markup)
            return
        free_texts = [it for it in texts if it["id"] not in _QUEUE_BUSY]
        free_voices = [it for it in voices if it["id"] not in _QUEUE_BUSY]
        if not (free_texts or free_voices):
            await query.edit_message_text("⏳ Those queued messages are already being processed.")
            return
        ids = frozenset(it["id"] for it in free_texts + free_voices)
        token = secrets.token_hex(4)
        _QUEUE_CLEAR_ASKED[chat_id] = (token, ids)  # "Yes" deletes these and nothing else
        await query.edit_message_text(
            f"Delete {len(free_texts)} text message(s) and {len(free_voices)} audio(s) from the queue?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Yes, delete", callback_data=f"que:yes:{token}"),
                InlineKeyboardButton("Keep them", callback_data="que:no"),
            ]]),
        )
    elif action == "yes":
        token, ids = _QUEUE_CLEAR_ASKED.get(chat_id, (None, frozenset()))
        if token != arg:  # bot restarted, or a newer question replaced this one
            await query.edit_message_text("⌛ This question expired — open /queue again.")
            return
        del _QUEUE_CLEAR_ASKED[chat_id]
        async with _QUEUE_LOCK:
            texts, voices = await _queued(chat_id)
            candidates = [it for it in texts + voices if it["id"] in ids]
            gone = [it for it in candidates if it["id"] not in _QUEUE_BUSY]
            kept = len(candidates) - len(gone)
            await asyncio.to_thread(pending_delete, [it["id"] for it in gone])
        await asyncio.to_thread(_delete_staged_audio, gone)
        msg = f"🗑️ Removed {len(gone)} item(s) from the queue."
        if kept:
            verb = "is" if kept == 1 else "are"
            were = "was" if kept == 1 else "were"
            msg += f" {kept} {verb} being processed and {were} kept."
        await query.edit_message_text(msg)
    else:
        _QUEUE_CLEAR_ASKED.pop(chat_id, None)  # "Keep them" also disarms the old "Yes"
        texts, voices = await _queued(chat_id)
        text, markup = _queue_view(texts, voices)
        await query.edit_message_text(text, reply_markup=markup)


# ---- /organize (Task 3) ----

async def organize_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Merge sparse category folders. '/organize preview' only shows the plan."""
    preview = bool(context.args) and context.args[0].lower() == "preview"
    status = StatusMessage(await update.message.reply_text("🧹 Analyzing vault categories…"))
    if not preview:
        # Here too: an interrupted last move leaves nothing to merge, so no run would retry it.
        if _organize_lock.locked():
            await status.update("🧹 Waiting for the /organize already running…")
        async with _organize_lock:
            await asyncio.to_thread(finish_pending_moves, VAULT_PATH)
    try:
        plan = await asyncio.to_thread(
            build_merge_plan, VAULT_PATH, make_keyword_suggester()
        )
    except Exception:
        # logger.exception() already captures the active exception — binding
        # it to `as e` would be redundant clutter.
        logger.exception("Failed to build organize plan")
        await status.fail(
            "Could not read the vault (this often happens when the rclone "
            "mount / Google Drive is momentarily unavailable).\n"
            "Check logs/bot.log and try again in a moment."
        )
        return
    if not plan:
        await status.update(
            "✅ Vault is tidy — no merge candidates.\n"
            "Tune config/category_taxonomy.yaml (protected/manual/threshold) if needed."
        )
        return
    lines = [f"• {f} → {t} ({c} notes)" for f, t, c in plan]
    text = "🧹 Proposed merges:\n" + "\n".join(lines)
    if preview:
        await status.update(text + "\n\n(Preview only — nothing was moved. Run /organize to apply.)")
        return

    context.user_data["organize_plan"] = plan
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Apply", callback_data="org:yes"),
        InlineKeyboardButton("❌ Cancel", callback_data="org:no"),
    ]])
    try:
        await status.message.edit_text(
            text + "\n\nApply these merges?", reply_markup=markup
        )
    except Exception as e:
        logger.warning(f"Could not show organize keyboard: {e}")
        context.user_data.pop("organize_plan", None)
        await status.update(text + "\n\n(could not show confirmation buttons — cancelled)")


_organize_lock = asyncio.Lock()


async def organize_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Apply or cancel the stored merge plan."""
    query = update.callback_query
    await query.answer()
    plan = context.user_data.pop("organize_plan", None)  # one press only: it runs unblocked
    if not plan:
        await query.edit_message_text("⌛ The proposal expired — run /organize again.")
        return
    if query.data == "org:no":
        await query.edit_message_text("❌ Cancelled — nothing was moved.")
        return

    await query.edit_message_text(
        "🧹 Moving notes slowly (Google Drive rate limits)… this can take a few minutes."
    )
    async with _organize_lock:  # never two runs at once on the same folders
        report = await asyncio.to_thread(apply_merge_report, VAULT_PATH, plan)
    lines = [f"✅ Organized: {report.moved} notes moved."]
    if report.aborted:
        lines[0] = f"⚠️ Stopped after repeated errors: {report.moved} notes moved."
        lines.append("Google Drive / the vault mount looks unhealthy — check it, then run /organize again.")
    elif report.remaining:
        lines.append(f"{report.remaining} notes left — run /organize again to continue.")
    if report.failed and not report.aborted:
        lines.append(f"{report.failed} notes could not be moved (see logs).")
    lines.append("Old categories kept as tags.")
    if report.journal:
        lines.append(f"Undo list saved on the server: {report.journal}")
    elif report.moved:
        lines.append("⚠️ The undo list could not be saved completely — check the logs.")
    await query.edit_message_text("\n".join(lines))


SOCIAL_JOB_TIMEOUT = 1500  # s: download + 20 images in chunks of 4 (2 at a time) + note
SOCIAL_SAVE_MARGIN = 420    # s kept free for analysis + saving after the images


async def _link_job(update, context, url, status):
    """Scrape a public URL and turn it into a knowledge note (under deadline).

    Social posts additionally download every image of the post, read their
    text (vision → OCR) and attach the images to the note.
    """
    started = time.monotonic()
    content, og_image = None, None
    source_type = "link"
    social = is_social_url(url)
    image_urls: List[str] = []
    # Check before downloading: a repeat must not spend quota or leave attachments.
    if social and await _reject_duplicate(update, compute_url_fingerprint(url), _wants_force(url)):
        return
    # X/Twitter first: fxtwitter thread (author self-replies + author's links)
    if is_x_url(url):
        try:
            content, og_image, image_urls = await fetch_x_thread_full(url)
            if content:
                source_type = "x-thread"
        except Exception as e:
            logger.warning(f"X thread fetch failed for {url}: {e} — generic scrape fallback")
            content, og_image, image_urls = None, None, []
    if not content:
        if social:
            content, og_image, image_urls = await parse_link_with_images(url)
        else:
            content, og_image = await parse_link_with_meta(url)

    stage = None
    try:
        images = None
        attachments: List[str] = []
        if social and image_urls:
            n_found = len(dedupe_urls(image_urls))
            await status.update(f"🖼️ Reading {n_found} images…")
            stage = Path(tempfile.mkdtemp(prefix="social_"))
            try:
                images = await read_post_images(
                    image_urls, stage,
                    deadline=started + SOCIAL_JOB_TIMEOUT - SOCIAL_SAVE_MARGIN,
                    prefix=f"social-{hashlib.sha1(url.encode()).hexdigest()[:10]}-",
                )
                attachments = _save_attachments(images.paths)
            except Exception as e:
                logger.error("Reading post images failed for %s: %s", url, e)
        image_section = images.section() if images else ""
        if not content and not image_section:
            await status.fail(
                "Could not read the link (it may block bots).\n"
                "Tip: copy the page text and send it here instead — I'll turn it into a note."
                + ("\nThe post's images could not be read either. Send them as an album "
                   "with caption /image." if social else "")
            )
            return
        # Image text goes last; if too long, linked resources are trimmed first.
        llm_text = combine_post_text(content or "", image_section) if image_section else content
        thumb_rel = "" if attachments else await _fetch_thumbnail(
            og_image, hashlib.sha1(url.encode()).hexdigest()[:16]
        )
        detail = _detail_level(update, "summarize")
        result = await analyze_and_save(
            update, context, llm_text, detail,
            source=url, source_type=source_type, source_kind="document",
            fingerprint=compute_url_fingerprint(url),
            force=_wants_force(url),
            thumbnail=thumb_rel,
            attachment=attachments[0] if attachments else None,
            attachments=attachments,
            raw_text=images.raw_text() if images and detail != "raw" else "",
            raw_heading="Image text",
        )
        if images and images.found and result is True:
            await update.message.reply_text(images.summary())
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


async def _text_note_job(update, context, text, detail, status):
    """Turn a plain-text thought into a structured, categorized note."""
    # "raw" keeps its input verbatim, so it gets everything and needs no appendix.
    limit = len(text) if detail == "raw" else MAX_NOTE_CHARS
    return await analyze_and_save(
        update, context, text[:limit], detail,
        source="telegram-text::manual note",
        source_type="text",
        source_kind="text",
        fingerprint=compute_text_fingerprint(text),
        force=_wants_force(text),
        raw_text=text if len(text) > limit else "",
        raw_heading="Full text",
    )


# ---- Voice notes (#4) ----

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Voice/audio is queued for /voice; captions with 'research' or /voice run after queueing."""
    logger.info("Received VOICE/AUDIO update")
    user_id = update.effective_user.id if update.effective_user else 0
    if await _rate_limited_reply(update, user_id):
        return

    media = update.message.voice or update.message.audio
    if not media:
        await update.message.reply_text("❌ No audio received.")
        return
    await _queue_incoming_audio(update, context, media, label="audio")


async def _voice_research_job(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    item: dict,
    status: StatusMessage,
):
    """Transcribe a queued audio item and run deep research on the transcript."""
    path, file_id = _staging_entry(item.get("content", ""))
    if not path or not Path(path).is_file():
        re_path = await _redownload_staging(update, context, file_id, 1)
        if re_path:
            path = re_path
        else:
            await status.fail("Audio staging file is missing and could not be re-downloaded.")
            return False
    try:
        transcript = await transcribe_audio(path)
    except TranscriptionError as e:
        await status.fail(f"Transcription failed: {redact(e)}")
        return False
    if not transcript or not transcript.strip():
        await status.fail("Could not transcribe any speech from this audio.")
        return False

    preview = transcript[:300] + ("…" if len(transcript) > 300 else "")
    await status.update(f"🎙️ Transcribed:\n\n{preview}\n\n🔎 Researching…")
    result = await _research_topic(update, context, transcript[:500], status)
    if result is True or result == "duplicate":
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Could not delete staging file: %s", e)
    return result


# ---- Deep research (#2) ----

async def research_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/research <topic> — web search + synthesis into a cited study note."""
    topic = " ".join(context.args).strip()
    if not topic:
        await update.message.reply_text(
            "Usage: /research <topic>\nExample: /research best linux hardening practices 2026"
        )
        return
    status = StatusMessage(await update.message.reply_text(f"🔎 Researching “{topic}”…"))
    try:
        await run_with_deadline(status, _research_topic(update, context, topic, status))
    except ProviderRateLimitError as e:
        logger.error(f"Rate Limit or Quota Exceeded: {e}")
        await status.fail(await _quota_error_text(e))
    except AllProvidersFailedError as e:
        logger.error(f"All providers failed: {[a.get('error') for a in e.attempts]}")
        await _offer_model_switch(update, context)
    except Exception as e:
        logger.error(f"Research command failed: {e}")
        await status.fail(f"Research failed: {redact(e)}")


async def _research_topic(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    topic: str,
    status: StatusMessage,
):
    """Search web → scrape top sources → LLM synthesis → cited note.
    `status` is a notifications.StatusMessage.
    Returns True when saved, 'duplicate' when already saved, False on failure."""
    fingerprint = compute_text_fingerprint(topic)
    if await _reject_duplicate(update, fingerprint, _wants_force(topic)):
        return "duplicate"
    results = await asyncio.to_thread(search_web, topic, 5)
    if not results:
        await status.fail("No search results found for this topic.")
        return False

    sources_payload = []
    for r in results[:4]:
        title = r.get("title") or r.get("url", "")[:60]
        try:
            await status.update(f"🔎 Reading: {title[:60]}…")
            content = await parse_link(r["url"]) or ""
        except Exception:
            content = ""
        body = content[:5000] or f"(snippet) {r.get('snippet', '')}"
        sources_payload.append(f"### Source: {title}\nURL: {r['url']}\n\n{body}")

    prompt = RESEARCH_PROMPT.format(topic=topic, categories=CATEGORIES)
    payload = "\n\n---\n\n".join(sources_payload)

    await status.update("🧠 Synthesizing research…")
    try:
        note_text, _ = await chat(prompt, payload, max_tokens=6000,
                                  max_wait=INTERACTIVE_MAX_WAIT)
    except ProviderRateLimitError as e:
        logger.error(f"Rate Limit or Quota Exceeded during research: {e}")
        await status.fail(await _quota_error_text(e))
        return False
    except AllProvidersFailedError as e:
        logger.error(f"All providers failed during research: {[a.get('error') for a in e.attempts]}")
        await status.fail("All AI providers failed — run /models to check.")
        return False

    note_dict = _parse_response(note_text)
    if not note_dict:
        await status.fail("Research synthesis failed.")
        return False

    tags = note_dict.get("tags", [])
    if "research" not in tags:
        tags.insert(0, "research")
    note_dict["tags"] = tags
    note_dict["source"] = f"research::{topic}"
    note_dict["source_type"] = "research"
    note_dict["detail_level"] = "detailed"

    note_path = write_note_to_vault(note_dict)
    if not note_path:
        await status.fail("Could not write to Obsidian vault.")
        return False
    await arecord_processed(fingerprint, "research", f"research::{topic}", note_path)
    await status.update(
        f"🔎 Research saved!\n📂 {note_path}\n📝 {note_dict.get('title')}"
    )
    return True


# ---- Ask your notes (local index, never the vault mount) ----

def _ask_followup_key(update) -> Optional[tuple]:
    """(chat_id, message_id) when the message replies to a remembered /ask answer."""
    msg = getattr(update, "message", None)
    reply = getattr(msg, "reply_to_message", None)
    chat = getattr(update, "effective_chat", None)
    if reply is None or chat is None:
        return None
    key = (chat.id, reply.message_id)
    return key if ASK_MEMORY.lookup(*key) else None


def _split_folder(raw: str) -> tuple:
    """'#Books what did I save' -> ('Books', 'what did I save')."""
    raw = raw.strip()
    if raw.startswith("#"):
        head, _, rest = raw.partition(" ")
        return head.lstrip("#") or None, rest.strip()
    return None, raw


def _format_answer(res: dict) -> str:
    lines = [res["answer"]]
    if res.get("sources"):
        lines += ["", "Sources:" if res.get("cited", True) else "Closest notes (not cited):"] + [f"[{s['n']}] {s['title']} — {s['path']}" for s in res["sources"]]
    if res.get("private_titles"):
        lines += ["", res.get("private_note", "")] + [f"🔒 {t}" for t in res["private_titles"]]
    return "\n".join(lines)


async def _ask_run(update, question, folder, mode, history=None, prev=None, context=None):
    """Answer from the note index (plain text) and remember the reply for follow-ups."""
    status = StatusMessage(await update.message.reply_text("🔎 Searching your notes…"))
    try:
        if await asyncio.to_thread(note_index.note_count) == 0:
            await status.update("The notes index is still being built — try again in a few minutes.")
            return
        res = await run_with_deadline(
            status, vault_qa.answer(question, folder_filter=folder, history=history, mode=mode))
    except ProviderRateLimitError as e:
        logger.error(f"Rate Limit or Quota Exceeded: {e}")
        await status.fail(await _quota_error_text(e))
        return
    except AllProvidersFailedError as e:
        logger.error(f"All providers failed: {[a.get('error') for a in e.attempts]}")
        await _offer_model_switch(update, context)
        return
    except Exception as e:
        logger.error(f"Ask failed: {e}")
        await status.fail(f"Ask failed: {redact(e)}")
        return
    if res is TIMEOUT:
        return
    text = _format_answer(res)
    parts = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]
    await status.update(parts[0])
    ids = [status.message.message_id]
    for extra in parts[1:]:
        ids.append((await update.message.reply_text(extra)).message_id)
    # Remember "nothing found" too: a reply to it is a question, not a note.
    # Question + answer only, never private titles.
    for mid in ids:
        ASK_MEMORY.remember(update.effective_chat.id, mid, question, res["answer"], prev)


async def _ask_family(update, context, mode, usage):
    folder, question = _split_folder(" ".join(context.args))
    if not question:
        await update.message.reply_text(usage)
        return
    await _ask_run(update, question, folder, mode, context=context)


async def ask_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _ask_family(update, context, "ask",
                      "Usage: /ask [#Folder] <question>\nExample: /ask #Books what did I save about habits")


async def tools_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _ask_family(update, context, "tools", "Usage: /tools [#Folder] <need>\nExample: /tools screenshot annotation")


async def colors_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _ask_family(update, context, "colors", "Usage: /colors [#Folder] <style>\nExample: /colors dark minimal dashboard")


async def find_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/find <words> — index search only, no AI."""
    folder, rest = _split_folder(" ".join(context.args))
    if not rest:
        await update.message.reply_text("Usage: /find [#Folder] <words>")
        return
    try:
        hits = await asyncio.to_thread(note_index.search, rest.split(), folder, 10, True)
    except Exception as e:
        logger.error(f"Find failed: {e}")
        await update.message.reply_text(f"Find failed: {redact(e)}")
        return
    seen, lines = set(), []
    for h in hits:
        if h["path"] not in seen:
            seen.add(h["path"])
            lines.append(f"{'🔒 ' if h['private'] else ''}{h['title']} — {h['path']}")
    await update.message.reply_text("\n".join(lines)[:4000] or "No matching notes.")


# ---- Video handling (#5) ----

VIDEO_BUSY_TEXT = "⏳ I'm already working on this video — the note will arrive when it's done."


def _once(key, coro):
    """Mark ``key`` as running until ``coro`` ends."""
    _videos_running.add(key)

    async def run():
        try:
            return await coro
        finally:
            _videos_running.discard(key)

    return run()


async def _process_youtube(update, context, url):
    """YouTube link → free caption transcript → knowledge note with video info."""
    video_id = extract_youtube_id(url) or ""
    detail = _detail_level(update, "summarize")
    fingerprint = compute_url_fingerprint(url)
    if await _reject_duplicate(update, fingerprint, _wants_force(url)):
        return
    if fingerprint in _videos_running:
        await update.message.reply_text(VIDEO_BUSY_TEXT)
        return
    status = StatusMessage(await update.message.reply_text("🎬 Fetching video transcript…"))
    job = _once(fingerprint, _youtube_job(update, context, url, video_id, detail, fingerprint, status))
    context.application.create_task(
        run_with_deadline(status, job, timeout=VIDEO_TIMEOUT_SECONDS), update=update
    )


async def _youtube_job(update, context, url, video_id, detail, fingerprint, status):
    """Fetch transcript → summarize → write note (under deadline).
    Free chain: youtube-transcript-api → yt-dlp subtitles → Gemini on the link
    itself → (last resort) download audio + Whisper transcription.
    """
    meta, transcript, duration, part_seconds = {}, None, None, None
    if video_id:
        meta = await asyncio.to_thread(fetch_youtube_metadata, video_id)
        await status.update("🎬 Fetching video transcript…")
        transcript = await asyncio.to_thread(fetch_youtube_cues, video_id)

    # Layer 3 — captions blocked or missing: Gemini reads the YouTube link itself
    if not transcript and video_id:
        await status.update("🎬 No captions available — transcribing with Gemini…")
        found = await transcribe_youtube(video_id, status.update)
        if found:
            transcript, duration, part_seconds = found

    # Layer 4 — pull the audio and transcribe it (works where YouTube allows downloads)
    if not transcript and video_id:
        await status.update("🎬 No captions found — transcribing audio…")
        audio = await _yt_audio_fallback(video_id, status.update)
        if audio:
            transcript, duration, part_seconds = audio

    if not transcript:
        await status.fail(
            "Could not extract any transcript/captions for this video.\n"
            "Tip: upload the video file here and I'll transcribe the audio instead."
        )
        return

    title = meta.get("title") or f"Video {video_id}"
    author = meta.get("author", "")
    await status.update(f"🧠 Summarizing “{title[:60]}”…")

    # Predictable YouTube thumbnail — download best-effort (Task 9)
    thumb_rel = ""
    if video_id:
        thumb_rel = await _fetch_thumbnail(
            f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg", video_id
        )

    try:
        note_dict = await summarize_video(
            {"url": url, "title": title, "author": author},
            split_parts(transcript, duration, part_seconds), CATEGORIES, status.update,
        )
    except ProviderRateLimitError as e:
        logger.error(f"Rate Limit or Quota Exceeded on video summarization: {e}")
        await status.fail(await _quota_error_text(e))
        return
    except AllProvidersFailedError as e:
        logger.error(f"All providers failed: {[a.get('error') for a in e.attempts]}")
        await status.fail("All AI providers failed — run /models to check.")
        return
    if not note_dict:
        await status.fail("Video summarization failed.")
        return
    parts_ok, parts_total = note_dict.pop("parts_ok"), note_dict.pop("parts_total")

    tags = note_dict.get("tags", [])
    if "video" not in tags:
        tags.insert(0, "video")
    body = note_dict.get("content", "")
    if thumb_rel:
        body = f"![[{thumb_rel}]]\n\n{body}"
    note_dict.update(
        {
            "tags": tags,
            "source": url,
            "source_type": "video",
            "detail_level": detail,
            "thumbnail": thumb_rel,
            "content": f"🔗 {url}\n📺 {title}" + (f" — {author}" if author else "") + f"\n\n{body}",
        }
    )

    note_path = write_note_to_vault(note_dict)
    if not note_path:
        await status.fail("Could not write to Obsidian vault.")
        return
    await arecord_processed(fingerprint, "video", url, note_path)
    done = f"\n{parts_ok} of {parts_total} parts summarized" if parts_total > 1 else ""
    await status.update(f"🎬 Video note saved!\n📂 {note_path}\n📝 {note_dict.get('title')}{done}")


async def _yt_audio_fallback(video_id: str, progress_cb=None) -> Optional[tuple]:
    """Layer 3: download audio (yt-dlp) + transcribe ANY length, in parts.

    Returns (cues, duration_seconds or None, part_seconds), or None on failure.
    """
    proxy = os.getenv("YOUTUBE_PROXY_URL") or None
    with tempfile.TemporaryDirectory() as tmp:
        audio = await asyncio.to_thread(
            download_youtube_audio, video_id, str(Path(tmp) / "audio.mp3"), proxy
        )
        if not audio:
            logger.warning(f"yt-dlp audio download failed for {video_id}")
            return None
        duration = await asyncio.to_thread(audio_duration_seconds, audio)
        try:
            part_seconds = video_part_seconds(Path(audio).stat().st_size, duration)
            cues = await transcribe_audio_parts(
                audio, progress_cb=progress_cb, part_seconds=part_seconds)
        except TranscriptionError as e:
            logger.error(f"Long-audio transcription failed for {video_id}: {e}")
            return None
        return cues, duration or None, part_seconds


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Uploaded video → ffmpeg extracts audio → Groq Whisper → knowledge note."""
    user_id = update.effective_user.id if update.effective_user else 0
    if await _rate_limited_reply(update, user_id):
        return

    video = update.message.video or update.message.document
    if not video:
        await update.message.reply_text("❌ No video received.")
        return
    size_mb = (video.file_size or 0) / (1024 * 1024)
    if size_mb > 20:
        await update.message.reply_text(
            f"❌ This video is {size_mb:.0f}MB — Telegram only lets bots download files up to 20MB.\n"
            "Tip: send a YouTube link (any length), or send it in pieces under 20 MB."
        )
        return

    status = StatusMessage(await update.message.reply_text("🎬 Downloading & extracting audio track…"))
    key = getattr(video, "file_unique_id", None) or video.file_id
    if key in _videos_running:
        await status.update(VIDEO_BUSY_TEXT)
        return
    job = _once(key, _video_job(update, context, video, status))
    context.application.create_task(
        run_with_deadline(status, job, timeout=VIDEO_TIMEOUT_SECONDS), update=update
    )


async def _video_job(update, context, video, status):
    """Download → ffmpeg audio → Whisper → summarize (under deadline)."""
    with tempfile.TemporaryDirectory() as tmp:
        file_obj = await video.get_file()
        local_path = await _download_into(video, file_obj, tmp)
        fingerprint = await asyncio.to_thread(compute_file_fingerprint, local_path)
        caption = (update.message.caption or "").strip()
        if await _reject_duplicate(update, fingerprint, _wants_force(caption)):
            return
        out_mp3 = str(Path(tmp) / "audio.mp3")
        try:
            await asyncio.to_thread(extract_audio_track, local_path, out_mp3)
        except RuntimeError as e:
            await status.fail(str(e))
            return
        duration = await asyncio.to_thread(audio_duration_seconds, out_mp3)
        # The size limit counts for the video file itself, not its smaller audio track.
        part_seconds = video_part_seconds(Path(local_path).stat().st_size, duration)
        try:
            transcript = await transcribe_audio_parts(
                out_mp3, progress_cb=status.update, part_seconds=part_seconds)
        except TranscriptionError as e:
            await status.fail(f"Transcription failed: {redact(e)}")
            return

    detail = _caption_detail(update, caption)
    name = Path(local_path).name
    title = getattr(video, "file_name", None) or "Telegram video"

    await status.update("🧠 Summarizing video content…")
    try:
        note_dict = await summarize_video(
            {"title": title, "author": ""},
            split_parts(transcript, duration or None, part_seconds), CATEGORIES, status.update,
        )
    except ProviderRateLimitError as e:
        logger.error(f"Rate Limit or Quota Exceeded on video summarization: {e}")
        await status.fail(await _quota_error_text(e))
        return
    except AllProvidersFailedError as e:
        logger.error(f"All providers failed: {[a.get('error') for a in e.attempts]}")
        await status.fail("All AI providers failed — run /models to check.")
        return
    if not note_dict:
        await status.fail("Video summarization failed.")
        return
    parts_ok, parts_total = note_dict.pop("parts_ok"), note_dict.pop("parts_total")

    tags = note_dict.get("tags", [])
    if "video" not in tags:
        tags.insert(0, "video")
    source = f"telegram-video::{name}"
    note_dict.update(
        {"tags": tags, "source": source, "source_type": "video", "detail_level": detail}
    )
    note_path = write_note_to_vault(note_dict)
    if not note_path:
        await status.fail("Could not write to Obsidian vault.")
        return
    await arecord_processed(fingerprint, "video", source, note_path)
    message = f"🎬 Video note saved!\n📂 {note_path}\n📝 {note_dict.get('title')}"
    if low_disk(VAULT_PATH):
        message += f"\n⚠️ Disk space low: {format_disk(VAULT_PATH)}"
    if parts_total > 1:
        message += f"\n{parts_ok} of {parts_total} parts summarized"
    await status.update(message)


# ---- Helpers ----

def _same_content(a: Path, b: Path) -> bool:
    """Compare two files byte-for-byte without relying on stat/filecmp caches."""
    if a.stat().st_size != b.stat().st_size:
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            ca = fa.read(65536)
            cb = fb.read(65536)
            if ca != cb:
                return False
            if not ca:
                return True


def _save_attachment(local_path: str) -> Optional[str]:
    """Copy original document into the vault's Attachments folder without overwriting."""
    dest: Optional[Path] = None
    created = False
    try:
        src = Path(local_path)
        dest = ATTACHMENTS_DIR / src.name
        while True:
            try:
                with open(dest, "xb") as dst_f:
                    created = True
                    with open(src, "rb") as src_f:
                        shutil.copyfileobj(src_f, dst_f)
                break
            except FileExistsError:
                if _same_content(src, dest):
                    return str(dest.relative_to(VAULT_PATH))
                dest = dest.with_name(f"{src.stem}-{time.time_ns()}{src.suffix}")
        try:
            st = src.stat()
            os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns))
        except OSError as e:
            logger.debug("Could not copy attachment metadata for %s: %s", dest.name, e)
        return str(dest.relative_to(VAULT_PATH))
    except Exception as e:
        if created and dest is not None:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
        logger.error("Could not store attachment: %s", e)
        return None


def _save_attachments(local_paths) -> list:
    """Copy every original file into Attachments; returns vault-relative paths."""
    out = []
    for p in local_paths:
        rel = _save_attachment(p)
        if rel:
            out.append(rel)
    return out


async def _safe_edit(status, text: str) -> None:
    """Edit a status message; 'message is not modified' and races are harmless."""
    try:
        await status.edit_text(text)
    except Exception as e:
        logger.debug("Status edit skipped: %s", e)


async def _save_book_note(update, context, book_meta, detail_level="book", source="",
                          attachment=None, fingerprint: str = "", force: bool = False):
    """Launch background deep-processing of an e-book (map-reduce over sections)."""
    title = book_meta.get("title") or "Untitled Book"
    status = await update.message.reply_text(
        f"📖 Starting deep processing of “{title}”…\n"
        f"This runs in the background — I'll keep you updated here."
    )
    asyncio.create_task(
        _process_book_task(update, book_meta, detail_level, source, attachment,
                           status, fingerprint, force)
    )


async def _process_book_task(update, book_meta, detail_level, source, attachment, status,
                             fingerprint: str = "", force: bool = False):
    """
    Chapter-aware study-note pipeline:
      extract real chapters → detailed per-chapter summary (map, one LLM call
      per chapter) → cheap synthesis from digests → assemble note locally
      (no giant merge call, no truncation) → save full-text Markdown to vault.
    """
    title = book_meta.get("title") or "Untitled Book"
    authors = ", ".join(book_meta.get("authors", [])) or "Unknown"
    acquired = False
    try:
        raw = clean_book_text(book_meta.get("text", ""))
        pkey = progress_key(fingerprint, title, len(raw))
        # Check-and-add without an await in between, so two tasks can't both pass
        if pkey in _active_book_keys:
            await _safe_edit(
                status,
                f"⏳ “{title}” is already being processed — watch its status message. "
                f"If that run pauses or fails, send the file again.",
            )
            return
        _active_book_keys.add(pkey)
        acquired = True
        if await _reject_duplicate(update, fingerprint, force):
            return
        if len(raw) < 500:
            await status.edit_text(
                "❌ Not enough extractable text in this book to build a note.\n"
                "The original file is still saved in 90_Attachments/."
            )
            return

        local_path = book_meta.get("path") or ""
        chapters = (
            extract_chapters(local_path, max_chapters=BOOK_MAX_CHAPTERS)
            if local_path
            else []
        )
        if not chapters:
            # Fallback: no detectable chapter structure → part-sized chunks
            chapters = [
                {"title": f"Part {i}", "text": c}
                for i, c in enumerate(split_into_chunks(raw), 1)
            ]
        total = len(chapters)
        logger.info(f"Book '{title}': {len(raw)} chars → {total} chapters/parts")

        # Resume support: reuse only entries whose content hash and chunk size match
        ch_hashes = {
            i: chapter_hash(ch.get("title") or f"Part {i}", ch["text"])
            for i, ch in enumerate(chapters, 1)
        }
        stored = load_progress(pkey)
        done: dict[int, ChapterProgress] = {
            i: entry
            for i, entry in stored.items()
            if i in ch_hashes
            and entry.hash == ch_hashes[i]
            and entry.chunk_chars == BOOK_CHUNK_CHARS
        }
        persisted = len(done)
        last_save_ok = True
        if done:
            await _safe_edit(status, f"📖 Resuming “{title}” — {len(done)}/{total} chapters already done.")

        async def summarize(i: int, ch: dict) -> str:
            ch_title = ch.get("title") or f"Part {i}"

            def make_prompt(part: int, parts: int) -> str:
                label = ch_title if parts == 1 else f"{ch_title} (part {part} of {parts})"
                return CHAPTER_PROMPT.format(
                    chapter_num=i, total=total, chapter_title=label,
                    book_title=title, authors=authors,
                )
            return await summarize_chapter(make_prompt, ch["text"])

        failed: List[int] = []
        consecutive = 0
        for i, ch in enumerate(chapters, 1):
            if i in done:
                continue
            ch_title = ch.get("title") or f"Part {i}"
            await _safe_edit(status, f"📖 Processing “{title}”\n"
                                     f"🧠 Chapter {i}/{total} — {ch_title[:40]}…")
            try:
                done[i] = ChapterProgress(
                    summary=await summarize(i, ch),
                    hash=ch_hashes[i],
                    chunk_chars=BOOK_CHUNK_CHARS,
                )
                if save_progress(pkey, done):
                    persisted = len(done)
                    last_save_ok = True
                else:
                    last_save_ok = False
                consecutive = 0
            except (ProviderRateLimitError, AllProvidersFailedError) as e:
                failed.append(i)
                consecutive += 1
                logger.warning("Book '%s' chapter %d failed: %s", title, i,
                               getattr(e, "attempts", None) or e)
                if consecutive >= BOOK_MAX_CONSECUTIVE_FAILS:
                    if not persisted and last_save_ok:
                        save_note = "No chapters finished yet — send the same file again later."
                    elif last_save_ok:
                        save_note = (
                            f"✅ {persisted} chapters saved — send the same file again later "
                            f"to resume where it stopped."
                        )
                    else:
                        save_note = (
                            f"⚠️ {persisted} chapters saved — progress could not be saved, "
                            f"so re-sending may not resume from here."
                        )
                    await _safe_edit(
                        status,
                        f"⏸️ Paused “{title}” at chapter {i}/{total}: every model is "
                        f"unavailable right now (rate limits / quotas).\n"
                        f"{save_note} /models shows model status.",
                    )
                    return
            await asyncio.sleep(0.5)  # be polite to free-tier rate limits

        # Second chance for isolated failures (cool-downs have usually expired by now)
        for i in list(failed):
            try:
                done[i] = ChapterProgress(
                    summary=await summarize(i, chapters[i - 1]),
                    hash=ch_hashes[i],
                    chunk_chars=BOOK_CHUNK_CHARS,
                )
                if save_progress(pkey, done):
                    persisted = len(done)
                    last_save_ok = True
                else:
                    last_save_ok = False
                failed.remove(i)
            except (ProviderRateLimitError, AllProvidersFailedError) as e:
                logger.warning("Book '%s' chapter %d failed again: %s", title, i, e)
        if failed and len(failed) > total * BOOK_MAX_FAILED_RATIO:
            if not persisted and last_save_ok:
                save_note = "No chapters finished yet — send the same file again later."
            elif last_save_ok:
                save_note = (
                    f"{persisted} chapters saved — send the same file "
                    f"again later to finish."
                )
            else:
                save_note = (
                    f"⚠️ {persisted} chapters saved — progress could not be saved, "
                    f"so re-sending may not resume from here."
                )
            await _safe_edit(
                status,
                f"⏸️ “{title}”: {len(failed)} of {total} chapters could not be summarized "
                f"(models unavailable). {save_note}",
            )
            return

        chapter_notes = [
            {
                "title": ch.get("title") or f"Part {i}",
                "summary": done[i].summary if i in done else (
                    "⚠️ Summary unavailable — every model failed "
                    "for this chapter. Re-send the book with "
                    "`--force` to retry."
                ),
            }
            for i, ch in enumerate(chapters, 1)
        ]

        # Full-text Markdown copy of the book inside the vault (90_Attachments/BookTexts)
        fulltext_name = ""
        if BOOK_FULLTEXT and local_path:
            try:
                fulltext_name = safe_book_filename(title) + ".md"
                fulltext_dir = ATTACHMENTS_DIR / "BookTexts"
                fulltext_dir.mkdir(parents=True, exist_ok=True)
                (fulltext_dir / fulltext_name).write_text(
                    book_to_markdown(book_meta, chapters), encoding="utf-8"
                )
                logger.info(f"Full-text markdown saved: {fulltext_dir / fulltext_name}")
            except Exception as e:
                logger.error(f"Failed to write full-text markdown: {e}")
                fulltext_name = ""

        await _safe_edit(status, f"📚 Synthesizing {total} chapter summaries…")
        synth_prompt = BOOK_SYNTHESIS_PROMPT.format(book_title=title, authors=authors)
        synth_text = ""
        for digest_chars in (300, 120):  # smaller digest if the first is too big
            digest = "\n".join(
                f"Chapter {i} — {n['title']}: "
                f"{n['summary'][:digest_chars].replace(chr(10), ' ')}"
                for i, n in enumerate(chapter_notes, 1)
            )
            try:
                synth_text, _ = await chat(synth_prompt, digest, max_tokens=2000,
                                           max_wait=BOOK_MAX_WAIT)
                break
            except AllProvidersFailedError as e:
                logger.warning("Book synthesis failed (digest %d chars): %s", digest_chars, e)
                if not e.too_large:
                    break
            except ProviderRateLimitError as e:
                logger.warning("Book synthesis rate-limited: %s", e)
                break

        note_dict = _parse_response(synth_text) if synth_text else None
        if not note_dict or not note_dict.get("content"):
            note_dict = {
                "title": f"{title} — Study Notes",
                "category": "books",
                "content": synth_text or (
                    "## 🎯 Synopsis\n_AI synthesis was unavailable (models busy); "
                    "the chapter summaries below are complete._"
                ),
            }

        # Assemble the final note locally: synthesis + one section per chapter
        body = note_dict["content"].rstrip()
        body += "\n\n## 📖 Chapter-by-Chapter\n"
        for i, n in enumerate(chapter_notes, 1):
            body += f"\n### {i}. {n['title']}\n\n{n['summary'].strip()}\n"
        if fulltext_name:
            link = fulltext_name.removesuffix(".md")
            body += (
                f"\n## 📚 Full Text\n"
                f"The complete book converted to Markdown: [[{link}]]\n"
            )
        note_dict["content"] = body

        note_dict.update(
            {
                "source": source,
                "source_type": "book",
                "attachment": attachment,
                "detail_level": detail_level,
                "book_title": title,
                "book_authors": book_meta.get("authors", []),
                "book_year": book_meta.get("year", ""),
            }
        )

        # Task 2: link the book into the Obsidian graph via topic hashtags
        related = [
            str(t).replace(" ", "-") for t in note_dict.get("tags", [])
            if t and str(t).lower() not in ("book", "books")
        ][:5]
        if related:
            note_dict["content"] += (
                "\n\n## 🧭 Related Topics\n"
                + " ".join(f"#{t}" for t in related)
            )

        note_path = write_note_to_vault(note_dict)
        if not note_path:
            await status.edit_text("❌ Could not write to Obsidian vault.")
            return
        recorded = (
            await arecord_processed(fingerprint, "book", source, note_path)
            if fingerprint
            else True
        )
        if not recorded:
            logger.warning(
                "Dedup record failed for book '%s' (%s); keeping checkpoint %s",
                title, note_path, pkey,
            )
        if not failed and recorded:
            clear_progress(pkey)

        words = len((note_dict.get("content") or "").split())
        await status.edit_text(
            f"✅ Study notes ready!\n📂 {note_path}\n\n"
            f"📚 {title}\n✍️ {authors}\n"
            f"📝 ~{words} words of distilled knowledge\n"
            f"📎 Attachment: {attachment or 'none'}",
            disable_web_page_preview=True,
        )
    except ProviderRateLimitError as e:
        logger.error(f"Rate Limit or Quota Exceeded: {e}")
        try:
            await status.edit_text(await _quota_error_text(e))
        except Exception:
            pass
    except AllProvidersFailedError as e:
        logger.error(f"Book pipeline failed — providers exhausted: {e.attempts}")
        try:
            await update.message.reply_text(
                "🚨 Book processing failed — all LLM models are unavailable.\n"
                "Run /models to switch to a working model, then re-send the file."
            )
        except Exception:
            pass
    except Exception as e:
        logger.error("Book pipeline error: %s", e, exc_info=True)
        try:
            await status.edit_text("❌ Book processing failed. The error was logged.")
        except Exception:
            pass
    finally:
        if acquired:
            _active_book_keys.discard(pkey)


async def analyze_and_save(
    update, context, text, detail_level, source, source_type,
    attachment=None, source_kind=None,
    fingerprint: str = "", force: bool = False,
    thumbnail: str = "",
    attachments: Optional[List[str]] = None,
    raw_text: str = "",
    raw_heading: str = "📜 Full Transcription",
):
    """Run AI analysis and persist the resulting knowledge note.

    ``raw_text`` (optional) is appended verbatim at the end of the note under
    a separator heading — used by queued audio so the note contains BOTH the
    AI /detailed-style summary AND the full transcription.

    Returns the string "duplicate" when the dedup gate rejected the content
    (already saved, no --force), True on success; raises on hard failures.
    """
    if await _reject_duplicate(update, fingerprint, force):
        return "duplicate"
    source_url = source if source_type == "link" else ""
    if source_kind is None:
        source_kind = "document"

    try:
        note_dict = await analyze_content(
            text, detail_level, source_url=source_url, source_kind=source_kind
        )
    except ProviderRateLimitError as e:
        logger.error(f"Rate Limit or Quota Exceeded: {e}")
        await _msg(update).reply_text(await _quota_error_text(e))
        e.handled = True
        raise e
    except AllProvidersFailedError as e:
        logger.error(f"All providers failed: {[a.get('error') for a in e.attempts]}")
        await _offer_model_switch(update, context)
        e.handled = True
        raise e
    except Exception as e:
        logger.error("AI analysis failed: %s", e, exc_info=True)
        await _msg(update).reply_text(
            "❌ AI analysis failed. The error was logged — run /models to check providers."
        )
        e.handled = True
        raise e

    if not note_dict:
        await _msg(update).reply_text("❌ AI analysis returned nothing. Check logs.")
        raise ValueError("AI analysis returned nothing")

    note_dict["source"] = source
    note_dict["source_type"] = source_type
    note_dict["attachment"] = attachment
    if attachments:
        note_dict["attachments"] = list(attachments)
    if thumbnail:
        note_dict["thumbnail"] = thumbnail
        note_dict["content"] = f"![[{thumbnail}]]\n\n{note_dict.get('content', '')}"

    preview = (note_dict.get("content") or "")[:400]
    # Part of the one write, so the emergency copy and the search index have it too.
    raw = (raw_text or "").strip()
    if raw:
        note_dict["content"] = (
            f"{note_dict.get('content', '')}\n\n---\n\n## {raw_heading}\n\n{raw}")

    note_path = write_note_to_vault(note_dict)
    if not note_path:
        await _msg(update).reply_text("❌ Could not write to Obsidian vault.")
        raise OSError("Could not write to vault")
    # v1.12 safety net: write_note_to_vault() mirrors every note into the
    # persistent agent-data volume, so a broken rclone/mount chain can't lose it.

    if fingerprint:
        await arecord_processed(fingerprint, source_type, source, note_path)

    msg = f"✅ Saved to vault!\n📂 {note_path}\n\n📝 {note_dict.get('title')}\n---\n{preview}"
    meta = note_dict.get("_meta_info", {})
    if meta:
        model_used = meta.get("model", "unknown")
        usage = meta.get("usage")
        if usage:
            msg += f"\n\n🤖 Model: {model_used} | Tokens: {usage.get('total_tokens', 0)} ({usage.get('prompt_tokens', 0)} in, {usage.get('completion_tokens', 0)} out)"
        else:
            msg += f"\n\n🤖 Model: {model_used} (tokens not reported)"
    
    if low_disk(VAULT_PATH):
        msg += f"\n\n⚠️ Disk space low: {format_disk(VAULT_PATH)}"
    if raw:
        msg += f"\n\n📜 Added to the note: {raw_heading.lstrip('📜 ')}."
    await _msg(update).reply_text(
        msg,
        disable_web_page_preview=True,
    )
    return True


async def _offer_model_switch(update, context):
    """All providers failed — show chain status + picker (model_menu.py)."""
    await offer_model_switch(update, context)


# ---- Model check (only on user request or when quota is exhausted) ----

async def _quota_error_text(e: Exception) -> str:
    """
    Error text for quota exhaustion. Only NOW do we run the auto-switch check —
    never proactively, so no unsolicited "model check" messages are sent.
    """
    provider = getattr(e, "provider", "unknown")
    text = (
        f"⚠️ Quota or rate limit reached on provider {provider}. "
        "Please try again later."
    )
    try:
        report = await validate_and_autoswitch()
    except Exception as ex:
        logger.warning(f"Post-quota autoswitch check failed: {ex}")
        report = None
    if report:
        text += f"\n\n🩺 {report}"
    return text


# ---- Disk-space monitoring (Task: warn when free space < 20%) ----

async def disk_check_job(context: ContextTypes.DEFAULT_TYPE):
    """Runs every DISK_JOB_HOURS: proactively alert if disk is low (anti-spam)."""
    await _maybe_send_disk_alert(context.bot)


async def _maybe_send_disk_alert(bot):
    """Send one proactive alert if disk is low AND the anti-spam cooldown elapsed."""
    global _last_disk_alert
    if not low_disk(VAULT_PATH):
        return
    now = time.time()
    if now - _last_disk_alert < DEFAULT_ALERT_MINUTES * 60:
        return  # too soon since last alert
    _last_disk_alert = now
    text = disk_alert_text(VAULT_PATH)
    chat_id = TELEGRAM_CHAT_ID
    if chat_id:
        try:
            await bot.send_message(chat_id=int(chat_id), text=text)
        except Exception as e:
            logger.error(f"Could not send disk alert: {e}")


# ---- Recent-notes dashboard (vault note — silent, no Telegram messages) ----

async def dashboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Rebuild Recent Notes.md at the vault root (newest per category)."""
    status = StatusMessage(await _msg(update).reply_text("📊 Rebuilding the dashboard…"))
    try:
        await run_with_deadline(status, _dashboard_job(status))
    except Exception as e:
        logger.error(f"Dashboard command failed: {e}", exc_info=True)
        await status.fail("Could not rebuild the dashboard. The error was logged.")


async def _dashboard_job(status):
    path = await _blocking("dashboard", write_dashboard, VAULT_PATH)
    if path:
        await status.update(
            f"📊 Dashboard updated (last {DASHBOARD_DAYS} day(s)):\n"
            f"📄 {path.name} — open it in Obsidian to see the newest notes per category."
        )
    else:
        await status.update(
            f"No notes created in the last {DASHBOARD_DAYS} day(s) — nothing to show yet."
        )


async def dashboard_refresh_job(context: ContextTypes.DEFAULT_TYPE):
    """Weekly silent refresh — only rewrites the vault note, never messages."""
    try:
        path = await asyncio.to_thread(write_dashboard, VAULT_PATH)
        if path:
            logger.info(f"Dashboard auto-refreshed: {path}")
    except Exception as e:
        logger.warning(f"Dashboard refresh failed: {e}")


async def model_refresh_job(context: ContextTypes.DEFAULT_TYPE):
    """Daily model catalog refresh + top-4 probe; notifies only on relevant changes."""
    async def _notify(text: str) -> None:
        if TELEGRAM_CHAT_ID:
            await context.bot.send_message(chat_id=int(TELEGRAM_CHAT_ID), text=text)

    await run_model_refresh(
        refresh_catalog=list_available_models,
        probe=probe_models,
        get_current=get_current_model,
        get_candidates=probe_candidates,
        get_usable_providers=usable_providers,
        provider_of=_provider_from_model,
        load_snapshot=get_refresh_snapshot,
        save_snapshot=set_refresh_snapshot,
        notify=_notify,
        registry_models=lambda: free_models() + paid_models(),
        auto_model=AUTO_MODEL,
    )


async def note_index_job(context: ContextTypes.DEFAULT_TYPE):
    """Periodic vault -> local index sync. Never raises."""
    global _last_index_sync
    try:
        counts = await asyncio.to_thread(note_index.sync_vault, VAULT_PATH)
        _last_index_sync = counts
        logger.info("Note index sync: %s", counts)
    except Exception as e:
        _last_index_sync = {"errors": 1}
        logger.warning("Note index sync failed: %s", e)


async def post_init(application: Application):
    """Startup tasks: command menu, disk checks, dashboard refresh, daily model refresh."""
    try:
        await application.bot.set_my_commands(
            [BotCommand(c.name, c.description) for c in COMMANDS])
    except Exception as e:
        logger.warning("Could not set the command menu: %s", e)

    if application.job_queue:
        application.job_queue.run_repeating(
            disk_check_job,
            interval=DISK_JOB_HOURS * 3600,
            first=45,
            name="disk_check",
            data={"chat_id": TELEGRAM_CHAT_ID},
        )
        application.job_queue.run_repeating(
            dashboard_refresh_job,
            interval=7 * 24 * 60 * 60,
            first=90,
            name="dashboard_refresh",
        )
        if NOTE_INDEX_MINUTES > 0:
            application.job_queue.run_repeating(
                note_index_job,
                interval=NOTE_INDEX_MINUTES * 60,
                first=20,
                name="note_index",
                job_kwargs={"max_instances": 1},
            )
        if MODEL_REFRESH_HOURS > 0:
            application.job_queue.run_repeating(
                model_refresh_job,
                interval=MODEL_REFRESH_HOURS * 3600,
                first=120,
                name="model_refresh",
            )

    # Initial disk check (sends an alert immediately if already low).
    await _maybe_send_disk_alert(application.bot)


def register_commands(app):
    """One CommandHandler per entry of commands_registry (aliases included)."""
    callbacks = {
        "ask": ask_command, "colors": colors_command, "dashboard": dashboard_command,
        "detail": detail_command, "export": export_command, "find": find_command,
        "help": help_command, "learn": learn_command, "models": models_command,
        "organize": organize_command, "queue": queue_command, "research": research_command,
        "status": status_command, "text": text_note_command, "tools": tools_command,
        "voice": voice_note_command,
    }
    slow = {"dashboard", "export", "status"}  # must not hold up other updates
    for c in COMMANDS:
        app.add_handler(CommandHandler(
            [c.name, *c.aliases], callbacks[c.name], block=c.name not in slow))
    app.add_handler(CommandHandler("start", start_command))


def main():
    """Start the Telegram bot."""
    setup_error_logging()
    require_allowlist(ALLOWED_IDS)  # fail closed: never run an open bot by accident
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .rate_limiter(AIORateLimiter())
        .post_init(post_init)
        .build()
    )
    # Allowlist guard — group -1 runs before every other handler and stops
    # propagation for unauthorized senders.
    app.add_handler(TypeHandler(Update, make_guard(ALLOWED_IDS)), group=-1)
    register_commands(app)
    app.add_handler(CallbackQueryHandler(
        organize_callback, pattern=r"^org:(yes|no)$", block=False))  # takes minutes
    app.add_handler(CallbackQueryHandler(detail_callback, pattern=r"^det:"))
    app.add_handler(CallbackQueryHandler(queue_callback, pattern=r"^que:"))
    app.add_handler(CallbackQueryHandler(model_choice_callback, pattern=r"^swm:(auto|[0-9a-f]+)$"))
    app.add_handler(CallbackQueryHandler(model_tools_callback, pattern=r"^mdl:(test|reset)$"))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    app.add_handler(
        MessageHandler(filters.VIDEO | (filters.Document.VIDEO & filters.Document.ALL), handle_video)
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    # Catch-all: any content type no handler claimed gets an answer (Task 8)
    app.add_handler(MessageHandler(filters.ALL, handle_unsupported))
    app.add_error_handler(on_error)
    logger.info("Bot started. Current LLM model: %s", get_current_model())
    # No edited messages: handlers expect update.message, an edit would crash them.
    app.run_polling(allowed_updates=["message", "callback_query"])


async def handle_unsupported(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.info(
        "Received UNSUPPORTED update: %s",
        (update.message.to_dict() if update.message else "?"),
    )
    """Reply to content types the bot can't process yet (stickers, GIFs…)."""
    if update.message and not update.message.text:
        await update.message.reply_text(
            "🤔 I can't process this content type yet.\n"
            "Supported: images/albums, documents (PDF/DOCX/XLSX/TXT/JSON/MD/CSV/EML), links, "
            "e-books, voice/audio, video files and video links."
        )


# ---- Photo / album ingestion (v1.9) ----

ALBUM_HOLD_SECONDS = 3
_album_buffers: dict = {}


def _wants_image_analysis(caption: str) -> bool:
    """/image caption command → detailed analysis like the link flow."""
    return bool(caption) and caption.strip().lower().startswith("/image")


def _staging_content(path: str, file_id: str = "") -> str:
    """Encode a voice queue entry: local path + optional Telegram file_id.

    Storing the file_id lets /voice re-download the audio from Telegram if
    the staging file vanished (container restart, volume rebuild, cleanup).
    """
    if file_id:
        return json.dumps({"path": path, "file_id": file_id}, ensure_ascii=False)
    return path


def _staging_entry(content: str):
    """Parse a queue `content` back into (local_path, file_id)."""
    if isinstance(content, str) and content.strip().startswith("{"):
        try:
            obj = json.loads(content)
            if isinstance(obj, dict):
                return obj.get("path"), obj.get("file_id")
        except Exception:
            pass
    return content, None


async def _redownload_staging(update, context, file_id: str, index: int) -> Optional[str]:
    """Re-download a missing queued audio from Telegram by file_id."""
    if not file_id:
        return None
    chat_id = update.effective_chat.id
    staging = STAGING_DIR / str(chat_id)
    try:
        staging.mkdir(parents=True, exist_ok=True)
        file_obj = await context.bot.get_file(file_id)
        p = await _download_into(None, file_obj, staging)
        logger.info("Re-downloaded missing staging file %d: %s", index, Path(p).name)
        return str(p)
    except Exception as e:
        logger.error("Could not re-download staging file %d: %s", index, e, exc_info=True)
        return None


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Photo/screenshot → LLM vision (extract text+diagrams) → OCR fallback → note."""
    logger.info(
        "Received PHOTO: media_group=%s sizes=%s",
        update.message.media_group_id if update.message else None,
        [p.file_size for p in (update.message.photo or [])],
    )
    # Commands in captions don't reach CommandHandler.
    if (update.message.caption or "").strip().lower().startswith("/learn"):
        await learn_command(update, context)
        return
    media_group_id = update.message.media_group_id
    if media_group_id:
        # Album members are aggregated into ONE event — no per-photo rate limit,
        # otherwise every photo after the first spams the cooldown warning.
        photos = update.message.photo or []
        if not photos:
            return
        await _buffer_album_photo(update, context, photos[-1], media_group_id)
        return

    user_id = update.effective_user.id if update.effective_user else 0
    if await _rate_limited_reply(update, user_id):
        return

    photos = update.message.photo or []
    if not photos:
        await update.message.reply_text("❌ No image received.")
        return
    # NB: we don't keep `photos[-1]` here — _photo_job() re-reads the album
    # from update.message, so a local reference would be dead code.

    status = StatusMessage(await update.message.reply_text("🖼️ Reading image…"))
    await run_with_deadline(
        status,
        _photo_job(update, context, [update.message], status),
    )


async def _buffer_album_photo(update, context, photo, media_group_id):
    """Collect album photos; process the whole group after a short hold."""
    buf = _album_buffers.setdefault(
        media_group_id,
        {"messages": [], "caption": "", "task": None, "context": context},
    )
    buf["messages"].append(update.message)
    # Keep the full Update (has effective_chat / .message.reply_text) — the
    # album job must reply with a real Update, not a bare Message.
    if "first_update" not in buf:
        buf["first_update"] = update
    if update.message.caption:
        buf["caption"] = update.message.caption
    logger.info(
        "Album %s buffered: %d image(s) so far", media_group_id, len(buf["messages"])
    )
    if buf["task"] is None or buf["task"].done():
        try:
            buf["task"] = asyncio.create_task(_process_album(media_group_id))
            # Safety net: a task that dies unobserved must at least scream in
            # the logs (it cannot reach the user if the loop already collapsed).
            buf["task"].add_done_callback(_log_task_exception)
        except Exception as e:
            logger.error("Could not start album task: %s", e, exc_info=True)


def _log_task_exception(task) -> None:
    """done_callback: surface exceptions that would otherwise be swallowed."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        logger.error("Album background task crashed: %s", exc, exc_info=exc)


async def _process_album(media_group_id):
    await asyncio.sleep(ALBUM_HOLD_SECONDS)
    buf = _album_buffers.pop(media_group_id, None)
    if not buf or not buf["messages"]:
        return
    update = buf.get("first_update") or buf["messages"][0]
    if not hasattr(update, "effective_chat"):
        # Legacy buffer without the full Update — rebuild the chat reply target.
        logger.error("Album %s has no first_update; cannot reply", media_group_id)
        return
    logger.info(
        "Album %s processing started (%d images, caption=%r)",
        media_group_id, len(buf["messages"]), buf["caption"][:40],
    )
    status = None
    try:
        status = StatusMessage(
            await update.effective_chat.send_message(
                f"🖼️ Reading album ({len(buf['messages'])} images)…"
            )
        )
        await run_with_deadline(
            status,
            _photo_job(update, buf.get("context"), buf["messages"], status, caption=buf["caption"]),
        )
    except Exception as e:
        # create_task swallows exceptions silently — the user would get NO
        # response at all. Always report what happened (real cause when the
        # error was not already surfaced downstream).
        logger.error("Album %s processing failed: %s", media_group_id, e, exc_info=True)
        if not getattr(e, "handled", False):
            try:
                if status is None:
                    # even the initial status message failed — reply directly
                    await update.effective_chat.send_message(
                        f"❌ Album processing failed: {e}"
                    )
                else:
                    await status.fail(
                        f"Album processing failed: {e}\n"
                        "Try sending the images again (or one by one)."
                    )
            except Exception:
                logger.error("Could not deliver album failure message", exc_info=True)
    finally:
        _album_buffers.pop(media_group_id, None)


class PhotoDownloadError(Exception):
    """Raised when a Telegram media download fails after retries."""


class FileTooBigError(PhotoDownloadError):
    """Media exceeds the Telegram Bot API 20MB download limit."""


async def _download_into(media, file_obj, dest_dir) -> str:
    """Download into dest_dir under the file's own name, never overwriting.

    download_to_drive() needs a file path: given a directory it raises.
    """
    name = Path(getattr(media, "file_name", None) or "").name[-120:]
    if not name.strip(". "):
        suffix = Path(getattr(file_obj, "file_path", None) or "").suffix
        name = f"{getattr(file_obj, 'file_unique_id', None) or 'file'}{suffix}"
    dest = Path(dest_dir) / name
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}-{time.time_ns()}{dest.suffix}")
    return str(await file_obj.download_to_drive(dest))


async def _download_telegram_file(media, dest_dir: str, what: str = "file") -> str:
    """Robustly download a Telegram File to dest_dir.

    - Pre-checks file_size against the Bot API 20MB limit (raises FileTooBigError).
    - Retries once on transient network errors, then falls back to
      download_to_memory + manual write.
    Returns the local file path. Raises PhotoDownloadError with the real
    exception chained, so callers can show an honest error message.
    """
    size = getattr(media, "file_size", None) or 0
    if size > TELEGRAM_DOWNLOAD_LIMIT:
        raise FileTooBigError(
            f"{size / (1024 * 1024):.0f}MB exceeds the 20MB Bot API limit"
        )
    last_exc: Optional[Exception] = None
    for attempt in (1, 2):
        try:
            file_obj = await media.get_file()
            return await _download_into(media, file_obj, dest_dir)
        except Exception as e:
            last_exc = e
            logger.warning(
                "%s download attempt %d/2 failed: %s [%s]",
                what, attempt, e, type(e).__name__,
            )
            await asyncio.sleep(1)
    # Last resort: in-memory download (survives odd drive-write failures)
    try:
        file_obj = await media.get_file()
        buf = await file_obj.download_as_bytearray()
        suffix = Path(getattr(media, "file_name", None) or "").suffix or ".bin"
        dest = Path(dest_dir) / f"{what.replace(' ', '_').replace('/', '-')}-{time.time_ns()}{suffix}"
        dest.write_bytes(bytes(buf))
        logger.info("%s downloaded via memory fallback (%d bytes)", what, len(buf))
        return str(dest)
    except Exception as e:
        last_exc = e
    logger.error("%s download failed for good: %s [%s]",
                 what, last_exc, type(last_exc).__name__, exc_info=True)
    raise PhotoDownloadError(
        f"{type(last_exc).__name__}: {last_exc}"
    ) from last_exc


def _download_error_text(what: str, err: Exception) -> str:
    """Honest, actionable download-failure message (no wrong 20MB blame)."""
    if isinstance(err, FileTooBigError):
        return (
            f"❌ This {what} is too big for the Telegram Bot API "
            "(downloads are capped at 20MB). Compress it or send a link instead."
        )
    return (
        f"❌ Could not download the {what} from Telegram.\n"
        f"Real error: {redact(err)}\n"
        "It may be a temporary network issue — try again in a moment."
    )


async def _photo_job(update, context, messages, status, caption: str = ""):
    """Download N photos → fingerprint → vision/OCR extraction → analyze_and_save."""
    with tempfile.TemporaryDirectory() as tmp:
        paths: list = []
        for i, msg in enumerate(messages, 1):
            photo = msg.photo[-1] if msg.photo else None
            if photo is None:
                continue
            try:
                p = await _download_telegram_file(
                    photo, tmp, what=f"photo {i} of {len(messages)}"
                )
            except Exception as e:
                logger.error(
                    "Photo %d/%d download failed (media_group=%s): %s",
                    i, len(messages),
                    getattr(msg, "media_group_id", None), e, exc_info=True,
                )
                await status.fail(_download_error_text(f"photo {i}/{len(messages)}", e))
                return
            paths.append(str(p))
        if not paths:
            await status.fail("No image data received.")
            return

        # Combined fingerprint so re-sending the same album is deduped.
        fps = [
            await asyncio.to_thread(compute_file_fingerprint, p) for p in paths
        ]
        fingerprint = (
            fps[0]
            if len(fps) == 1
            else f"image-album::{hashlib.sha256(','.join(fps).encode()).hexdigest()}"
        )
        if not caption and messages:
            caption = messages[0].caption or ""
        force = _wants_force(caption)
        # /image caption command → force the detailed-analysis flow (like links)
        image_cmd = _wants_image_analysis(caption)
        if await _reject_duplicate(update, fingerprint, force):
            return

        # NB: attachments are saved once, further below, via _save_attachments()
        # (which also feeds analyze_and_save). Saving here as well would copy
        # the same file twice and leave an orphan in 90_Attachments when the
        # handwritten route (which embeds no attachment) returns early.
        detail = _caption_detail(update, caption)
        if image_cmd:
            detail = "detailed"

        # --- HANDWRITTEN route (v1.10, DEV): verbatim transcription, no summarization ---
        if detail == "handwritten":
            await _handwritten_job(update, context, paths, status, fingerprint, force)
            return

        # Snapshot the active TEXT model — /image uses vision models (free chain
        # → paid Gemini) and must leave the user's model choice untouched.
        prev_model = get_current_model()
        try:
            extracted = await vision_extract(paths, detailed=image_cmd)
        except Exception as e:
            logger.error("Vision extraction failed for %d image(s): %s",
                         len(paths), e, exc_info=True)
            await status.fail(
                "The vision model could not process these images "
                "(unsupported format, too large, or provider error)."
            )
            return
        if not extracted:
            await status.fail("Could not read any content from these images.")
            return
        source_name = Path(paths[0]).name
        source_label = "photograph" if len(paths) == 1 else f"album of {len(paths)} photos"
        # Attach ALL originals to the note (gallery embeds in Obsidian)
        attachments = _save_attachments(paths)

    await status.update("🧠 Interpreting image content…")
    # analyze_and_save() sends its own "✅ Saved" / duplicate replies;
    # its return value needs no handling here.
    await analyze_and_save(
        update,
        context,
        extracted,
        detail,
        source=f"telegram-{source_label}::{source_name}",
        source_type="image",
        source_kind="image",
        attachment=attachments[0] if attachments else None,
        attachments=attachments,
        fingerprint=fingerprint,
        force=force,
    )
    # Restore the model that was active before the /image vision chain ran
    if get_current_model() != prev_model:
        set_current_model(prev_model)
        logger.info("Restored previous text model after /image: %s", prev_model)


async def _handwritten_job(update, context, paths, status, fingerprint, force):
    """Handwritten photos → verbatim transcription (pt-PT) → direct note, no summarization."""
    await status.update("✍️ Transcribing handwritten note (pt-PT)…")
    try:
        text = await transcribe_handwritten(paths)
    except Exception as e:
        logger.error(f"Handwritten transcription failed: {e}")
        await status.fail(f"Handwritten transcription failed: {redact(e)}")
        return
    if not text:
        await status.fail("Could not read the handwriting. Ensure the photo is well lit.")
        return

    # Reuse the META_JSON parser: the model outputs body + META_JSON line.
    note_dict = _parse_response(text)
    body = note_dict.get("content") or text if note_dict else text
    # Strip any META_JSON remnants from body display
    import re as _re

    if body:
        body = _re.sub(r"\n?META_JSON:\s*\{.*\}\s*$", "", body, flags=_re.S).strip()
    if not note_dict:
        note_dict = {
            "title": "Handwritten Note",
            "category": "uncategorized",
            "tags": ["handwritten"],
        }
    note_dict.update(
        {
            "content": body or note_dict.get("content", text),
            "source": f"telegram-handwritten::{Path(paths[0]).name}",
            "source_type": "handwritten",
            "detail_level": "handwritten",
            "tags": list(dict.fromkeys(["handwritten"] + note_dict.get("tags", []))),
        }
    )
    note_path = write_note_to_vault(note_dict)
    if not note_path:
        await status.fail("Could not write to Obsidian vault.")
        return
    await arecord_processed(fingerprint, "handwritten", note_dict["source"], note_path)
    await status.update(
        f"✍️ Handwritten note saved!\n📂 {note_path}\n📝 {note_dict.get('title')}\n\n"
        "⚠️ Feature in development — verify the transcription made sense."
    )


if __name__ == "__main__":
    main()