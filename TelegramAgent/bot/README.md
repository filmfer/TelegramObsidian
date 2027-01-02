# Telegram → Gemini → Obsidian Knowledge Agent

Self-hosted Telegram bot: send documents, links, e-books, voice notes and
video — get clean, AI-categorized **knowledge notes** in your Obsidian vault,
synced across all your devices.

![Python](https://img.shields.io/badge/Python-3.9%2B-blue)
![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-yellow)

> This is the **operator manual** for the bot package. For the project
> showcase, see the [root README](../../README.md).

---

## Module map

```
bot.py                     orchestrator: handlers, queues, deadlines, dedup
llm/provider.py            litellm multi-provider fallback chain + /models; model checks run only on request or on quota exhaustion
llm/analyzer.py            prompts (knowledge/research/video/book) + META_JSON parsing
parsers/document_parser.py PDF · DOCX · XLSX · TXT · MD · JSON · CSV · EML
parsers/link_parser.py     3-layer scraper (headers → cloudscraper → jina.ai), SSRF-safe, og:image
parsers/social_images.py   social-post images: find (HTML/JSON-LD/markdown), download safely, read via vision/OCR
parsers/book_parser.py     e-book metadata + text (PDF/EPUB/MOBI/AZW/AZW3/AZW4/DJVU/FB2/LIT)
parsers/audio_parser.py    Groq Whisper transcription
parsers/video_parser.py    YouTube metadata/transcript; uploaded video → ffmpeg audio
parsers/image_parser.py    image/album ingestion → LLM vision (VISION_MODEL) → Tesseract OCR fallback
parsers/handwriting_parser.py  handwritten notes (pt-PT) verbatim via vision LLM; few-shot /learn refs; OCR fallback ⚠️ dev
parsers/search_parser.py   DuckDuckGo search for /research
disk_health.py             Disk-space monitoring (free space < 20% alerts)
storage/vault_writer.py    sanitized note writing + YAML frontmatter + CATEGORY_MAP
storage/dedup_store.py     SQLite fingerprints (dedup) + /text · /voice pending queue
storage/vault_organizer.py /organize merge engine
notifications.py           editable status messages, task deadlines, global error handler
config/category_taxonomy.yaml   protected folders, manual merges, threshold
data/agent.db              SQLite state (dedup + queues) — outside the vault on purpose
```

---

## Features

| Input | What happens |
|---|---|
| 📄 Documents: `PDF · DOCX · XLSX · TXT · MD · JSON · CSV · EML` | Full-text extraction → knowledge note |
| 🔗 Links (`https://…`) | 3-layer scraping chain, SSRF-safe, `og:image` thumbnail |
| 🧵 X/Twitter threads | Free fxtwitter API → author self-reply thread **+ author's external links fetched and merged** → one note (fallback: generic chain) |
| 🖼️ Social posts with images (carousels) | Every image of the post is downloaded (max `SOCIAL_MAX_IMAGES`), its text read (vision → OCR per chunk) and added to the note under *Text from the post's images* (full text also under `## Image text`); the images are attached as a gallery; the reply says "X of N images read" and how many failed. See *Social posts* below. |
| 🎬 YouTube / video links | Caption transcript (manual → auto-generated → auto-translated; any URL format incl. `m.`/`music.`/`shorts`/`embed`/`live` and `?si=` params); where YouTube blocks captions (most servers), Gemini transcribes the public link directly (`GEMINI_API_KEY`) → summary note with video info + thumbnail; videos over `VIDEO_PART_MINUTES` are summarised part by part into one note with the full transcript |
| 🎥 Uploaded videos (≤20MB) | Size pre-checked against the Bot API limit → ffmpeg extracts audio → Whisper → summary note; long or large videos (`VIDEO_PART_MINUTES` / `VIDEO_PART_MAX_MB`) is processed in parts into one note |
| 📖 E-books: `EPUB · MOBI · AZW/AZW3/AZW4 · DJVU · FB2 · LIT · PDF` | Real chapters detected (EPUB/FB2 TOC, PDF headings) → detailed per-chapter summaries → multi-page study note + the complete book saved as Markdown (background, live progress) |
| 📧 Email files (`.eml`) | Parsed → knowledge note |
| 💭 Plain text | Queued → `/text` merges into one structured note |
| 🎵 Audio files (`mp3/wav/m4a/ogg` sent as documents or voice, **same unified flow**) | Queued → `/voice` (alias `/audio`) transcribes (free Groq Whisper) into one note; **caption `/voice` or `/audio` = transcribe immediately**; long files auto-split; caption `research` = instant deep search |
| 🖼️ Images / screenshots / albums | LLM vision (text, boxes, bullets, diagrams) + Tesseract OCR fallback → categorized note; albums fused into one note |
| 🖼️ `/image` (caption on photo/album) | **Detailed analysis** like the link flow + **every original image embedded as a gallery** in the note; free vision tiers first, paid Gemini as automatic fallback; active text model restored afterwards |
| 🔎 `/research <topic>` | DuckDuckGo → scrape top sources → cited synthesis note |

### Detail levels (caption or command)

`/detail` shows the current level with one button per level; `/detail precise` sets it directly.
The choice is saved per chat (`data/config.json`) and survives restarts. The old commands below still work.

| Command | Output |
|---|---|
| `/summarize` | Quick-reference overview |
| `/detailed` ⭐ | Full study note: Overview · Key Concepts · Facts & Data · Insights · Open Questions |
| `/precise` | Exact data extraction — every number preserved |
| `/raw` | Verbatim text, metadata only |
| `/book` | Deep book mode: chapter-by-chapter summaries + full-text Markdown (background) |
| `/handwritten` ⚠️ | Handwritten photo → **verbatim** transcription (pt-PT), title + categories only — content untouched *(under development)* |
| `/learn` ⚠️ | Teach the bot your handwriting: photo + correct text → used as few-shot reference *(under development)* |

### Social posts with images

| Site | Support |
|---|---|
| X / Twitter | Reliable — photos of the tweet, the author's self-reply thread and the quoted tweet (videos are skipped) |
| Threads, Instagram, Facebook, LinkedIn | **Best effort** — these sites hide images behind a login and the bot never logs in, so often nothing (or only a preview image) is available |
| Reddit, Pinterest, TikTok, Bluesky | Best effort (og/twitter images, JSON-LD, `<img>`/srcset) |

For the best-effort sites, send screenshots as an **album with caption `/image`** instead.
Images under 200×200 px, avatars/icons/emoji, duplicates, files over 10 MB and non-images are skipped.

### Book notes (v1.5)

A `/book` note is assembled locally from per-chapter LLM summaries — no giant merge call,
so nothing is truncated even for very long books:

```
# 📚 <Book Title> — Study Notes
## 🎯 Synopsis            ← synthesis from chapter digests
## 💡 Core Ideas
## 🛠️ Practical Takeaways
## 📖 Chapter-by-Chapter  ← one detailed section per real chapter
### 1. Chapter Title …    ← up to ~1200 words each
## 📚 Full Text           ← wikilink to the complete book in Markdown
```

The full book is also converted to Markdown at `90_Attachments/BookTexts/<Title>.md`
(EPUB/FB2 via TOC structure; PDF via heading detection with 30-page fallback) and linked
from the note with `[[…]]` for Obsidian graph integration. Tune with `BOOK_MAX_CHAPTERS`
and `BOOK_FULLTEXT` in `.env`.

### Commands

`/help` lists these by section, `/help <command>` shows usage and an example, and the same list
fills Telegram's command menu. The single source is `commands_registry.py`.

| Command | Action |
|---|---|
| **Create notes** | |
| `/detail [level]` | Choose how detailed notes are (aliases `/summarize` `/detailed` `/precise` `/raw` `/book` `/handwritten`) |
| `/learn` ⚠️ | Teach the bot your handwriting: photo with caption `/learn` + correct text *(under development)* |
| `/queue` | Preview what is waiting, with buttons to create the note or clear the queue |
| `/research <topic>` | Deep web research with cited sources |
| `/text` | Turn every queued text message into **one** note |
| `/voice` (alias `/audio`) | Transcribe every queued audio into **one** note; as a **caption** on a voice message or audio file it transcribes immediately |
| **Search your notes** | |
| `/ask <question>` | Answer from your vault via a local search index (optional `#Folder` first); reply to an answer to follow up. Private folders are never sent to an AI model |
| `/colors <style>` | List palettes, fonts and design ideas (hex codes as written in your notes) |
| `/dashboard` | Rebuild `Recent Notes.md` at the vault root (also refreshed weekly, silently) |
| `/find <words>` | Search the notes index only (no AI), top 10 titles + paths |
| `/tools <need>` | List tools/apps and links found in your notes |
| **Maintenance** | |
| `/export` | Copy the whole vault to the server's persistent volume (owner chat only) |
| `/models` | List working LLM models, tap to switch instantly |
| `/organize [preview]` | Propose merges of sparse category folders → confirm with a button; `preview` only shows the plan |
| `/status` | One health report (owner chat only), see below. Aliases `/vault` `/vaultsync` `/syncstatus` `/disk` |

Captions, not commands: `/image` on a photo or album gives a **detailed image analysis** with every
original image embedded as a gallery; `handwritten` transcribes handwriting.

### Never lose work

- **Dedup** — same link/file/text twice is caught by SQLite fingerprints
  (URLs normalized, tracking params stripped, YouTube collapses to video id).
  Override per-send with `--force` in the caption/message.
- **Queues survive restarts** — `/text` and `/voice` items live in SQLite
  and expire after `PENDING_QUEUE_TTL_HOURS` (default 24h).
  Items leave a queue only when they are in a note (or were already saved); after any
  failure they stay for another try, until they expire.
- **10-minute hard cap** — every heavy task has a deadline with a
  "still working" checkpoint; runaway jobs are cancelled cleanly.
- **Download resilience** — file downloads retry on transient network errors
  and fall back to in-memory download if disk write fails.
- **Global error handler** — any unhandled exception is logged (rotating
  `logs/bot.log`) and you get a friendly message, never silence.

---

## Troubleshooting

| Problem | Solution |
|---|---|
| "Something went wrong" on upload | Check `logs/bot.log` for the actual error. Run `/models` to verify AI providers. |
| "Could not download the file" | Transient network error — the bot auto-retries. Check server outbound connectivity. |
| Queue stuck at N items | Failed items are kept for retry: send `/text` or `/voice` again, or clear them with `/queue`. |
| "Could not extract book metadata" | PDF may be encrypted or image-only. Try a text-based PDF or send without `/book`. |
| Handwriting inaccurate | Use `/learn` first: photo with caption `/learn`, then type correct text in next message. |
| LLM quota exhausted | Run `/models`. The bot auto-switches to a working free model on quota errors. |

---

## Vault sync scripts

### `/status` command (in-bot)

Run `/status` in Telegram. Every check has its own 10 s limit, so a hanging Drive mount is
reported as "not responding" instead of freezing the bot:
- Vault mounted, and a write test
- Notes saved in the last 24 h, searchable notes, queued items, emergency copies
- Free disk on the server's own volume
- Risky folders in the vault, current AI model

### `vault-health.sh` (host)

Run on the VPS host for full diagnostic with auto-fix:

```bash
# Check only
bash vault-health.sh

# Check + auto-restart container if bind mount is stale
bash vault-health.sh --fix
```

Checks: rclone mount process, mount point, container status, vault access, write test, Google Drive connection.

### `diagnose_rclone.sh` (host)

Full diagnostic with 14 detailed checks including PATH MISMATCH detection between Docker mount and rclone mount.

### Ops lessons learned (⚠️ read before debugging sync issues)

| Symptom | Root cause | Fix |
|---|---|---|
| Notes "saved" but never reach Google Drive | `OBSIDIAN_VAULT_PATH` unset → fallback resolved to a **relative** path inside the container layer (ephemeral, lost on rebuild) | Set `OBSIDIAN_VAULT_PATH=/data/vault`. Startup now logs `CRITICAL — VAULT MISCONFIGURED` if `/data/vault` is not a mountpoint |
| Commands respond, notes don't (or vice-versa) | rclone mount and Docker bind mount point to **different host paths** (e.g. rclone → `/mnt/obsidian-vault`, bind → `/srv/obsidian-vault`) | Both must be the **same path**. `diagnose_rclone.sh` check 7 detects this |
| `Transport endpoint is not connected` | Bind mount went stale: the rclone mount underneath was restarted while the container kept the old FUSE handle | `docker compose up -d --force-recreate` (or `bash vault-health.sh --fix`) **after** the rclone mount is up |
| `.env` change has no effect after `docker compose restart` | `restart` does **not** re-read `env_file` — the container keeps its old environment | Use `docker compose up -d --force-recreate` whenever `.env` changes |
| Variable set but bot behaves as if unset | Duplicate keys in `.env` — **the last occurrence wins** (and a leftover placeholder like `TELEGRAM_CHAT_ID=<TEU_ID_AQUI>` silently breaks the guard) | `grep -n VAR .env` → keep exactly one line; `sed -i '/^VAR=/d' .env && echo "VAR=value" >> .env` |
| `/status` or other commands silently dead | Container was mid-rebuild (polling offline), or a **second bot instance** elsewhere is consuming the same token's updates | Check `docker ps -a` for duplicates; `curl api.telegram.org/bot$TOKEN/getWebhookInfo` and confirm no other host polls the token |

**Golden rule:** order of operations after a reboot or rclone restart is
**rclone mount up → then recreate the container** — never the reverse.

---

## Multi-provider LLM

Configured in `.env`; **no scheduled health checks** — the catalog is probed
only when you run `/models` or when a quota/rate-limit error exhausts the
fallback chain (the bot then auto-switches to a working free model and tells
you):

```ini
LLM_MODEL=gemini/gemini-flash-latest
LLM_FALLBACKS=groq/openai/gpt-oss-120b,groq/llama-3.1-8b-instant,openrouter/deepseek/deepseek-chat:free,zai/glm-4-flash,gemini/gemini-pro-latest
```

| Provider | Key | Free tier |
|---|---|---|
| Google Gemini (default) | `GEMINI_API_KEY` | generous free tier |
| Groq | `GROQ_API_KEY` | free Llama + **free Whisper** (audio) |
| OpenRouter | `OPENROUTER_API_KEY` | many `:free` models (DeepSeek, Qwen, Llama) |
| Zhipu / Z.AI (China) | `ZAI_API_KEY` (or legacy `ZHIPU_API_KEY`) | **GLM-4-Flash 100% free** |
| Ollama (local) | `OLLAMA_HOST` | fully local, no key, unlimited |

`/models` shows every currently-reachable model with a tap-to-switch menu.
**Fallback rules (v1.4):**
- Only providers with a key configured are attempted (no more futile
  calls to keyless providers).
- If the current model hits a quota/rate-limit, the bot tries the next
  configured provider and **auto-switches** (persisted in `config.json`) —
  the exhausted model isn't tried again on the next request.
- If *all* configured providers are quota/rate-limited, you get an explicit
  "quota exceeded — try later or add a key" message instead of the
  model-picker being forced on every request.

---

## Deploy on a headless VPS (Docker)

```bash
# 1. Clone
git clone https://github.com/filmfer/TelegramObsidian.git && cd TelegramObsidian/TelegramAgent/bot

# 2. Create .env with real secrets (never committed)
cp .env.example .env && nano .env

# 3. Mount the Google-Drive vault (headless rclone OAuth)
sudo bash setup_rclone.sh    # installs rclone+fuse, headless OAuth, systemd mount

# 4. Build & run
docker compose up -d --build

# 5. Logs / state
docker compose logs -f --tail 50
docker compose exec telegram-agent ls -la /app/data   # agent.db (dedup + queues)
```

> **Persistence:** the dedup/queue DB lives in the `agent-data` Docker volume
> (`/app/data` inside the container) — it survives rebuilds. The vault itself
> is bind-mounted from `OBSIDIAN_VAULT_HOST_PATH` (your rclone mount).

After a `git pull`, update with:

```bash
cd TelegramAgent/bot && docker compose up -d --build
```

---

## Multi-device sync (zero data loss)

| Device | Sync |
|---|---|
| 🖥️ MacBook / Windows PCs | Google Drive for Desktop |
| 🖥️ Headless VPS | rclone mount (`setup_rclone.sh`) |
| 📱 Android | DriveSync / FolderSync |
| 🔁 Versioning | Git repo inside the vault + Obsidian Git plugin |

---

## Security

- Secrets only via `.env`; `.dockerignore` keeps them out of the image
- SSRF protection on all outbound scraping **and** thumbnail downloads
  (private/reserved IP ranges blocked, DNS-resolved)
- Path-traversal sanitization on every vault write and category name
- `defusedxml` for untrusted XML (e-books, emails)
- **Sender allowlist** — every update from an id outside `TELEGRAM_CHAT_ID` / `TELEGRAM_ALLOWED_USERS` is dropped silently (checked by sender id, so listing a group does not admit its members); the bot refuses to start without one (unless `ALLOW_ANY_USER=true`, which overrides the allowlist even when ids are configured)
- Generic error replies to the user; exception details only in `logs/bot.log`
- Per-user cooldown + Telegram `AIORateLimiter`
- Non-root container user, no inbound ports (outbound polling only)

---

## Environment vars (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | **required** |
| `GEMINI_API_KEY` / `GROQ_API_KEY` / `OPENROUTER_API_KEY` / `OLLAMA_HOST` | — | LLM providers (at least one) |
| `LLM_MODEL` | `gemini/gemini-4-hydrogen` | first-choice model (litellm format), or `auto` = best free model first |
| `LLM_FALLBACKS` | — | optional models tried right after `LLM_MODEL`; the free pool is appended automatically |
| `LLM_PAID_DAILY_LIMIT` | `0` | max automatic calls per UTC day to paid/non-free fallbacks (`0` = never automatic; explicit first choice is never counted) |
| `MODEL_REFRESH_HOURS` | `24` | daily model catalog refresh & probe interval in hours (`0` disables) |
| `LLM_FREE_MODELS` | — | pin your own free-pool order (tried first within the pool) |
| `LLM_FREE_POOL_MAX` | `10` | max free models tried per request |
| `LLM_INTERACTIVE_MAX_WAIT` | `60` | seconds a note waits for a per-minute rate limit to reset |
| `LLM_RATE_LIMIT_COOLDOWN` / `LLM_QUOTA_COOLDOWN` | `60` / `3600` | how long a rate-limited / quota-exhausted model is skipped |
| `VIDEO_PART_MINUTES` | `20` | longest part of a long video (each part transcribed and summarised separately, one note) |
| `VIDEO_PART_MAX_MB` | `15` | media files bigger than this are also split into parts |
| `BOOK_CHUNK_CHARS` | `12000` | chapter text per LLM call (long chapters → parts; auto-halved on size errors) |
| `BOOK_CHAPTER_MAX_TOKENS` | `1800` | output budget per chapter part |
| `BOOK_MAX_WAIT_SECONDS` | `180` | per-chapter wait for rate limits before it counts as failed |
| `BOOK_PROGRESS_DIR` | `data/book_progress` | finished-chapter checkpoints (re-send a paused book to resume) |
| `TELEGRAM_CHAT_ID` | — | **required** — your chat id: always in the sender allowlist, receives proactive disk alerts |
| `TELEGRAM_ALLOWED_USERS` | — | extra allowed Telegram user ids, comma-separated |
| `ALLOW_ANY_USER` | `false` | `true` disables the allowlist (public bot) — not recommended |
| `AGENT_CONFIG_PATH` | `data/config.json` | runtime state (chosen model, catalog); lives in the `agent-data` volume so it survives rebuilds |
| `OBSIDIAN_VAULT_PATH` | `/data/vault` | vault path **inside** the container — **must** be set; without it notes are lost on rebuild |
| `OBSIDIAN_VAULT_HOST_PATH` | `/srv/obsidian-vault` | host path bind-mounted into the container (where rclone mounts Google Drive) |
| `DEDUP_DB_PATH` | `data/agent.db` | SQLite dedup + queue store |
| `PENDING_QUEUE_TTL_HOURS` | `24` | expiry for `/text`/`/voice` queue items |
| `TASK_TIMEOUT_SECONDS` | `600` | hard cap per task |
| `TASK_WARN_SECONDS` | `100` | \"still working\" checkpoint |
| `DISK_WARN_THRESHOLD_PCT` | `20` | alert threshold (% free) |
| `DISK_ALERT_MINUTES` | `60` | anti-spam cooldown for proactive alerts |
| `STAGING_DIR` | `data/staging` | queued audio staging area |
| `CATEGORY_TAXONOMY_PATH` | `config/category_taxonomy.yaml` | `/organize` rules |
| `DASHBOARD_DAYS` | `7` | window for the auto-generated `Recent Notes.md` |
| `X_THREAD_MAX_LINKS` | `3` | max external links followed inside an X/Twitter thread |
| `VISION_MODEL` | auto-pick (Gemini 3.5 Flash-Lite → Groq Qwen 3.8 → other free Gemini models) | LLM with image support for photo/album ingestion; falls back to Tesseract OCR |
| `VISION_TIMEOUT_SECONDS` | `60` | per-model timeout of one vision call (free Gemini vision models are tried first) |
| `SOCIAL_MAX_IMAGES` | `20` | max images downloaded and read per social post |
| `HANDWRITTEN_LANG` | `pt-PT` | language hint for handwritten transcription ⚠️ dev |
| `OCR_LANG` | `por` | Tesseract language for the handwriting OCR fallback |
| `HANDWRITING_REF_DIR` | `data/handwriting_ref` | `/learn` few-shot samples (persist in the Docker volume) |
| `HANDWRITING_REF_MAX` | `3` | reference samples injected in each handwriting prompt |
| `HANDWRITING_DEV_MODE` | `true` | ⚠️ handwritten feature under development |
| `LOG_DIR` | `logs` | rotating log files |

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `litellm.NotFoundError` / dead model errors | Run `/models` — the bot lists every reachable model; tap to switch. Quota errors trigger an automatic free-model switch. |
| Notes land in `uncategorized/` | The model's `META_JSON` was missing → the parser derives metadata; if it persists, switch models via `/models`. |
| Bot says "already saved" for new content | It's the dedup store. Add `--force` to your message, or clear the DB: `docker compose exec telegram-agent rm /app/data/agent.db` then restart. |
| Notes written but DB/Drive never syncs; `ls` shows **`Input/output error`** on the mount | The rclone mount has **no VFS cache** — writes don't settle. Fix the unit: add `--vfs-cache-mode writes --buffer-size 64M --vfs-read-ahead 128M --dir-cache-time 1m` to `ExecStart` and `systemctl restart`. No re-auth needed. |
| `/organize` finds no candidates | All folders are at/above `threshold` or protected — tune `config/category_taxonomy.yaml`. |
| Voice note gets no answer | Check `GROQ_API_KEY` (Whisper); transcription errors are always reported. |
| Low disk | `/status` reports the server's disk. Proactive alert + inline note warning when free space < `DISK_WARN_THRESHOLD_PCT`%. |
| Handwritten note transcribed poorly ⚠️ | Feature under development. Retrain with `/learn` (photo → correct text); each sample improves future transcriptions. Illegible words appear as `[?]`. |
| File rejected with "20MB" message | Telegram's Bot API caps bot downloads at 20MB. The bot now detects this **before** downloading. Compress/split the file or send a platform link instead. |
| `/queue` shows items but note already created | Fixed in v1.10.1 — items are cleared atomically by ID on success **or** duplicate. If it persists: `docker compose logs telegram-agent | grep 'Queue\\['` shows the lifecycle (added → processing → cleared). |
| Album spams "Please wait 10s" | Fixed in v1.10.1 — album photos aggregate into one event; warnings are suppressed to one per cooldown window per user. |
| rclone mount down | `systemctl status rclone-gdrive --no-pager` · `sudo rclone lsd gdrive:` |

---

## License

MIT — see [LICENSE](../../LICENSE).
