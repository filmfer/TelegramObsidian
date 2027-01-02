#!/usr/bin/env python3
"""Tests for daily model refresh, snapshot diffing, and non-overwriting validation.

Run:
    cd TelegramAgent/bot && .venv/bin/python tests/test_model_refresh.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = Path(tempfile.mkdtemp(prefix="model-refresh-test-"))
os.environ.update({
    "TELEGRAM_BOT_TOKEN": "test:token",
    "AGENT_CONFIG_PATH": str(_TMP / "config.json"),
    "DEDUP_DB_PATH": str(_TMP / "agent.db"),
    "OBSIDIAN_VAULT_PATH": str(_TMP / "vault"),
    "GEMINI_API_KEY": "x",
    "GROQ_API_KEY": "x",
})

import llm.provider as prov  # noqa: E402
from llm.model_refresh import (  # noqa: E402
    build_refresh_message,
    build_snapshot,
    diff_snapshots,
    run_model_refresh,
)

PASS, FAIL = "✅", "❌"
results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(f"{PASS if cond else FAIL} {name}")


def test_snapshot_diff_and_messages():
    reg = ["gemini/gemini-4-hydrogen", "gemini/gemini-helium"]

    # 1. First run: silent when first choice is ok
    s1 = build_snapshot(
        {"gemini": ["gemini/gemini-4-hydrogen", "gemini/gemini-4-hydrogen-image"]},
        ["gemini", "groq"],
        "gemini/gemini-4-hydrogen",
        False,
        True,
    )
    d1 = diff_snapshots(None, s1, reg)
    check("first run silent when first choice ok", build_refresh_message(d1) is None)

    # 2. First run: reports when first choice probe fails
    s1_fail = build_snapshot(
        {"gemini": ["gemini/gemini-4-hydrogen"]},
        ["gemini"],
        "gemini/gemini-4-hydrogen",
        False,
        False,
        "rate_limit",
    )
    d1_fail = diff_snapshots(None, s1_fail, reg)
    msg1 = build_refresh_message(d1_fail) or ""
    check("first run reports failing first choice", "First choice probe failed" in msg1)

    # 3. New unclassified gemini text model + removed gemini model + provider change
    s2 = build_snapshot(
        {"gemini": ["gemini/gemini-helium", "gemini/gemini-5-new"]},
        ["gemini", "groq", "zai"],
        "gemini/gemini-4-hydrogen",
        True,
        True,
    )
    d2 = diff_snapshots(s1, s2, reg)
    msg2 = build_refresh_message(d2) or ""
    check("new unclassified gemini model flagged",
          "gemini/gemini-5-new (unclassified: add to data/models.yaml)" in msg2)
    check("removed gemini model reported", "Removed Gemini model: gemini/gemini-4-hydrogen" in msg2)
    check("first choice missing reported", "First choice missing from catalog" in msg2)
    check("usable provider added reported", "zai" in msg2)

    # 4. Failed gemini listing (absent from catalog) must NOT treat models as removed
    s_no_gemini = build_snapshot({}, ["gemini", "groq"], "gemini/gemini-4-hydrogen", False, True)
    d_no_gem = diff_snapshots(s1, s_no_gemini, reg)
    check("absent provider listing not treated as all models removed",
          not d_no_gem["removed_gemini"] and build_refresh_message(d_no_gem) is None)

    # 5. OpenRouter churn only -> silent
    s_or = build_snapshot(
        {"gemini": ["gemini/gemini-4-hydrogen", "gemini/gemini-4-hydrogen-tts"],
         "openrouter": ["openrouter/new-model:free"]},
        ["gemini", "groq"],
        "gemini/gemini-4-hydrogen",
        False,
        True,
    )
    d_or = diff_snapshots(s1, s_or, reg)
    check("openrouter churn does not notify", build_refresh_message(d_or) is None)


def test_repeat_and_inconclusive():
    """Same problem reported once; busy models and failed listings stay quiet."""
    store, sent = [None], []
    fc = "gemini/gemini-4-hydrogen"

    def day(catalog, ok, kind=""):
        async def refresh():
            return catalog

        async def probe(models):
            return [{"model": m, "ok": ok, "kind": kind} for m in models]

        async def notify(text):
            sent.append(text)

        sent.clear()
        asyncio.run(run_model_refresh(
            refresh_catalog=refresh, probe=probe, get_current=lambda: fc,
            get_candidates=lambda: [fc], get_usable_providers=lambda: ["gemini"],
            provider_of=lambda m: m.split("/")[0], load_snapshot=lambda: store[0],
            save_snapshot=lambda s: store.__setitem__(0, s), notify=notify,
            registry_models=lambda: [fc]))
        return len(sent)

    cat = {"gemini": [fc]}
    check("rate-limited probe is silent", day(cat, False, "rate_limit") == 0)
    check("real failure reported once", day(cat, False, "quota") == 1)
    check("same failure silent next day", day(cat, False, "quota") == 0)
    check("rate limit between failures does not re-alert",
          day(cat, False, "rate_limit") == 0 and day(cat, False, "quota") == 0)
    check("recovery then failure alerts again", day(cat, True) == 0 and day(cat, False, "quota") == 1)
    day(cat, True)
    check("failed listing is silent", day({}, True) == 0)
    check("change after a failed listing is still noticed",
          day({"gemini": [fc, "gemini/gemini-5-x"]}, True) == 1)


def test_run_model_refresh():
    saved = []
    sent = []
    probed = []

    async def refresh():
        return {"gemini": ["gemini/gemini-4-hydrogen"], "groq": ["groq/llama-3.3-70b-versatile"]}

    async def probe(models):
        probed.extend(models)
        return [{"model": m, "ok": True, "kind": ""} for m in models]

    async def notify(text):
        sent.append(text)

    # First run -> silent, probes top 4
    msg = asyncio.run(run_model_refresh(
        refresh_catalog=refresh,
        probe=probe,
        get_current=lambda: "gemini/gemini-4-hydrogen",
        get_candidates=lambda: ["gemini/gemini-4-hydrogen", "groq/llama-3.3-70b-versatile",
                                "zai/glm-4.5-flash", "gemini/gemini-helium", "extra/model"],
        get_usable_providers=lambda: ["gemini", "groq"],
        provider_of=lambda m: m.split("/")[0],
        load_snapshot=lambda: None,
        save_snapshot=lambda s: saved.append(s),
        notify=notify,
        registry_models=lambda: ["gemini/gemini-4-hydrogen"],
    ))
    check("run_model_refresh probes top 4 candidates", len(probed) == 4)
    check("first run saves snapshot silently", len(saved) == 1 and not sent and msg is None)

    # Exception inside refresh never raises
    async def boom():
        raise RuntimeError("network down")

    res = asyncio.run(run_model_refresh(
        refresh_catalog=boom,
        probe=probe,
        get_current=lambda: "gemini/gemini-4-hydrogen",
        get_candidates=lambda: [],
        get_usable_providers=lambda: [],
        provider_of=lambda m: m.split("/")[0],
        load_snapshot=lambda: None,
        save_snapshot=lambda s: None,
        notify=notify,
        registry_models=lambda: [],
    ))
    check("run_model_refresh never raises", res is None)


def test_validate_no_overwrite_and_schedule():
    prov.set_current_model("gemini/retired-model")

    async def fake_list():
        return {"gemini": ["gemini/gemini-4-hydrogen"]}

    with patch.object(prov, "list_available_models", fake_list):
        report = asyncio.run(prov.validate_and_autoswitch())
    check("validate_and_autoswitch reports missing model",
          report is not None and "Suggested replacement" in report)
    check("validate_and_autoswitch does NOT overwrite chosen model",
          prov.get_current_model() == "gemini/retired-model")

    import bot
    src = Path(bot.__file__).read_text(encoding="utf-8")
    check("bot.py schedules model_refresh job in post_init",
          'name="model_refresh"' in src and "MODEL_REFRESH_HOURS" in src)


def main():
    test_snapshot_diff_and_messages()
    test_repeat_and_inconclusive()
    test_run_model_refresh()
    test_validate_no_overwrite_and_schedule()
    print(f"\n{sum(1 for _, ok in results if ok)}/{len(results)} checks passed")
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
