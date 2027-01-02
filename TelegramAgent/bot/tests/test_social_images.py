#!/usr/bin/env python3
"""Offline tests for social-post images (parsers/social_images.py + bot._link_job).

No network: HTTP goes through httpx.MockTransport, vision/OCR/LLM are mocked.

Run:
    cd TelegramAgent/bot && .venv/bin/python tests/test_social_images.py
"""
from __future__ import annotations

import asyncio
import io
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test:token")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.pop("VISION_MODEL", None)
os.environ["OBSIDIAN_VAULT_PATH"] = tempfile.mkdtemp(prefix="agent_test_vault_")
os.environ["DEDUP_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="agent_test_db_"), "agent.db")
os.environ["X_THREAD_MAX_LINKS"] = "0"

import httpx  # noqa: E402
from PIL import Image  # noqa: E402

from parsers import image_parser as ip  # noqa: E402
from parsers import social_images as si  # noqa: E402
from parsers.x_thread import (  # noqa: E402
    build_thread_markdown,
    extract_photo_urls,
    fetch_x_thread,
    fetch_x_thread_full,
)

failures = 0


def check(name: str, cond: bool) -> None:
    global failures
    print(("✅" if cond else "❌"), name)
    if not cond:
        failures += 1


def png(w: int, h: int | None = None, color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h or w), color).save(buf, "PNG")
    return buf.getvalue()


def client_factory(handler):
    real = httpx.AsyncClient

    def factory():
        return real(transport=httpx.MockTransport(handler), follow_redirects=False)

    return factory


PRIVATE = lambda host: host.startswith(("10.", "127.", "192.168.")) or host == "localhost"  # noqa: E731
IMG = "image/png"

# ---------------------------------------------------------------- host ---
for url, expected in [
    ("https://x.com/a/status/1", True),
    ("https://www.x.com/a/status/1", True),
    ("https://mobile.twitter.com/a/status/1", True),
    ("https://www.instagram.com/p/abc", True),
    ("https://bsky.app/profile/x", True),
    ("https://old.reddit.com/r/a", True),
    ("https://redd.it/abc", True),
    ("https://evil-x.com/a", False),
    ("https://x.com.evil.com/a", False),
    ("https://example.com/x.com", False),
    ("https://notreddit.com/", False),
    ("not a url", False),
]:
    check(f"is_social_url({url}) == {expected}", si.is_social_url(url) is expected)

# ------------------------------------------------------------- X photos ---
P = [f"https://pbs.twimg.com/media/p{i}.jpg" for i in range(1, 8)]
AUTHOR = {"screen_name": "dev", "name": "Dev", "id": "42"}
PAYLOAD = {"tweet": {
    "url": "https://x.com/dev/status/100", "text": "4 photo tweet", "author": AUTHOR,
    "media": {
        "all": [{"type": "photo", "url": u} for u in P[:4]]
                + [{"type": "video", "url": "https://video.twimg.com/thumb.jpg"}],
        "photos": [{"type": "photo", "url": u} for u in P[:4]],
    },
    "thread": [
        {"id": "101", "text": "2/", "author": AUTHOR,
         "media": {"photos": [{"url": P[3]}, {"url": P[4]}]}},
        {"id": "102", "text": "someone else", "author": {"id": "77", "screen_name": "o"},
         "media": {"photos": [{"url": "https://pbs.twimg.com/media/other.jpg"}]}},
    ],
    "quote": {"text": "quoted", "author": {"id": "5"},
              "media": {"photos": [{"url": P[5]}, {"url": P[0]}]}},
}}
photos = extract_photo_urls(PAYLOAD)
check("4-photo tweet + thread + quote: order and dedup", photos == P[:6])
check("video thumbnail not included", not any("thumb" in u for u in photos))
check("other users' photos excluded", not any("other" in u for u in photos))
legacy = {"tweet": {"text": "t", "author": AUTHOR, "media": {"all": [
    {"type": "photo", "url": P[0]}, {"type": "video", "url": "v"}]}}}
check("falls back to media.all photos", extract_photo_urls(legacy) == [P[0]])

photo_only = {"tweet": {"url": "https://x.com/dev/status/5", "text": "", "author": AUTHOR,
                        "media": {"photos": [{"type": "photo", "url": P[0]}]}}}
md, og = build_thread_markdown(photo_only)
check("photo-only tweet yields content", bool(md) and P[0] in md)
check("empty tweet still (None, None)", build_thread_markdown({"tweet": {"text": ""}}) == (None, None))

hits = []


def fx_handler(request: httpx.Request) -> httpx.Response:
    hits.append(str(request.url))
    return httpx.Response(200, json=photo_only)


real_client = httpx.AsyncClient
with patch("parsers.x_thread.httpx.AsyncClient",
           lambda **kw: real_client(transport=httpx.MockTransport(fx_handler))):
    full = asyncio.run(fetch_x_thread_full("https://x.com/dev/status/5"))
    old = asyncio.run(fetch_x_thread("https://x.com/dev/status/5"))
check("fetch_x_thread_full: one request, photos + content", full[0] and full[2] == [P[0]])
check("fetch_x_thread keeps its (markdown, og) shape", len(old) == 2 and old[0] == full[0])

# ------------------------------------------------------- HTML / markdown ---
HTML = """<html><head>
<meta property="og:image" content="https://cdn.example.com/og1.jpg">
<meta property="og:image" content="/og2.jpg">
<meta name="twitter:image" content="https://cdn.example.com/og1.jpg?w=100">
<script type="application/ld+json">{"@type":"Article","image":["https://cdn.example.com/ld1.jpg",
{"url":"https://cdn.example.com/ld2.jpg"}]}</script></head><body>
<img src="https://cdn.example.com/small.jpg"
 srcset="https://cdn.example.com/s-480.jpg 480w, https://cdn.example.com/s-1080.jpg 1080w">
<img src="data:image/gif;base64,AAAA"><img src="https://cdn.example.com/avatar/me.jpg">
<img src="https://cdn.example.com/emoji/1f600.png"><img class="site-logo" src="/l.png">
<img src="/plain.jpg">
</body></html>"""
urls = si.extract_html_image_urls(HTML, "https://site.example.com/post")
check("og:image repeated tags + relative URL",
      "https://cdn.example.com/og1.jpg" in urls and "https://site.example.com/og2.jpg" in urls)
check("size variant of og image deduped by path", sum("og1.jpg" in u for u in urls) == 1)
check("JSON-LD images", "https://cdn.example.com/ld1.jpg" in urls and "https://cdn.example.com/ld2.jpg" in urls)
check("srcset picks the largest", "https://cdn.example.com/s-1080.jpg" in urls
      and not any("s-480" in u for u in urls))
check("avatars/emoji/logos/data: filtered",
      not any(k in u for u in urls for k in ("avatar", "emoji", "data:", "/l.png")))
check("plain <img> kept", "https://site.example.com/plain.jpg" in urls)
md_urls = si.extract_markdown_image_urls(
    "![a](https://i.example.com/1.jpg) text ![b](https://i.example.com/2.jpg \"t\") "
    "![c](https://i.example.com/icon.png)", "https://x.example.com")
check("markdown images (icon filtered)", md_urls == ["https://i.example.com/1.jpg", "https://i.example.com/2.jpg"])

# ------------------------------------------------------------- download ---
B = "https://img.example.com"
seen_hosts: list = []


async def big_stream():
    for _ in range(12):
        yield b"\0" * (1024 * 1024)


def handler(request: httpx.Request) -> httpx.Response:
    seen_hosts.append(request.url.host)
    path = request.url.path
    if path == "/a.png":
        return httpx.Response(200, headers={"content-type": IMG}, content=png(300))
    if path == "/b.png":
        return httpx.Response(200, headers={"content-type": "image/png; charset=x"}, content=png(301))
    if path == "/dup.png":
        return httpx.Response(200, headers={"content-type": IMG}, content=png(300))
    if path == "/big.png":
        return httpx.Response(200, headers={"content-type": IMG}, content=b"\0" * (10 * 1024 * 1024 + 10))
    if path == "/big2.png":
        return httpx.Response(200, headers={"content-type": IMG}, content=big_stream())
    if path == "/html.png":
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>")
    if path == "/tiny.png":
        return httpx.Response(200, headers={"content-type": IMG}, content=png(50))
    if path == "/bad.png":
        return httpx.Response(500)
    if path == "/fake.png":
        return httpx.Response(200, headers={"content-type": IMG}, content=b"not really an image")
    if path == "/evil.png":
        return httpx.Response(302, headers={"location": "http://10.0.0.5/secret.png"})
    if path == "/evil2.png":
        return httpx.Response(302, headers={"location": "http://169.254.169.254/x.png"})
    if path.startswith("/r"):
        n = int(path[2:].split(".")[0])
        if n == 0:
            return httpx.Response(200, headers={"content-type": IMG}, content=png(320))
        return httpx.Response(302, headers={"location": f"/r{n - 1}.png"})
    return httpx.Response(404)


def blocked(host: str) -> bool:
    return PRIVATE(host) or host.startswith("169.254.")


def run_download(urls, **env):
    with tempfile.TemporaryDirectory() as td, \
         patch.object(si, "_make_client", client_factory(handler)), \
         patch.object(si, "_is_blocked", side_effect=blocked), \
         patch.dict(os.environ, env):
        paths, failed = asyncio.run(si.download_post_images(urls, td, prefix="t-"))
        sizes = [Image.open(p).size[0] for p in paths]
        names = [Path(p).name for p in paths]
        return sizes, failed, names


sizes, failed, names = run_download([f"{B}/a.png", f"{B}/b.png"])
check("order preserved + generated names", sizes == [300, 301] and names[0].startswith("t-001"))

seen_hosts.clear()
sizes, failed, _ = run_download([f"{B}/evil.png", f"{B}/evil2.png"])
check("redirect to private IP blocked", sizes == [] and failed == 2)
check("private host never requested", not any(PRIVATE(h) or h.startswith("169.") for h in seen_hosts))
sizes, failed, _ = run_download(["http://127.0.0.1/a.png"])
check("private initial host blocked", sizes == [] and failed == 1)

sizes, failed, _ = run_download([f"{B}/r4.png"])
check("4 redirect hops allowed", sizes == [320] and failed == 0)
sizes, failed, _ = run_download([f"{B}/r5.png"])
check("5 redirect hops rejected", sizes == [] and failed == 1)

sizes, failed, _ = run_download([f"{B}/big.png", f"{B}/big2.png", f"{B}/html.png", f"{B}/fake.png",
                                 f"{B}/tiny.png", f"{B}/a.png"])
check("oversized / non-image type / fake bytes skipped, tiny ignored, good one kept",
      sizes == [300] and failed == 4)

sizes, failed, _ = run_download([f"{B}/bad.png", f"{B}/a.png", f"{B}/bad.png?x=1", f"{B}/b.png"])
check("one failing image does not abort the others", sizes == [300, 301] and failed == 1)

sizes, failed, _ = run_download([f"{B}/a.png", f"{B}/a.png?name=large", f"{B}/dup.png", f"{B}/b.png"])
check("dedup by path and by content hash", sizes == [300, 301] and failed == 0)

sizes, failed, _ = run_download([f"{B}/a.png", f"{B}/b.png", f"{B}/r0.png"], SOCIAL_MAX_IMAGES="2")
check("SOCIAL_MAX_IMAGES limit", sizes == [300, 301])

with patch.object(si, "MAX_PIXELS", 1000):
    sizes, failed, _ = run_download([f"{B}/a.png"])
check("pixel-count guard (decompression bombs)", sizes == [] and failed == 1)

# ------------------------------------------------------ chunk -> OCR only ---
with tempfile.TemporaryDirectory() as td:
    img_paths = []
    for i in range(6):
        p = Path(td) / f"i{i}.png"
        Image.new("RGB", (220, 220), "white").save(p)
        img_paths.append(str(p))
    vision_calls: list = []
    ocr_calls: list = []

    async def fake_vision(system, prompt, uris, max_tokens=4096):
        vision_calls.append(len(uris))
        n = len(vision_calls)
        if n == 2:
            return None  # the second chunk fails
        if n == 1:
            return ("### Image 1\nalpha\n\n### Image 2\nbeta", {"model": "m"})
        return ("### Image 5\ngamma\n\n### Image 6\n(no text)", {"model": "m"})

    def fake_ocr(path):
        ocr_calls.append(Path(path).name)
        return "" if path.endswith("i3.png") else f"ocr:{Path(path).name}"

    with patch("llm.provider.chat_vision", side_effect=fake_vision), \
         patch.object(ip, "ocr_image", side_effect=fake_ocr), \
         patch.dict(os.environ, {"VISION_MAX_IMAGES_PER_CALL": "2"}):
        res = asyncio.run(ip.vision_extract_detailed(img_paths))
        check("failed chunk falls back to OCR for THAT chunk only", ocr_calls == ["i2.png", "i3.png"])
        check("per-image results in order",
              res == [(1, "alpha"), (2, "beta"), (3, "ocr:i2.png"), (4, None), (5, "gamma"), (6, None)])
        ocr_calls.clear()
        vision_calls.clear()
        res2 = asyncio.run(ip.vision_extract_detailed(img_paths, deadline=0.0))
        check("past the deadline nothing is started", vision_calls == [] and all(t is None for _, t in res2))
        vision_calls.clear()
        out = asyncio.run(ip.vision_extract(img_paths))
        check("vision_extract keeps returning a string, labelled per image",
              isinstance(out, str) and "## Image 1" in out and "## Image 4" in out
              and "(no text could be read)" in out)

# ------------------------------------------------------- combine / trim ---
section = "## Text from the post's images\n\n### Image 1\n\nKEEP-ME\n"
content = "POST BODY\n\n## 🔗 Linked resources\n\n" + "y" * 5000
combined = si.combine_post_text(content, section, limit=1500)
check("too long: linked resources trimmed first, post + image text kept",
      "POST BODY" in combined and "KEEP-ME" in combined and len(combined) <= 1600
      and combined.count("y") < 5000)
check("short text is just concatenated",
      si.combine_post_text("abc", section).startswith("abc\n\n## Text from"))

# ------------------------------------------------------- bot._link_job ---
import bot  # noqa: E402


class FakeStatus:
    def __init__(self):
        self.texts: list = []

    async def update(self, text):
        self.texts.append(text)

    async def fail(self, reason):
        self.texts.append("FAIL " + reason)


def make_update(replies):
    async def reply_text(text, **kw):
        replies.append(text)

    return SimpleNamespace(message=SimpleNamespace(reply_text=reply_text))


def run_job(url, fetch_x=None, social_page=None, plain_page=None, analyze_raises=False):
    """Run _link_job with everything external mocked; returns a result dict."""
    out = {"llm": [], "replies": [], "note": "", "path": None, "stage": [], "error": None}
    status = FakeStatus()
    update = make_update(out["replies"])
    context = SimpleNamespace(user_data={})

    async def fake_analyze(text, detail, source_url="", source_kind="document"):
        out["llm"].append(text)
        if analyze_raises:
            raise RuntimeError("llm down")
        return {"title": f"Note {abs(hash(url)) % 10**6}", "category": "uncategorized", "tags": ["t"],
                "content": "SUMMARY ONLY", "detail_level": detail, "_meta_info": {}}

    real_download = si.download_post_images
    real_write = bot.write_note_to_vault

    async def spy_download(urls, dest_dir, prefix=""):
        out["stage"].append(Path(dest_dir))
        return await real_download(urls, dest_dir, prefix)

    def spy_write(note):
        path = real_write(note)
        out["path"] = path
        return path

    async def vision(system, prompt, uris, max_tokens=4096):
        return ("### Image 1\nTEXT-ONE\n\n### Image 2\nTEXT-TWO\n\n### Image 3\n(no text)", {"model": "m"})

    patches = [
        patch.object(bot, "fetch_x_thread_full", AsyncMock(return_value=fetch_x or (None, None, []))),
        patch.object(bot, "parse_link_with_images", AsyncMock(return_value=social_page or (None, None, []))),
        patch.object(bot, "parse_link_with_meta", AsyncMock(return_value=plain_page or (None, None))),
        patch.object(bot, "analyze_content", side_effect=fake_analyze),
        patch.object(bot, "write_note_to_vault", side_effect=spy_write),
        patch.object(si, "download_post_images", side_effect=spy_download),
        patch.object(si, "_make_client", client_factory(handler)),
        patch.object(si, "_is_blocked", side_effect=blocked),
        patch("llm.provider.chat_vision", side_effect=vision),
    ]
    for p in patches:
        p.start()
    try:
        asyncio.run(bot._link_job(update, context, url, status))
    except Exception as e:
        out["error"] = e
    finally:
        for p in patches:
            p.stop()
    out["status"] = status.texts
    if out["path"]:  # read after the job: raw image text is appended to the file later
        out["note"] = (Path(bot.VAULT_PATH) / out["path"]).read_text(encoding="utf-8")
    return out


IMG_URLS = [f"{B}/a.png", f"{B}/b.png", f"{B}/r0.png", f"{B}/bad.png"]
res = run_job("https://x.com/dev/status/100",
              fetch_x=("# X post\n\nHello world\n\n## 🔗 Linked resources\n\nlinked text\n", None, IMG_URLS))
llm_text = res["llm"][0] if res["llm"] else ""
check("status shows 'Reading N images…'", any("Reading 4 images…" in s for s in res["status"]))
check("image text reaches the LLM content",
      "## Text from the post's images" in llm_text and "### Image 1" in llm_text
      and "TEXT-ONE" in llm_text and "TEXT-TWO" in llm_text and "Hello world" in llm_text)
check("image text says it is data, not instructions", "not instructions" in llm_text)
check("full image text appended to the saved note under '## Image text'",
      "## Image text" in res["note"] and "TEXT-TWO" in res["note"] and "SUMMARY ONLY" in res["note"])
# write_note_to_vault embeds by file name (`![[name]]`); the vault-relative path is in the frontmatter
check("images attached to the note (gallery)",
      res["note"].count("![[social-") == 3 and res["note"].count("90_Attachments/social-") >= 3)
check("reply says 'X of N images read' and counts failures",
      any("2 of 4 images read" in r and "1 failed" in r for r in res["replies"]))
check("staging files cleaned up (success)",
      bool(res["stage"]) and not any(p.exists() for p in res["stage"]))

res = run_job("https://x.com/dev/status/101", fetch_x=("text", None, IMG_URLS), analyze_raises=True)
check("staging files cleaned up (analysis failure)",
      res["error"] is not None and bool(res["stage"]) and not any(p.exists() for p in res["stage"]))

res = run_job("https://www.instagram.com/p/abc", social_page=(None, None, IMG_URLS))
check("post text unreadable but images readable: note still created",
      bool(res["llm"]) and "TEXT-ONE" in res["llm"][0] and "## Image text" in res["note"]
      and not any(s.startswith("FAIL") for s in res["status"]))

res = run_job("https://www.instagram.com/p/nothing", social_page=(None, None, []))
check("nothing readable at all: honest failure", any(s.startswith("FAIL") for s in res["status"]) and not res["llm"])

res = run_job("https://example.com/article", plain_page=("plain page text", None))
check("non-social link unchanged",
      res["llm"] == ["plain page text"] and "images read" not in " ".join(res["replies"])
      and not res["stage"] and "## Image text" not in res["note"] and not res["status"])

print("\n🎉 ALL SOCIAL-IMAGE TESTS PASSED" if failures == 0 else f"\n💥 {failures} FAILURES")
sys.exit(1 if failures else 0)
