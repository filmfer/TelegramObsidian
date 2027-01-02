"""Telegram → Gemini → Obsidian Knowledge Agent."""
import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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

from access_control import load_allowed_ids, make_guard, require_allowlist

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
    RESEARCH_PROMPT,
    CATEGORIES,
    _parse_response,
    analyze_content,
)
from llm.provider import chat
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
    get_refresh_snapshot,
    list_available_models,
    probe_candidates,
    probe_models,
    set_current_model,
    set_refresh_snapshot,
    usable_providers,
    validate_and_autoswitch,
)
from log_redaction import install as redact_logs, redact
from llm.book_summarizer import BOOK_MAX_WAIT, summarize_chapter
from model_menu import (
    model_choice_callback,
    model_tools_callback,
    models_command,
    offer_model_switch,
)
from storage.book_progress import (
    clear_progress,
    load_progress,
    progress_key,
    save_progress,
)
from storage.vault_writer import (
    derive_detail_level,
    get_vault_root,
    warn_if_not_mountpoint,
    write_note_to_vault,
)
from storage.vault_organizer import apply_merge_report, build_merge_plan, make_keyword_suggester
from storage.dashboard import write_dashboard
from storage.emergency_export import (
    export_all,
    export_root,
    note_write_lag,
    scan_hazardous_notes,
)
from storage.dedup_store import (
    acheck_duplicate,
    arecord_processed,
    compute_file_fingerprint,
    compute_text_fingerprint,
    compute_url_fingerprint,
    init_db,
    pending_add,
    pending_clear,
    pending_delete,
    pending_expire,
    pending_list,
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
    free_percent,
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
# Owner chat for proactive alerts + /vault guard. Normalized to int: Telegram
# chat ids are ints, and `int != str` would silently block the /vault command
# even when TELEGRAM_CHAT_ID is correctly configured in .env.
_chat_id_raw = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
TELEGRAM_CHAT_ID = int(_chat_id_raw) if _chat_id_raw.isdigit() else None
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

DETAIL_LEVELS = {"summarize", "detailed", "precise", "raw", "book", "handwritten"}
# Book pipeline tuning
BOOK_MAX_CHAPTERS = int(os.getenv("BOOK_MAX_CHAPTERS", "60"))
BOOK_FULLTEXT = os.getenv("BOOK_FULLTEXT", "true").strip().lower() in ("1", "true", "yes")
BOOK_MAX_CONSECUTIVE_FAILS = 3
BOOK_MAX_FAILED_RATIO = 0.1  # write the note with placeholders up to 10% failed chapters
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
# Disk-warning cooldown (Task: low-disk alerts)
_last_disk_alert: float = 0.0
DISK_ALERT_SECONDS = DEFAULT_ALERT_MINUTES * 60
# Long videos are transcribed and summarised part by part.
VIDEO_TIMEOUT_SECONDS = 7200
_videos_running: set = set()  # fingerprints being processed (jobs run in the background)


def _wants_force(text: Optional[str]) -> bool:
    """True when the user appended '--force' to a caption/message."""
    return bool(text) and "--force" in text.lower()


async def _reject_duplicate(update: Update, fingerprint: str, force: bool) -> bool:
    """Return True (and notify the user) if this content was already saved."""
    if not fingerprint or force:
        return False
    dup = await acheck_duplicate(fingerprint)
    if not dup:
        return False
    await update.message.reply_text(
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
    await update.message.reply_text(
        "🤖 Obsidian Knowledge Agent ready.\n\n"
        "Send me:\n"
        "• Documents (PDF/DOCX/XLSX/TXT/JSON/MD/CSV/EML)\n"
        "• E-books (EPUB/MOBI/AZW/DJVU/FB2/LIT) → deep study notes\n"
        "• Links (https://…)\n"
        "• Photos/screenshots 🖼️ — caption /image for detailed analysis\n"
        "• Plain text thoughts — queued, then /text creates the note\n"
        "• Voice messages 🎙️ — queued, then /voice transcribes & notes\n\n"
        "/image — (caption on a photo/album) detailed analysis + all\n"
        "        original images embedded as a gallery in the note\n"
        "/text — build a note from queued text messages\n"
        "/voice · /audio — transcribe queued audio into one note; used as a\n"
        "        caption on a voice message or audio file it transcribes\n"
        "        immediately (same behaviour for both)\n"
        "/queue — see what's waiting\n"
        "/research <topic> — deep web research, cited sources\n"
        "/ask <question> — ask your notes (optional #Folder first); reply to an answer to follow up\n"
        "/find <words> — search your notes (no AI)\n"
        "/tools <need> — tools/apps/links saved in your notes\n"
        "/colors <style> — palettes, fonts and design ideas from your notes\n"
        "Detail levels: /summarize /detailed /precise /raw /book /handwritten\n"
        "(handwritten = transcribe handwritten notes, pt-PT; /learn first to train)\n"
        "LLM models: /models\n"
        "/disk — check vault disk space\n"
        "/vault — verify vault sync health (rclone mount + write test)\n"
        "/vaultsync — deep sync check (mountpoint, write, hazards)\n"
        "/syncstatus — estado do watchdog de sync imediato p/ GDrive\n"
        "/syncstatus force — força rclone copy completo ao Drive\n"
        "/export — snapshot do vault ao volume persistente\n"
        "/organize preview — tidy sparse categories into broad ones (plan only)\n"
        "/organize — apply the proposed category merges (asks confirmation)\n"
        "/dashboard — rebuild the \"Recent Notes\" note (newest per category)\n\n"
        "Duplicates are detected automatically — send with '--force' to override."
    )


async def vault_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Check vault health: mount status, write access, disk space."""
    import subprocess

    chat_id = update.effective_chat.id
    if TELEGRAM_CHAT_ID is not None and chat_id != TELEGRAM_CHAT_ID:
        return  # not the owner chat — ignore silently

    await update.message.reply_text("🔍 Checking vault health…")

    checks = []
    healthy = True

    # 1. Check vault is accessible
    try:
        result = subprocess.run(
            ["ls", "-1", str(VAULT_PATH)],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0:
            items = result.stdout.strip().split("\n")
            checks.append(f"✅ Vault accessible ({len(items)} items)")
        else:
            checks.append("❌ Vault NOT accessible (Transport endpoint disconnected)")
            healthy = False
    except Exception as e:
        checks.append(f"❌ Vault check failed: {e}")
        healthy = False

    # 2. Check write access
    try:
        test_file = Path(VAULT_PATH) / f".vault_check_{int(time.time())}.txt"
        test_file.write_text("ok")
        test_file.unlink()
        checks.append("✅ Write test passed")
    except Exception as e:
        checks.append(f"❌ Write test failed: {e}")
        healthy = False

    # 3. Check disk space
    try:
        stat = os.statvfs(str(VAULT_PATH))
        free_gb = (stat.f_bavail * stat.f_frsize) / (1024**3)
        total_gb = (stat.f_blocks * stat.f_frsize) / (1024**3)
        pct = (stat.f_blocks - stat.f_bavail) / stat.f_blocks * 100
        checks.append(f"💾 Disk: {free_gb:.1f}GB free / {total_gb:.1f}GB total ({pct:.0f}% used)")
        if free_gb < 1:
            checks.append("⚠️ Low disk space!")
            healthy = False
    except Exception as e:
        checks.append(f"⚠️ Disk check failed: {e}")

    # 4. Count recent notes
    try:
        recent = 0
        cutoff = time.time() - 86400  # 24h
        for f in Path(VAULT_PATH).rglob("*.md"):
            if f.stat().st_mtime > cutoff:
                recent += 1
        checks.append(f"📝 Notes created (24h): {recent}")
    except Exception as e:
        logger.warning(f"Vault note-count check failed: {e}")

    # 5. Emergency-export mirror status (v1.12 safety net)
    try:
        mirrored_count = export_root()
        n = sum(1 for _ in mirrored_count.rglob("*.md")) if mirrored_count.is_dir() else 0
        checks.append(f"🛟 Emergency mirror: {n} notes" if mirrored_count.is_dir() else "🛟 Emergency mirror: not initialized")
    except Exception as e:
        logger.warning(f"Emergency mirror status check failed: {e}")

    # 6. Hazardous dirs inside the vault (secrets synced to Drive risk)
    try:
        hazards = scan_hazardous_notes(VAULT_PATH)
        if hazards:
            healthy = False
            checks.append(
                f"🚨 Hazardous dir inside vault: {', '.join(hazards)} — "
                "may contain secrets (.env/rclone.conf) being synced to Drive. "
                "Remove them from the vault and rotate the credentials."
            )
    except Exception as e:
        logger.warning(f"Hazard scan failed: {e}")

    # Build response
    status = "✅ HEALTHY" if healthy else "❌ ISSUES FOUND"
    response = f"🏥 Vault Health: {status}\n\n" + "\n".join(checks)

    if not healthy:
        response += (
            "\n\n🔧 If the vault/sync is the issue, on the HOST run:\n"
            "  mount | grep rclone\n"
            "  systemctl status rclone-gdrive --no-pager | head\n"
            "  docker inspect obsidian-agent --format '{{range .Mounts}}{{.Source}}->{{.Destination}} {{end}}'\n"
            "  rclone ls gdrive: --max-depth 1\n"
        )

    await update.message.reply_text(response)


async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manual /export — mirror the whole vault into the persistent volume."""
    chat_id = update.effective_chat.id
    if TELEGRAM_CHAT_ID is not None and chat_id != TELEGRAM_CHAT_ID:
        return  # not the owner chat — ignore silently
    await update.message.reply_text("📦 Exporting vault snapshot to persistent volume…")
    try:
        result = await asyncio.to_thread(export_all)
        if result["errors"]:
            await update.message.reply_text(
                f"🛟 Export finished with {len(result['errors'])} error(s): "
                f"{result['files']} files, {result['bytes']} bytes total.\n"
                f"First error: {result['errors'][0]}"
            )
        else:
            await update.message.reply_text(
                f"🛟 Export complete: {result['files']} files, "
                f"{(result['bytes'] / 1048576):.1f} MB → {export_root()}"
            )
    except Exception as e:
        logger.error(f"Export command failed: {e}", exc_info=True)
        await update.message.reply_text("❌ Export failed. The error was logged.")


async def vaultsync_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Deeper /vaultsync health: mount, write test, note lag, hazards, host hints."""
    chat_id = update.effective_chat.id
    if TELEGRAM_CHAT_ID is not None and chat_id != TELEGRAM_CHAT_ID:
        return  # not the owner chat — ignore silently

    await update.message.reply_text("🔍 Running vault-sync deep check…")

    lines: List[str] = []
    issues = 0

    # A. Is /data/vault an actual mountpoint?
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            is_mount = any(
                len(p) > 1 and p[1] == str(Path(VAULT_PATH))
                for p in (line.split() for line in f)
            )
        lines.append(f"🔗 Mountpoint /data/vault: {'✅ yes' if is_mount else '❌ no'}")
        if not is_mount:
            issues += 1
            lines.append("   → notes would sit in the container layer, never reaching Drive")
    except FileNotFoundError:
        lines.append("ℹ️  /proc/mounts unavailable (local dev) — skipping mountpoint check")

    # B. Write test
    try:
        probe = Path(VAULT_PATH) / f".sync_probe_{int(time.time())}.txt"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        lines.append("✍️  Write test: ✅")
    except Exception as e:
        issues += 1
        lines.append(f"✍️  Write test: ❌ {e}")

    # C. How many notes in the last 24h?
    recent = await asyncio.to_thread(note_write_lag, 1)
    lines.append(f"📝 Notes written in last 24h: {recent}")
    if recent == 0:
        issues += 1
        lines.append("   → filter may be 0 for legit reasons; if you DID send notes see above")

    # D. Hazardous dirs (secrets synced to Drive)
    try:
        hazards = scan_hazardous_notes(VAULT_PATH)
        if hazards:
            issues += 1
            lines.append(
                f"🚨 Hazard: {', '.join(hazards)} inside vault — "
                "∘ .env / rclone.conf could be exposed on Google Drive"
            )
        else:
            lines.append("🧹 No hazardous dirs found inside the vault")
    except Exception as e:
        logger.warning(f"Hazard scan failed: {e}")

    verdict = "✅ SYNC HEALTHY" if issues == 0 else f"⚠️ {issues} issue(s)"
    response = f"🧭 VaultSync: {verdict}\n\n" + "\n".join(lines)

    if issues:
        response += (
            "\n\n🔧 On the HOST, realign the chain:\n"
            "  mount | grep rclone\n"
            "  systemctl status rclone-gdrive --no-pager | head\n"
            "  docker inspect obsidian-agent --format "
            "'{{range .Mounts}}{{.Source}}->{{.Destination}} {{\"\\n\"}}{{end}}'\n"
            "  # if bind source ≠ rclone mount point:\n"
            "  #   add OBSIDIAN_VAULT_HOST_PATH=<rclone mount> to .env\n"
            "  docker compose up -d\n"
        )
    await update.message.reply_text(response, disable_web_page_preview=True)


async def syncstatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Report the immediate-sync watchdog health; optionally force a full push.

    /syncstatus            → show watchdog + mount status
    /syncstatus force      → run a full `rclone copy` of the vault to Drive

    Notes: the bot runs on the same Ubuntu host as the rclone mount, so it can
    inspect the local systemd service and invoke rclone directly.
    """
    chat_id = update.effective_chat.id
    if TELEGRAM_CHAT_ID is not None and chat_id != TELEGRAM_CHAT_ID:
        return  # not the owner chat — ignore silently

    text = (update.message.text or "").strip().lower()
    force = "force" in text

    await update.message.reply_text("🔎 Checking immediate-sync watchdog…")

    lines: List[str] = []
    issues = 0
    import shutil
    import subprocess

    # 1. Service active?
    svc = "sync-immediate"
    if shutil.which("systemctl"):
        try:
            out = subprocess.run(
                ["systemctl", "is-active", svc], capture_output=True, text=True, timeout=10
            ).stdout.strip()
        except Exception as e:
            out = f"error:{e}"
        ok = out in ("active", "activating")
        lines.append(f"🛡️  Watchdog {svc}: {'✅ active' if ok else f'❌ {out}'}")
        if not ok:
            issues += 1
            lines.append("   → restart:  systemctl restart sync-immediate")
    else:
        lines.append("ℹ️  systemctl not available — watchdog status unknown")

    # 2. Last sync activity from the watchdog log
    log = "/var/log/sync-immediate.log"
    if Path(log).exists():
        try:
            tail = subprocess.run(
                ["tail", "-3", log], capture_output=True, text=True, timeout=10
            ).stdout.strip().splitlines()
            if tail:
                lines.append("📜 Last watchdog entries:")
                lines.extend(f"    {t}" for t in tail)
        except Exception as e:
            lines.append(f"⚠️  Could not read {log}: {e}")
    else:
        lines.append("ℹ️  No watchdog log yet — service may not have written")

    # 3. Mountpoint present?
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            is_mount = any(
                len(p) > 1 and p[1] == str(Path(VAULT_PATH))
                for p in (line.split() for line in f)
            )
        lines.append(f"🔗 Mountpoint {VAULT_PATH}: {'✅' if is_mount else '❌ missing'}")
        if not is_mount:
            issues += 1
    except FileNotFoundError:
        lines.append("ℹ️  /proc/mounts unavailable (local dev)")

    # 4. Optional: force a full push
    if force:
        lines.append("🚀 Full sync requested — running rclone copy…")
        proc = await asyncio.create_subprocess_exec(
            "rclone", "copy", str(VAULT_PATH), "gdrive:",
            "--config", "/root/.config/rclone/rclone.conf",
            "--transfers", "6",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        # communicate() drains the pipe while waiting; wait() + PIPE can deadlock
        # once rclone's output fills the OS pipe buffer.
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=900)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            out = b""
            issues += 1
            lines.append("❌ rclone copy timed out after 15 min (killed).")
        else:
            if proc.returncode == 0:
                lines.append("✔  rclone copy finished.")
            else:
                issues += 1
                lines.append(f"❌ rclone copy failed (exit {proc.returncode}).")
        last = out.decode("utf-8", "ignore").splitlines()[-4:]
        if last:
            logger.info("syncstatus force rclone output tail: %s", " | ".join(last))
            lines.extend(f"    {t}" for t in last)

    verdict = "✅ immediate-sync OK" if issues == 0 else f"⚠️ {issues} issue(s)"
    response = f"⚡ SyncStatus: {verdict}\n\n" + "\n".join(lines)

    if issues:
        response += (
            "\n\n🔧 On the HOST:\n"
            "  systemctl restart sync-immediate\n"
            "  tail -f /var/log/sync-immediate.log\n"
        )
    # Plain text on purpose: log/rclone lines contain _ * ` that break Markdown parsing.
    await update.message.reply_text(response, disable_web_page_preview=True)


async def set_detail_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    level = update.message.text.lstrip("/").strip().lower()
    if level in DETAIL_LEVELS:
        context.user_data["detail_level"] = level
        await update.message.reply_text(f"✅ Detail level set to: {level}")
    else:
        await update.message.reply_text(
            "❌ Unknown level. Use /summarize, /detailed, /precise, /raw, or /book."
        )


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
    detail_level = (
        derive_detail_level(caption)
        if caption
        else context.user_data.get("detail_level", "detailed")
    )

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


async def _queue_document_as_voice(update, context):
    """Audio files sent as documents join the /voice queue (same as voice notes)."""
    media = update.message.document
    if _too_large(media):
        logger.info(
            "Rejected oversized audio document: %.1fMB",
            (media.file_size or 0) / (1024 * 1024),
        )
        await update.message.reply_text(_too_large_text(media))
        return
    caption = (update.message.caption or "").strip()
    if "research" in caption.lower():
        status = StatusMessage(await update.message.reply_text("🎙️ Transcribing audio…"))
        await run_with_deadline(status, _voice_research_job(update, context, media, status))
        return
    chat_id = update.effective_chat.id
    staging = STAGING_DIR / str(chat_id)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        local_path = await _download_telegram_file(media, staging, what="audio document")
    except Exception as e:
        logger.error("Could not download audio document: %s", e, exc_info=True)
        await update.message.reply_text(_download_error_text("audio", e))
        return
    # Caption /audio → transcribe & create the note immediately (like /image).
    if caption.lower().lstrip("/").startswith(("audio", "voice")):
        status = StatusMessage(await update.message.reply_text("🎙️ Transcribing audio…"))
        item = {
            "id": 0,
            "content": _staging_content(str(local_path), getattr(media, "file_id", "")),
            "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        await run_with_deadline(status, _voice_queue_job(update, context, [item], status))
        return
    n = await asyncio.to_thread(
        pending_add, chat_id, "voice",
        _staging_content(str(local_path), getattr(media, "file_id", "")),
    )
    await update.message.reply_text(
        f"🎙️ Audio queued ({n} in the queue).\n"
        "Keep sending more, or /voice to transcribe and create the note."
    )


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
            detail = (
                derive_detail_level(update.message.caption)
                if update.message.caption
                else "detailed"
            )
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
    n = await asyncio.to_thread(pending_add, update.effective_chat.id, "text", text)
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
        hw_path = await file_obj.download_to_drive(staging)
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
    chat_id = update.effective_chat.id
    await asyncio.to_thread(pending_expire, PENDING_QUEUE_TTL_HOURS)
    items = await asyncio.to_thread(pending_list, chat_id, "text")
    if not items:
        await update.message.reply_text(
            "📭 No queued text messages. Send me plain text first, then /text."
        )
        return

    combined = "\n\n---\n\n".join(
        f"[{it['received_at']}]\n{it['content']}" for it in items
    )
    detail = context.user_data.get("detail_level", "detailed")
    status = StatusMessage(
        await update.message.reply_text(f"📝 Creating your note from {len(items)} messages…")
    )
    logger.info(
        "Queue[text] chat=%s: processing %d item(s) (ids=%s)",
        chat_id, len(items), [it["id"] for it in items],
    )
    ids = [it["id"] for it in items]
    result = None
    try:
        # run_with_deadline() returns the TIMEOUT sentinel (never raises for
        # timeouts) — see notifications.py for why it's an object() compared
        # with `is`. On timeout we return EARLY, deliberately skipping the
        # queue cleanup below, so the items stay queued for a later /text.
        result = await run_with_deadline(
            status, _text_note_job(update, context, combined[:12000], detail, status)
        )
        if result is TIMEOUT:
            logger.warning("Queue[text] chat=%s: timed out — items kept for retry", chat_id)
            return
    except Exception as e:
        logger.error(
            "Queue[text] chat=%s: unrecoverable error — items will be cleared",
            chat_id, exc_info=True,
        )
        if not getattr(e, "handled", False):
            await status.fail(f"❌ Could not create the note: {redact(e)}")
        # Fall through to cleanup below (terminal failure — keep queue cleared).
    # Terminal outcome (True, "duplicate", or unrecoverable error) → clear the queue.
    # Items are kept ONLY on timeout (handled in the branch above).
    if result is True or result == "duplicate" or result is None:
        deleted = await asyncio.to_thread(pending_delete, ids)
        if deleted == 0 and ids:
            logger.warning(
                "Queue[text] chat=%s: pending_delete cleared 0 — fallback pending_clear",
                chat_id,
            )
            deleted = await asyncio.to_thread(pending_clear, chat_id, "text")
        logger.info(
            "Queue[text] chat=%s: cleared %d item(s) after outcome=%r",
            chat_id, deleted, result,
        )


async def voice_note_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Transcribe every queued audio, merge, and create one note."""
    chat_id = update.effective_chat.id
    await asyncio.to_thread(pending_expire, PENDING_QUEUE_TTL_HOURS)
    items = await asyncio.to_thread(pending_list, chat_id, "voice")
    if not items:
        await update.message.reply_text(
            "📭 No queued audio messages. Send me a voice note first, then /voice."
        )
        return

    status = StatusMessage(
        await update.message.reply_text(f"🎙️ Transcribing {len(items)} audio(s)…")
    )
    logger.info(
        "Queue[voice] chat=%s: processing %d item(s) (ids=%s)",
        chat_id, len(items), [it["id"] for it in items],
    )
    ids = [it["id"] for it in items]
    result = None
    try:
        # Same timeout contract as the text queue above: TIMEOUT → early
        # return so queued voice items survive for a later /voice retry.
        result = await run_with_deadline(status, _voice_queue_job(update, context, items, status))
        if result is TIMEOUT:
            logger.warning("Queue[voice] chat=%s: timed out — items kept for retry", chat_id)
            return
    except Exception as e:
        logger.error(
            "Queue[voice] chat=%s: unrecoverable error — items will be cleared",
            chat_id, exc_info=True,
        )
        if not getattr(e, "handled", False):
            await status.fail(f"❌ Could not create the note: {redact(e)}")
        # Fall through to cleanup below (terminal failure — keep queue cleared).
    # Terminal outcome (True, "duplicate", or unrecoverable error) → clear the queue.
    # Items are kept ONLY on timeout (handled in the branch above).
    if result is True or result == "duplicate" or result is None:
        deleted = await asyncio.to_thread(pending_delete, ids)
        if deleted == 0 and ids:
            logger.warning(
                "Queue[voice] chat=%s: pending_delete cleared 0 — fallback pending_clear",
                chat_id,
            )
            deleted = await asyncio.to_thread(pending_clear, chat_id, "voice")
        logger.info(
            "Queue[voice] chat=%s: cleared %d item(s) after outcome=%r",
            chat_id, deleted, result,
        )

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
            logger.error(f"Queued audio {i} transcription failed: {e}")
            transcripts.append(
                f"[{item.get('received_at', '?')}]\n(transcription failed: {e})"
            )

    # Never create a bogus "missing staging files" note.
    if not any_transcribed:
        await status.fail(
            "None of the queued audio could be transcribed — the files are "
            "unavailable and could not be re-downloaded. Send the audio again."
        )
        return False

    full_transcript = "\n\n---\n\n".join(transcripts).strip()
    summary_src = full_transcript[:12000]  # bounded excerpt for the LLM
    detail = context.user_data.get("detail_level", "detailed")
    await status.update("✍️ Creating your note…")
    result = await analyze_and_save(
        update, context, summary_src, detail,
        source="telegram-voice::queued batch",
        source_type="voice",
        source_kind="text",
        fingerprint=compute_text_fingerprint(summary_src),
        raw_text=full_transcript,
    )

    # Cleanup staging files ONLY if success
    if result:
        for item in items:
            p, _ = _staging_entry(item.get("content", ""))
            if not p:
                continue
            try:
                Path(p).unlink(missing_ok=True)
            except OSError as e:
                logger.warning("Could not delete staging file: %s", e)
    return result


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show how many items are waiting in the /text and /voice queues."""
    chat_id = update.effective_chat.id
    await asyncio.to_thread(pending_expire, PENDING_QUEUE_TTL_HOURS)
    texts = await asyncio.to_thread(pending_list, chat_id, "text")
    voices = await asyncio.to_thread(pending_list, chat_id, "voice")
    await update.message.reply_text(
        f"📋 Queued for this chat:\n"
        f"📝 Text: {len(texts)} → /text to process\n"
        f"🎙️ Audio: {len(voices)} → /voice to process\n\n"
        "Items expire after "
        f"{PENDING_QUEUE_TTL_HOURS}h."
    )


# ---- /organize (Task 3) ----

async def organize_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Merge sparse category folders. '/organize preview' only shows the plan."""
    preview = bool(context.args) and context.args[0].lower() == "preview"
    status = StatusMessage(await update.message.reply_text("🧹 Analyzing vault categories…"))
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


async def organize_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Apply or cancel the stored merge plan."""
    query = update.callback_query
    await query.answer()
    plan = context.user_data.get("organize_plan")
    if not plan:
        await query.edit_message_text("⌛ The proposal expired — run /organize again.")
        return
    if query.data == "org:no":
        context.user_data.pop("organize_plan", None)
        await query.edit_message_text("❌ Cancelled — nothing was moved.")
        return

    await query.edit_message_text(
        "🧹 Moving notes slowly (Google Drive rate limits)… this can take a few minutes."
    )
    report = await asyncio.to_thread(apply_merge_report, VAULT_PATH, plan)
    context.user_data.pop("organize_plan", None)
    lines = [f"✅ Organized: {report.moved} notes moved."]
    if report.aborted:
        lines[0] = f"⚠️ Stopped after repeated errors: {report.moved} notes moved."
        lines.append("Google Drive / the vault mount looks unhealthy — check it, then run /organize again.")
    elif report.remaining:
        lines.append(f"{report.remaining} notes left — run /organize again to continue.")
    if report.failed and not report.aborted:
        lines.append(f"{report.failed} notes could not be moved (see logs).")
    lines.append("Old categories kept as tags. Undo list saved on the server"
                 + (f": {report.journal}" if report.journal else "."))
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
        detail = context.user_data.get("detail_level") or "summarize"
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
    return await analyze_and_save(
        update, context, text[:12000], detail,
        source="telegram-text::manual note",
        source_type="text",
        source_kind="text",
        fingerprint=compute_text_fingerprint(text[:12000]),
        force=_wants_force(text),
    )


# ---- Voice notes (#4) ----

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Voice/audio is queued for /voice; captions with 'research' run instantly."""
    logger.info("Received VOICE/AUDIO update")
    user_id = update.effective_user.id if update.effective_user else 0
    if await _rate_limited_reply(update, user_id):
        return

    media = update.message.voice or update.message.audio
    if not media:
        await update.message.reply_text("❌ No audio received.")
        return
    if _too_large(media):
        logger.info(
            "Rejected oversized audio: %.1fMB",
            (media.file_size or 0) / (1024 * 1024),
        )
        await update.message.reply_text(_too_large_text(media))
        return
    caption = (update.message.caption or "").strip()

    # Instant research flow kept for backward compatibility
    if "research" in caption.lower():
        status = StatusMessage(await update.message.reply_text("🎙️ Transcribing audio…"))
        await run_with_deadline(status, _voice_research_job(update, context, media, status))
        return

    # --- Queue for /voice (Task 4): nothing is lost, user batches ---
    chat_id = update.effective_chat.id
    staging = STAGING_DIR / str(chat_id)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        local_path = await _download_telegram_file(media, staging, what="audio")
    except Exception as e:
        logger.error("Could not download queued audio: %s", e, exc_info=True)
        await update.message.reply_text(_download_error_text("audio", e))
        return

    # Caption /audio or /voice → transcribe & create the note immediately
    # (unified with /image-style captions; voice note and audio file alike).
    if caption.lower().lstrip("/").startswith(("audio", "voice")):
        status = StatusMessage(await update.message.reply_text("🎙️ Transcribing audio…"))
        item = {
            "id": 0,
            "content": _staging_content(str(local_path), getattr(media, "file_id", "")),
            "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        await run_with_deadline(
            status, _voice_queue_job(update, context, [item], status)
        )
        return

    n = await asyncio.to_thread(
        pending_add, chat_id, "voice",
        _staging_content(str(local_path), getattr(media, "file_id", "")),
    )
    await update.message.reply_text(
        f"🎙️ Audio queued ({n} in the queue).\n"
        "Keep sending more, or /voice to transcribe and create the note."
    )


async def _voice_research_job(update, context, media, status):
    """Download → transcribe → deep research (kept for 'research' captions)."""
    with tempfile.TemporaryDirectory() as tmp:
        file_obj = await media.get_file()
        local_path = await file_obj.download_to_drive(tmp)
        try:
            transcript = await transcribe_audio(local_path)
        except TranscriptionError as e:
            await status.fail(f"Transcription failed: {redact(e)}")
            return

    preview = transcript[:300] + ("…" if len(transcript) > 300 else "")
    await status.update(f"🎙️ Transcribed:\n\n{preview}\n\n🔎 Researching…")
    await _research_topic(update, context, transcript[:500], status)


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


async def _research_topic(update, context, topic, status):
    """Search web → scrape top sources → LLM synthesis → cited note.
    `status` is a notifications.StatusMessage."""
    fingerprint = compute_text_fingerprint(topic)
    if await _reject_duplicate(update, fingerprint, _wants_force(topic)):
        return
    results = await asyncio.to_thread(search_web, topic, 5)
    if not results:
        await status.fail("No search results found for this topic.")
        return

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
        note_text, _ = await chat(prompt, payload, max_tokens=6000)
    except ProviderRateLimitError as e:
        logger.error(f"Rate Limit or Quota Exceeded during research: {e}")
        await status.fail(await _quota_error_text(e))
        return
    except AllProvidersFailedError as e:
        logger.error(f"All providers failed during research: {[a.get('error') for a in e.attempts]}")
        await status.fail("All AI providers failed — run /models to check.")
        return

    note_dict = _parse_response(note_text)
    if not note_dict:
        await status.fail("Research synthesis failed.")
        return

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
        return
    await arecord_processed(fingerprint, "research", f"research::{topic}", note_path)
    await status.update(
        f"🔎 Research saved!\n📂 {note_path}\n📝 {note_dict.get('title')}"
    )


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
    detail = context.user_data.get("detail_level") or "summarize"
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
        local_path = await file_obj.download_to_drive(tmp)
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

    detail = derive_detail_level(caption) if caption else context.user_data.get("detail_level", "detailed")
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

def _save_attachment(local_path: str):
    """Copy original document into the vault's Attachments folder."""
    try:
        dest = ATTACHMENTS_DIR / Path(local_path).name
        shutil.copy2(local_path, dest)
        return str(dest.relative_to(VAULT_PATH))
    except Exception as e:
        logger.error(f"Could not store attachment: {e}")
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
    if await _reject_duplicate(update, fingerprint, force):
        return
    try:
        raw = clean_book_text(book_meta.get("text", ""))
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

        # Resume support: finished chapters are checkpointed in data/book_progress/
        pkey = progress_key(fingerprint, title, len(raw))
        done = load_progress(pkey)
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
                done[i] = await summarize(i, ch)
                save_progress(pkey, done)
                consecutive = 0
            except (ProviderRateLimitError, AllProvidersFailedError) as e:
                failed.append(i)
                consecutive += 1
                logger.warning("Book '%s' chapter %d failed: %s", title, i,
                               getattr(e, "attempts", None) or e)
                if consecutive >= BOOK_MAX_CONSECUTIVE_FAILS:
                    await _safe_edit(
                        status,
                        f"⏸️ Paused “{title}” at chapter {i}/{total}: every model is "
                        f"unavailable right now (rate limits / quotas).\n"
                        f"✅ {len(done)} chapters saved — send the same file again later "
                        f"to resume where it stopped. /models shows model status.",
                    )
                    return
            await asyncio.sleep(0.5)  # be polite to free-tier rate limits

        # Second chance for isolated failures (cool-downs have usually expired by now)
        for i in list(failed):
            try:
                done[i] = await summarize(i, chapters[i - 1])
                save_progress(pkey, done)
                failed.remove(i)
            except (ProviderRateLimitError, AllProvidersFailedError) as e:
                logger.warning("Book '%s' chapter %d failed again: %s", title, i, e)
        if failed and len(failed) > max(1, int(total * BOOK_MAX_FAILED_RATIO)):
            await _safe_edit(
                status,
                f"⏸️ “{title}”: {len(failed)} of {total} chapters could not be summarized "
                f"(models unavailable). {len(done)} chapters saved — send the same file "
                f"again later to finish.",
            )
            return

        chapter_notes = [
            {
                "title": ch.get("title") or f"Part {i}",
                "summary": done.get(i) or "⚠️ Summary unavailable — every model failed "
                                          "for this chapter. Re-send the book with "
                                          "`--force` to retry.",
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
        if fingerprint:
            await arecord_processed(fingerprint, "book", source, note_path)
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
        await update.message.reply_text(await _quota_error_text(e))
        e.handled = True
        raise e
    except AllProvidersFailedError as e:
        logger.error(f"All providers failed: {[a.get('error') for a in e.attempts]}")
        await _offer_model_switch(update, context)
        e.handled = True
        raise e
    except Exception as e:
        logger.error("AI analysis failed: %s", e, exc_info=True)
        await update.message.reply_text(
            "❌ AI analysis failed. The error was logged — run /models to check providers."
        )
        e.handled = True
        raise e

    if not note_dict:
        await update.message.reply_text("❌ AI analysis returned nothing. Check logs.")
        raise ValueError("AI analysis returned nothing")

    note_dict["source"] = source
    note_dict["source_type"] = source_type
    note_dict["attachment"] = attachment
    if attachments:
        note_dict["attachments"] = list(attachments)
    if thumbnail:
        note_dict["thumbnail"] = thumbnail
        note_dict["content"] = f"![[{thumbnail}]]\n\n{note_dict.get('content', '')}"

    note_path = write_note_to_vault(note_dict)
    if not note_path:
        await update.message.reply_text("❌ Could not write to Obsidian vault.")
        raise OSError("Could not write to vault")
    # v1.12 safety net: write_note_to_vault() mirrors every note into the
    # persistent agent-data volume, so a broken rclone/mount chain can't lose it.

    if fingerprint:
        await arecord_processed(fingerprint, source_type, source, note_path)

    # Append the raw transcript (or any raw text) at the end of the note.
    if raw_text and raw_text.strip():
        try:
            note_file = (Path(VAULT_PATH) / note_path)
            with open(note_file, "a", encoding="utf-8") as f:
                f.write(
                    "\n\n---\n\n"
                    f"## {raw_heading}\n\n"
                    f"{raw_text.strip()}\n"
                )
            logger.info("Appended raw transcript (%d chars) to %s",
                        len(raw_text.strip()), note_path)
            note_dict["_raw_appended"] = True
        except Exception as e:
            logger.error(f"Could not append raw transcript to {note_path}: {e}",
                         exc_info=True)

    preview = (note_dict.get("content") or "")[:400]
    msg = f"✅ Saved to vault!\n📂 {note_path}\n\n📝 {note_dict.get('title')}\n---\n{preview}"
    meta = note_dict.get("_meta_info", {})
    if meta:
        model_used = meta.get("model", "unknown")
        usage = meta.get("usage")
        if usage:
            msg += f"\n\n🤖 Modelo: {model_used} | Tokens: {usage.get('total_tokens', 0)} ({usage.get('prompt_tokens', 0)} in, {usage.get('completion_tokens', 0)} out)"
        else:
            msg += f"\n\n🤖 Modelo: {model_used} (Tokens não reportados)"
    
    if low_disk(VAULT_PATH):
        msg += f"\n\n⚠️ Disk space low: {format_disk(VAULT_PATH)}"
    if note_dict.get("_raw_appended"):
        msg += "\n\n📜 Full transcript appended to the note."
    await update.message.reply_text(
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
        f"⚠️ Quota excedida ou Rate Limit atingido no provider {provider}. "
        "Tente novamente mais tarde."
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

async def disk_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manual /disk — report current vault disk usage."""
    pct = await asyncio.to_thread(free_percent, VAULT_PATH)
    if pct is None:
        await update.message.reply_text("Could not read disk stats.")
        return
    text = format_disk(VAULT_PATH)
    if pct * 100 < float(os.getenv("DISK_WARN_THRESHOLD_PCT", "20")):
        await update.message.reply_text(f"Low disk!\n{text}")
    else:
        await update.message.reply_text(f"Disk OK\n{text}")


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
    path = await asyncio.to_thread(write_dashboard, VAULT_PATH)
    if path:
        await update.message.reply_text(
            f"📊 Dashboard updated (last {DASHBOARD_DAYS} day(s)):\n"
            f"📄 {path.name} — open it in Obsidian to see the newest notes per category."
        )
    else:
        await update.message.reply_text(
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
    try:
        counts = await asyncio.to_thread(note_index.sync_vault, VAULT_PATH)
        logger.info("Note index sync: %s", counts)
    except Exception as e:
        logger.warning("Note index sync failed: %s", e)


async def post_init(application: Application):
    """Startup tasks: schedule disk checks, dashboard refresh, and daily model refresh."""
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
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", start_command))
    app.add_handler(CommandHandler("models", models_command))
    app.add_handler(CommandHandler("disk", disk_command))
    app.add_handler(CommandHandler("vault", vault_command))
    app.add_handler(CommandHandler("vaultsync", vaultsync_command))
    app.add_handler(CommandHandler("syncstatus", syncstatus_command))
    app.add_handler(CommandHandler("export", export_command))
    app.add_handler(CommandHandler("text", text_note_command))
    app.add_handler(CommandHandler("voice", voice_note_command))
    app.add_handler(CommandHandler("audio", voice_note_command))
    app.add_handler(CommandHandler("queue", queue_command))
    app.add_handler(CommandHandler("organize", organize_command))
    app.add_handler(CommandHandler("dashboard", dashboard_command))
    app.add_handler(CallbackQueryHandler(organize_callback, pattern=r"^org:(yes|no)$"))
    for cmd in ("summarize", "detailed", "precise", "raw", "book", "handwritten"):
        app.add_handler(CommandHandler(cmd, set_detail_command))
    app.add_handler(CommandHandler("learn", learn_command))
    app.add_handler(CommandHandler("research", research_command))
    app.add_handler(CommandHandler("ask", ask_command))
    app.add_handler(CommandHandler("find", find_command))
    app.add_handler(CommandHandler("tools", tools_command))
    app.add_handler(CommandHandler("colors", colors_command))
    app.add_handler(CallbackQueryHandler(model_choice_callback, pattern=r"^swm:(\d+|auto)$"))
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
    app.run_polling()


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
        p = await file_obj.download_to_drive(staging)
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
            return await file_obj.download_to_drive(dest_dir)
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
        dest = Path(dest_dir) / f"{what.replace(' ', '_')}.bin"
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
        detail = derive_detail_level(caption) if caption else "detailed"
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