"""Image ingestion tests: Pillow prep, data-URI, OCR fallback, vision model pick."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("VISION_MODEL", "zai/glm-4v-flash")

from PIL import Image, ImageDraw

from parsers.image_parser import (
    image_to_base64_data_uri,
    ocr_image,
    prepare_image_bytes,
    vision_extract,
)
from llm.provider import default_vision_model


def _make_image(path, text_lines):
    img = Image.new("RGB", (600, 220), "white")
    d = ImageDraw.Draw(img)
    for i, line in enumerate(text_lines):
        d.text((15, 15 + i * 45), line, fill="black")
    img.save(path)


def test_prep_and_uri():
    p = "/tmp/_t_prep.png"
    _make_image(p, ["Test"])
    data = prepare_image_bytes(p)
    assert 0 < len(data) < 200_000, f"bad size {len(data)}"
    uri = image_to_base64_data_uri(p)
    assert uri.startswith("data:image/jpeg;base64,")
    os.remove(p)
    print("✅ image prep + data URI OK")


def _has_tesseract() -> bool:
    import shutil

    try:
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return shutil.which("tesseract") is not None


def test_ocr():
    if not _has_tesseract():
        print("⏭️  OCR test skipped (tesseract not installed)")
        return
    p = "/tmp/_t_ocr.png"
    _make_image(p, ["TelegramObsidian Agent", "- reads images", "- creates notes"])
    text = ocr_image(p)
    os.remove(p)
    assert "TelegramObsidian" in text, f"OCR missed text: {text!r}"
    print("✅ OCR fallback extract OK")


def test_default_vision_model():
    m = default_vision_model()
    assert m == os.environ["VISION_MODEL"]
    print(f"✅ vision model pick: {m}")


def test_vision_extract_ocr_fallback():
    """Vision unavailable → vision_extract falls back to OCR (mocked, no tesseract needed)."""
    from unittest.mock import patch

    async def no_vision(system, prompt, uris, max_tokens=4096):
        return None

    p = "/tmp/_t_ve.png"
    _make_image(p, ["Fallback Title", "- item one", "- item two"])
    with patch("llm.provider.chat_vision", side_effect=no_vision), \
         patch("parsers.image_parser.ocr_image", return_value="Fallback Title"):
        out = asyncio.run(vision_extract([p]))
    os.remove(p)
    assert out and "Fallback" in out, f"vision_extract OCR failed: {out!r}"
    print("✅ vision_extract OCR fallback OK")


def test_vision_timeout_and_order():
    """chat_vision: VISION_TIMEOUT_SECONDS (default 60) and free Gemini first."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from llm import provider
    from llm.health import HEALTH

    HEALTH.reset()
    seen = []

    async def fake_acompletion(**kw):
        seen.append((kw["model"], kw["timeout"]))
        msg = SimpleNamespace(content="hello")
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    with patch.object(provider, "vision_fallback_chain", return_value=["a/x", "b/y"]), \
         patch("litellm.acompletion", side_effect=fake_acompletion), \
         patch.dict(os.environ, {}, clear=False):
        os.environ.pop("VISION_TIMEOUT_SECONDS", None)
        out = asyncio.run(provider.chat_vision("s", "u", ["data:image/jpeg;base64,AA=="]))
        assert out and out[1]["model"] == "a/x" and seen[0][1] == 60, seen
        os.environ["VISION_TIMEOUT_SECONDS"] = "30"
        asyncio.run(provider.chat_vision("s", "u", ["data:image/jpeg;base64,AA=="]))
        assert seen[-1][1] == 30, seen
        # a dead model is skipped
        HEALTH.dead["a/x"] = "gone"
        out = asyncio.run(provider.chat_vision("s", "u", ["data:image/jpeg;base64,AA=="]))
        assert out[1]["model"] == "b/y"
    HEALTH.reset()
    print("✅ chat_vision timeout + health skip OK")


if __name__ == "__main__":
    test_prep_and_uri()
    test_ocr()
    test_default_vision_model()
    test_vision_extract_ocr_fallback()
    test_vision_timeout_and_order()
    print("\n🎉 ALL IMAGE TESTS PASSED")