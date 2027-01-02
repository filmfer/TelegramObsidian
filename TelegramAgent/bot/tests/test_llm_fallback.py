#!/usr/bin/env python3
"""LLM fallback chain, free pool, health tracking, /book resilience.

litellm is mocked (provider.litellm_acompletion) with error texts in the
formats Groq / Gemini / OpenRouter really return.

Run:
    cd TelegramAgent/bot && .venv/bin/python tests/test_llm_fallback.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = Path(tempfile.mkdtemp(prefix="llm-fallback-test-"))
os.environ.update({
    "TELEGRAM_BOT_TOKEN": "test:token",
    "AGENT_CONFIG_PATH": str(_TMP / "config.json"),
    "DEDUP_DB_PATH": str(_TMP / "agent.db"),
    "BOOK_PROGRESS_DIR": str(_TMP / "book_progress"),
    "OBSIDIAN_VAULT_PATH": str(_TMP / "vault"),
    "GROQ_API_KEY": "x", "GEMINI_API_KEY": "x", "ZAI_API_KEY": "x",
    "LLM_MODEL": "gemini/gemini-4-hydrogen",
    "LLM_FALLBACKS": "",
    "LLM_PAID_DAILY_LIMIT": "0",
})
for k in ("OPENROUTER_API_KEY", "OLLAMA_HOST", "LLM_FREE_MODELS", "ZHIPU_API_KEY"):
    os.environ.pop(k, None)

import llm.provider as prov  # noqa: E402
from llm.errors import ErrorKind, classify_error  # noqa: E402
from llm.free_pool import free_pool, is_free  # noqa: E402
from llm.health import HEALTH, ModelHealth  # noqa: E402
from llm.model_registry import context_for, is_vision, load_registry  # noqa: E402

PASS, FAIL = "✅", "❌"
results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(f"{PASS if cond else FAIL} {name}")


class ApiErr(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status_code = status


class Timeout(Exception):
    pass


class ContextWindowExceededError(Exception):
    pass


GROQ_413 = ApiErr('litellm.RateLimitError: GroqException - {"error":{"message":"Request too large '
                  'for model `llama-3.1-8b-instant` in organization `org_x` service tier `on_demand` '
                  'on tokens per minute (TPM): Limit 6000, Requested 9512, please reduce your message '
                  'size and try again.","type":"tokens","code":"rate_limit_exceeded"}}', 413)
GROQ_TPM = ApiErr("Rate limit reached for model `llama-3.3-70b-versatile` on tokens per minute "
                  "(TPM): Limit 12000, Used 11000, Requested 3000. Please try again in 10.5s.", 429)
GROQ_TPD = ApiErr("Rate limit reached for model `x` on tokens per day (TPD): Limit 500000, Used "
                  "499000, Requested 3000. Please try again in 7m12.5s.", 429)
GEM_RPM = ApiErr('litellm.RateLimitError: VertexAIException - {"error":{"code":429,"message":"You '
                 'exceeded your current quota","status":"RESOURCE_EXHAUSTED","details":[{"quotaId":'
                 '"GenerateRequestsPerMinutePerProjectPerModel-FreeTier"},{"retryDelay": "41s"}]}}', 429)
GEM_RPD = ApiErr('{"error":{"code":429,"status":"RESOURCE_EXHAUSTED","details":[{"quotaId":'
                 '"GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}}', 429)


# ------------------------------------------------------------- classify ---
def test_classify():
    cases = [
        ("Groq 413 TPM → too_large", GROQ_413, ErrorKind.TOO_LARGE),
        ("Groq TPM 429 → rate_limit", GROQ_TPM, ErrorKind.RATE_LIMIT),
        ("Groq TPD → quota", GROQ_TPD, ErrorKind.QUOTA),
        ("Gemini per-minute → rate_limit", GEM_RPM, ErrorKind.RATE_LIMIT),
        ("Gemini per-day → quota", GEM_RPD, ErrorKind.QUOTA),
        ("OpenRouter 402 credits → quota", ApiErr("This request requires more credits", 402), ErrorKind.QUOTA),
        ("OpenRouter free-models-per-day → quota",
         ApiErr("Rate limit exceeded: free-models-per-day", 429), ErrorKind.QUOTA),
        ("401 → auth", ApiErr("Incorrect API key provided", 401), ErrorKind.AUTH),
        ("decommissioned → not_found",
         ApiErr("The model `x` has been decommissioned and is no longer supported", 400), ErrorKind.NOT_FOUND),
        ("Gemini 404 → not_found", ApiErr("models/x is not found for API version v1beta", 404), ErrorKind.NOT_FOUND),
        ("Timeout → transient", Timeout("Request timed out"), ErrorKind.TRANSIENT),
        ("503 overloaded → transient", ApiErr("The model is overloaded", 503), ErrorKind.TRANSIENT),
        ("ContextWindowExceeded → too_large", ContextWindowExceededError("too long"), ErrorKind.TOO_LARGE),
        ("other → unknown", ValueError("weird"), ErrorKind.UNKNOWN),
    ]
    for name, exc, want in cases:
        got = classify_error(exc).kind
        check(f"classify: {name}" + ("" if got is want else f" (got {got})"), got is want)
    check("Groq 413 token_limit parsed = 6000", classify_error(GROQ_413).token_limit == 6000)
    check("Groq retry 10.5s parsed", classify_error(GROQ_TPM).retry_after == 10.5)
    check("Groq retry 7m12.5s parsed", classify_error(GROQ_TPD).retry_after == 432.5)
    check("Gemini retryDelay 41s parsed", classify_error(GEM_RPM).retry_after == 41)


# --------------------------------------------------------------- health ---
def test_health():
    now = [1000.0]
    h = ModelHealth(clock=lambda: now[0])
    h.record_failure("g/a", "g", classify_error(GROQ_TPM), 100)
    check("rate limit cools down for retry-after", 10 <= h.cooldown_left("g/a") <= 10.5)
    now[0] += 11
    check("cool-down expires", h.cooldown_left("g/a") == 0)
    h.record_failure("g/b", "g", classify_error(GROQ_TPD), 100)
    check("daily quota cools ≥ 1h", h.cooldown_left("g/b") >= 3600)
    h.record_failure("g/c", "g", classify_error(GROQ_413), 9512)
    check("413 sets ceiling from provider limit", h.max_request("g/c") == 5999)
    h.record_failure("z/m", "zai", classify_error(ApiErr("invalid api key", 401)), 10)
    check("auth failure disables provider", not h.usable("z/other", "zai"))
    h.reset()
    check("reset clears everything", h.usable("z/other", "zai") and h.max_request("g/c") is None)


# ------------------------------------------------------------ free pool ---
def test_registry():
    reg = load_registry()
    check("packaged registry has gemini-4-hydrogen in free",
          "gemini/gemini-4-hydrogen" in reg["free"])
    check("packaged registry has gemini-4-neon in paid",
          "gemini/gemini-4-neon" in reg["paid"])
    check("gemini-4 context is 1048576", context_for("gemini/gemini-4-hydrogen") == 1048576)
    check("gemini-4-hydrogen is vision", is_vision("gemini/gemini-4-hydrogen"))
    check("gemini-3.5-flash-lite is vision", is_vision("gemini/gemini-3.5-flash-lite"))

    with tempfile.TemporaryDirectory() as td:
        ov = Path(td) / "models.yaml"
        ov.write_text("free:\n  - id: groq/custom-free\n    ctx: 999\npaid:\n  - gemini/gemini-4-hydrogen\n",
                      encoding="utf-8")
        reg2 = load_registry(override_path=ov)
        check("override replaces packaged registry", reg2["free"] == ["groq/custom-free"])
        check("paid listing overrides free", not is_free("gemini/gemini-4-hydrogen"))

        ov.write_text(":::bad: [yaml", encoding="utf-8")
        reg3 = load_registry(override_path=ov)
        check("malformed override falls back to packaged",
              "gemini/gemini-4-hydrogen" in reg3["free"])
        load_registry(override_path=Path(td) / "missing.yaml")
        check("missing override falls back to packaged", is_free("gemini/gemini-4-hydrogen"))


def test_free_pool():
    load_registry()
    check("gemini-4-hydrogen is free", is_free("gemini/gemini-4-hydrogen"))
    check("gemini-helium is free", is_free("gemini/gemini-helium"))
    check("gemini-4-neon (paid) is not free", not is_free("gemini/gemini-4-neon"))
    check("gemini-flash-latest alias is not free", not is_free("gemini/gemini-flash-latest"))
    check("unknown gemini model is not free", not is_free("gemini/gemini-99-flash"))

    catalog = {
        "groq": [
            "groq/llama-3.3-70b-versatile",
            "groq/llama-3.1-8b-instant",
            "groq/openai/gpt-oss-120b",
            "groq/openai/gpt-oss-20b",
            "groq/whisper-large-v3",
        ],
        "gemini": [
            "gemini/gemini-3.8-flash",
            "gemini/gemini-helium",
            "gemini/gemini-4-hydrogen",
            "gemini/gemini-4-neon",
            "gemini/gemini-flash-latest",
            "gemini/gemini-2.5-flash-image",
        ],
        "openrouter": [f"openrouter/m{i}:free" for i in range(6)] + ["openrouter/paid"],
    }
    info = {f"openrouter/m{i}:free": {"ctx": (i + 1) * 1000} for i in range(6)}
    pool = free_pool(catalog, info, limit=50)
    check("whisper excluded", "groq/whisper-large-v3" not in pool)
    check("gemini paid/latest/image excluded",
          all(m not in pool for m in ("gemini/gemini-4-neon", "gemini/gemini-flash-latest",
                                      "gemini/gemini-2.5-flash-image")))
    check("zai curated kept (no catalog)", "zai/glm-4.5-flash" in pool)
    orr = [m for m in pool if m.startswith("openrouter/")]
    check("openrouter capped to 4 largest-context :free",
          orr == ["openrouter/m5:free", "openrouter/m4:free", "openrouter/m3:free", "openrouter/m2:free"])

    # Interleaving within small limit: every available provider gets at least 1 entry
    top4 = free_pool(catalog, info, limit=4)
    provs4 = {m.split("/")[0] for m in top4}
    check("interleaving: limit=4 includes groq, zai, gemini, openrouter",
          provs4 == {"groq", "zai", "gemini", "openrouter"})

    from llm.model_registry import free_models
    gem_in_pool = [m for m in pool if m.startswith("gemini/")]
    check("gemini order follows the registry",
          gem_in_pool == [m for m in free_models() if m in gem_in_pool] and len(gem_in_pool) >= 2)
    check("70b ranked before 8b", pool.index("groq/llama-3.3-70b-versatile") < pool.index("groq/llama-3.1-8b-instant"))
    with patch.dict(os.environ, {"LLM_FREE_MODELS": "gemini/gemini-4-hydrogen"}):
        check("LLM_FREE_MODELS pinned first", free_pool(catalog, info)[0] == "gemini/gemini-4-hydrogen")


# ----------------------------------------------------------------- chat ---
class FakeLLM:
    """Scripted litellm: model -> list of outcomes (Exception or str), consumed in order."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    async def __call__(self, model, system, user, max_tokens, timeout=None):
        self.calls.append((model, max_tokens))
        outcomes = self.script.get(model) or ["ok from " + model]
        out = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if isinstance(out, Exception):
            raise out
        return out, {"total_tokens": 1}


def _setup_catalog():
    HEALTH.reset()
    HEALTH.clock = __import__("time").monotonic
    prov._set_catalog(
        {"groq": ["groq/llama-3.3-70b-versatile", "groq/llama-3.1-8b-instant"],
         "gemini": ["gemini/gemini-4-hydrogen", "gemini/gemini-helium"]},
        {"groq/llama-3.3-70b-versatile": {"ctx": 131072}},
    )
    prov.set_current_model("gemini/gemini-4-hydrogen")


async def _noop_refresh():
    return None


def run(coro):
    return asyncio.run(coro)


def test_chat():
    with patch.object(prov, "_maybe_refresh_catalog", _noop_refresh):
        # a) first choice rate-limited → next model answers, choice not overwritten
        _setup_catalog()
        fake = FakeLLM({"gemini/gemini-4-hydrogen": [GEM_RPM]})
        with patch.object(prov, "litellm_acompletion", fake):
            text, meta = run(prov.chat("sys", "hello", max_tokens=1000))
        check("fallback answers after 429", meta["model"] != "gemini/gemini-4-hydrogen" and meta["fallback"])
        check("user's first choice NOT overwritten", prov.get_current_model() == "gemini/gemini-4-hydrogen")
        check("rate-limited model cooling ~41s", 30 < HEALTH.cooldown_left("gemini/gemini-4-hydrogen") <= 41)

        # b) next call skips the cooling model entirely
        fake = FakeLLM({})
        with patch.object(prov, "litellm_acompletion", fake):
            run(prov.chat("sys", "hello", max_tokens=1000))
        check("cooling model skipped on next call", all(m != "gemini/gemini-4-hydrogen" for m, _ in fake.calls))

        # c) Groq 413 → ceiling learned → later request gets a shrunken max_tokens
        _setup_catalog()
        prov.set_current_model("groq/llama-3.1-8b-instant")
        fake = FakeLLM({"groq/llama-3.1-8b-instant": [GROQ_413, "ok"]})
        with patch.object(prov, "litellm_acompletion", fake):
            run(prov.chat("sys", "x" * 7000, max_tokens=8192))
            first = [c for c in fake.calls if c[0] == "groq/llama-3.1-8b-instant"]
            fake.calls.clear()
            run(prov.chat("sys", "x" * 7000, max_tokens=8192))
        second = [c for c in fake.calls if c[0] == "groq/llama-3.1-8b-instant"]
        check("413 model retried with max_tokens shrunk to fit 6000",
              first and first[0][1] == 8192 and second and second[0][1] < 6000 - 2000)

        # d) everything too large → AllProvidersFailedError.too_large
        _setup_catalog()
        fake = FakeLLM({m: [GROQ_413] for m in prov.candidate_models()})
        with patch.object(prov, "litellm_acompletion", fake):
            try:
                run(prov.chat("sys", "x" * 50000, max_tokens=2000))
                check("all too large → AllProvidersFailedError(too_large)", False)
            except prov.AllProvidersFailedError as e:
                check("all too large → AllProvidersFailedError(too_large)", e.too_large)

        # e) everything rate-limited, no wait allowed → ProviderRateLimitError
        _setup_catalog()
        fake = FakeLLM({m: [GROQ_TPM] for m in prov.candidate_models()})
        with patch.object(prov, "litellm_acompletion", fake):
            try:
                run(prov.chat("sys", "hi", max_tokens=500))
                check("all rate-limited → ProviderRateLimitError", False)
            except prov.ProviderRateLimitError as e:
                check("all rate-limited → ProviderRateLimitError", e.retry_in is not None)

        # f) max_wait: all cooling → sleeps until the first recovers, then succeeds
        _setup_catalog()
        now = [5000.0]
        HEALTH.clock = lambda: now[0]
        slept = []

        async def fake_sleep(secs):
            slept.append(secs)
            now[0] += secs

        fake = FakeLLM({m: [GROQ_TPM, "recovered"] for m in prov.candidate_models()})
        with patch.object(prov, "litellm_acompletion", fake), patch("asyncio.sleep", fake_sleep):
            text, meta = run(prov.chat("sys", "hi", max_tokens=500, max_wait=60))
        check("max_wait: waited for cool-down then answered", text == "recovered" and slept and slept[0] <= 12)

        # g) transient (non-timeout) error → one retry on the same model
        _setup_catalog()
        fake = FakeLLM({"gemini/gemini-4-hydrogen": [ApiErr("The model is overloaded", 503), "second try"]})
        with patch.object(prov, "litellm_acompletion", fake), patch("asyncio.sleep", fake_sleep):
            text, meta = run(prov.chat("sys", "hi", max_tokens=500))
        check("transient error retried on same model", text == "second try"
              and meta["model"] == "gemini/gemini-4-hydrogen")

        # g2) timeout → no same-model retry (moves on to the next model)
        _setup_catalog()
        fake = FakeLLM({"gemini/gemini-4-hydrogen": [Timeout("timed out"), "second try"]})
        with patch.object(prov, "litellm_acompletion", fake), patch("asyncio.sleep", fake_sleep):
            text, meta = run(prov.chat("sys", "hi", max_tokens=500))
        check("timeout not retried on same model",
              sum(m == "gemini/gemini-4-hydrogen" for m, _ in fake.calls) == 1)

        # h) auth failure → whole provider skipped afterwards
        _setup_catalog()
        prov.set_current_model("zai/glm-4.5-flash")
        fake = FakeLLM({"zai/glm-4.5-flash": [ApiErr("invalid api key", 401)]})
        with patch.object(prov, "litellm_acompletion", fake):
            run(prov.chat("sys", "hi", max_tokens=500))
            fake.calls.clear()
            run(prov.chat("sys", "hi", max_tokens=500))
        check("rejected key → provider skipped", all(not m.startswith("zai/") for m, _ in fake.calls))

        # i) auto mode → free pool first
        _setup_catalog()
        prov.set_current_model("auto")
        fake = FakeLLM({})
        with patch.object(prov, "litellm_acompletion", fake):
            _t, meta = run(prov.chat("sys", "hi", max_tokens=500))
        check("auto mode starts with best free model (groq 70b)", meta["model"] == "groq/llama-3.3-70b-versatile")
        prov.set_current_model("gemini/gemini-4-hydrogen")
        HEALTH.clock = __import__("time").monotonic


def test_paid_guard():
    with patch.object(prov, "_maybe_refresh_catalog", _noop_refresh):
        _setup_catalog()
        prov.set_current_model("groq/llama-3.3-70b-versatile")
        cfg = prov._load_config()
        cfg.pop("paid_usage", None)
        prov._save_config(cfg)
        prov._paid_skip_logged.clear()

        with patch.object(prov, "DEFAULT_FALLBACKS", ["gemini/gemini-4-neon"]):
            # limit=0 -> paid fallback skipped
            fake = FakeLLM({"groq/llama-3.3-70b-versatile": [GEM_RPM]})
            with patch.dict(os.environ, {"LLM_PAID_DAILY_LIMIT": "0"}), \
                    patch.object(prov, "litellm_acompletion", fake):
                _t, meta = run(prov.chat("sys", "hi", max_tokens=500))
            check("paid fallback skipped when LLM_PAID_DAILY_LIMIT=0",
                  all(m != "gemini/gemini-4-neon" for m, _ in fake.calls))

            # limit=1 -> 1st call allowed & counted, 2nd call skipped
            prov._paid_skip_logged.clear()
            HEALTH.reset()
            fake = FakeLLM({"groq/llama-3.3-70b-versatile": [GEM_RPM, GEM_RPM]})
            with patch.dict(os.environ, {"LLM_PAID_DAILY_LIMIT": "1"}), \
                    patch.object(prov, "litellm_acompletion", fake):
                _t, meta1 = run(prov.chat("sys", "hi", max_tokens=500))
                HEALTH.cooldown_until.clear()
                _t, meta2 = run(prov.chat("sys", "hi", max_tokens=500))
            neon_calls = [m for m, _ in fake.calls if m == "gemini/gemini-4-neon"]
            check("paid fallback allowed once then blocked at limit=1",
                  len(neon_calls) == 1 and meta1["model"] == "gemini/gemini-4-neon"
                  and meta2["model"] != "gemini/gemini-4-neon")
            with patch.dict(os.environ, {"LLM_PAID_DAILY_LIMIT": "1"}):
                used, limit = prov.get_paid_usage_today()
            check("paid usage counted (used/limit == 1/1)", used == 1 and limit == 1)
            import json as _json
            on_disk = _json.loads(prov.CONFIG_PATH.read_text(encoding="utf-8"))
            usage = on_disk.get("paid_usage") or {}
            check("paid usage persisted in config.json (temp dir) keyed by UTC date",
                  prov.CONFIG_PATH.parent == _TMP and usage.get("count") == 1
                  and usage.get("date") == prov._utc_today())

            # a transient retry is a second paid call: blocked at limit=1
            prov._save_config({**prov._load_config(), "paid_usage": {}})
            HEALTH.reset()
            fake = FakeLLM({"groq/llama-3.3-70b-versatile": [GEM_RPM],
                            "gemini/gemini-4-neon": [Timeout("timed out"), "late"]})

            async def no_sleep(_s):
                return None

            with patch.dict(os.environ, {"LLM_PAID_DAILY_LIMIT": "1"}), \
                    patch.object(prov, "litellm_acompletion", fake), patch("asyncio.sleep", no_sleep):
                run(prov.chat("sys", "hi", max_tokens=500))
            check("paid retry does not exceed the daily limit",
                  sum(m == "gemini/gemini-4-neon" for m, _ in fake.calls) == 1)
            check("automatic probes never include paid fallbacks",
                  "gemini/gemini-4-neon" in prov.candidate_models()
                  and "gemini/gemini-4-neon" not in prov.probe_candidates())
            prov._save_config({**prov._load_config(),
                               "paid_usage": {"date": prov._utc_today(), "count": 1}})

        # explicit first choice paid model is always allowed and not counted
        HEALTH.reset()  # earlier timeout/transient cases cooled models down
        prov.set_current_model("gemini/gemini-4-neon")
        fake = FakeLLM({})
        with patch.dict(os.environ, {"LLM_PAID_DAILY_LIMIT": "0"}), \
                patch.object(prov, "litellm_acompletion", fake):
            _t, meta = run(prov.chat("sys", "hi", max_tokens=500))
        used_after, _ = prov.get_paid_usage_today()
        check("explicit first-choice paid model allowed and not counted",
              meta["model"] == "gemini/gemini-4-neon" and used_after == 1)
        prov.set_current_model("gemini/gemini-4-hydrogen")


def test_thinking_and_vision():
    import json as _json
    import httpx

    # kwargs helper checks
    kw_think = prov._build_completion_kwargs(
        "gemini/gemini-4-hydrogen", [{"role": "user", "content": "hi"}], 5, 0.4, 120
    )
    check("thinking model omits temperature", "temperature" not in kw_think)
    check("thinking model sets thinkingConfig low",
          kw_think.get("thinkingConfig") == {"thinkingLevel": "low"})
    check("thinking model adds 8192 headroom", kw_think.get("max_tokens") == 5 + 8192)
    kw_cap = prov._build_completion_kwargs(
        "gemini/gemini-helium", [{"role": "user", "content": "hi"}], 64000, 0.4, 120
    )
    check("thinking headroom capped at 65536", kw_cap.get("max_tokens") == 65536)

    # size planning accounts for headroom
    with patch.object(prov, "_request_limit", return_value=10000):
        check("size planning subtracts 8192 headroom",
              prov._fit_max_tokens("gemini/gemini-4-hydrogen", 1500, 1000) is None)
        check("size planning fits when room >= floor + headroom",
              prov._fit_max_tokens("gemini/gemini-4-hydrogen", 500, 1000) is not None)

    # Proof test: mock HTTP layer (httpx.AsyncClient.send) and call litellm_acompletion
    captured = []

    async def fake_send(self, request, **kwargs):
        captured.append(_json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "OK"}]}, "finishReason": "STOP"}]},
            request=request,
        )

    async def fake_post(self, url, *args, **kwargs):
        body = kwargs.get("json")
        if body is None and kwargs.get("data") is not None:
            body = _json.loads(kwargs["data"])
        captured.append(body or {})
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"role": "model", "parts": [{"text": "OK"}]},
                                  "finishReason": "STOP"}],
                  "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1,
                                    "totalTokenCount": 4}},
            request=httpx.Request("POST", str(url)),
        )

    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    resp = None
    try:
        # Both litellm's handler and raw httpx are stubbed: no socket is ever opened.
        with patch.object(AsyncHTTPHandler, "post", fake_post), \
                patch.object(httpx.AsyncClient, "send", fake_send):
            resp, _ = run(prov.litellm_acompletion(
                "gemini/gemini-4-hydrogen", "Reply OK", "ping", max_tokens=5))
    except Exception as e:  # report as a failed check, not a crash
        print(f"   proof call raised: {type(e).__name__}: {e}")
    check("HTTP proof: litellm_acompletion returned OK", resp == "OK" and len(captured) == 1)
    gen = (captured[0].get("generationConfig") or {}) if captured else {}
    tc = gen.get("thinkingConfig") or {}
    check("HTTP proof: generationConfig.thinkingConfig.thinkingLevel == 'low'",
          tc.get("thinkingLevel") == "low")
    check("HTTP proof: no thinkingBudget in generationConfig.thinkingConfig",
          "thinkingBudget" not in tc)
    check("HTTP proof: temperature omitted", "temperature" not in gen)
    check("HTTP proof: maxOutputTokens includes headroom (8197)",
          (gen.get("maxOutputTokens") or gen.get("max_output_tokens")) == 5 + 8192)

    # Vision fallback chain (Task F)
    with patch.dict(os.environ, {"VISION_MODEL": ""}):
        vchain = prov.vision_fallback_chain()
    check("vision_fallback_chain excludes retired gemini-2.0-flash",
          "gemini/gemini-2.0-flash" not in vchain)
    check("vision_fallback_chain includes registry free vision gemini models",
          all(m in vchain for m in ("gemini/gemini-4-hydrogen", "gemini/gemini-helium", "gemini/gemini-3.8-flash")))

    # Naive last_model_check (Task H1)
    cfg = prov._load_config()
    cfg["last_model_check"] = "2020-01-01T00:00:00"
    prov._save_config(cfg)
    with patch.object(prov, "list_available_models", _noop_refresh):
        run(prov._maybe_refresh_catalog())
    check("naive last_model_check handled without TypeError", True)


# --------------------------------------------------------- book helpers ---
def test_book_summarizer():
    import llm.book_summarizer as bs

    async def fake_chat(prompt, text, max_tokens, max_wait):
        if len(text) > 5000:
            raise prov.AllProvidersFailedError("big", [], too_large=True)
        return f"summary of {len(text)} chars\nKEYWORD: a, b", {}

    with patch.object(bs, "chat", fake_chat):
        out = run(bs.summarize_chunk("p", ("para " * 200 + "\n\n") * 12))
        check("too-large chunk auto-halved and joined", out.count("summary of") >= 2)
        check("KEYWORD footer stripped", "KEYWORD" not in out)
        prompts = []

        def mk(part, parts):
            prompts.append((part, parts))
            return "p"
        out = run(bs.summarize_chapter(mk, ("word " * 400 + "\n\n") * 15, chunk_chars=4000))
        check("long chapter summarized in parts (no truncation)",
              len(prompts) > 1 and all(n == len(prompts) for _, n in prompts) and "#### Part 1/" in out)

    # A refusal is retried once, then replaced by an honest placeholder
    refusal = "I’m sorry, but I can’t create a detailed summary of that chapter."
    for answers, want in (([refusal, "## Overview\nGood"], "## Overview\nGood"),
                          ([refusal, refusal], bs.NO_SUMMARY)):
        calls = []

        async def refusing_chat(prompt, text, max_tokens, max_wait):
            calls.append((prompt, text))
            return answers[len(calls) - 1], {}

        with patch.object(bs, "chat", refusing_chat):
            out = run(bs.summarize_chunk("p", "text"))
        check(f"refusal retried once → {want[:12]!r}",
              out == want and calls == [("p", "text"), ("p" + bs._RETRY_NOTE, "text")])
    check("real summaries are not refusals", not any(map(bs.is_refusal, (
        "**Overview** This chapter says sorry, but I can't is a refusal.",
        "I cannot stress enough… " + "detail " * 300, "", "Sorry, Wrong Number is a thriller.",
        "I cannot stress enough how useful this is."))))
    check("other refusal wordings are recognised", all(map(bs.is_refusal, (
        "Unfortunately, I am unable to provide a summary.", "I cannot fully summarize this.",
        "It looks like I don't have the chapter text."))))
    from parsers.book_parser import _is_toc_page
    check("a chapter page that mentions many sections is not a contents page",
          not _is_toc_page("Chapter 1: Start\n" + "\n".join(
              f"Section {n}: Topic\nline one\nline two\nline three" for n in range(1, 7))))

    # Table of contents is not a chapter; tabs in headings are cleaned
    import pypdf
    from types import SimpleNamespace
    from parsers.book_parser import extract_chapters
    toc = "Table\tof\tcontents\n" + "\n".join(f"Chapter\t{n}:\tTitle\t{n}" for n in range(1, 7))
    pages = ["Cover " * 100, "Chapter\t1:\tTitle\t1\n" + toc] + [
        f"Chapter\t{n}:\tTitle\t{n}\n" + "Body text here. " * 40 for n in range(1, 7)]
    reader = SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda t=t: t) for t in pages])
    with patch.object(pypdf, "PdfReader", lambda _p: reader):
        chs = extract_chapters("book.pdf")
    check("PDF contents page is not a chapter, titles have no tabs",
          [c["title"] for c in chs] == ["Front Matter"] + [f"Chapter {n}: Title {n}" for n in range(1, 7)])
    check("contents page text is kept in the front matter", "Table\tof\tcontents" in chs[0]["text"])

    from parsers.book_parser import split_into_chunks
    chunks_zero = split_into_chunks("a" * 2500, max_chars=0)
    check("split_into_chunks(max_chars=0) terminates safely", len(chunks_zero) >= 1)
    chunks_tiny = split_into_chunks("a" * 50, max_chars=1)
    check("split_into_chunks(max_chars=1) advances and terminates", len(chunks_tiny) == 50)

    from storage.book_progress import (
        ChapterProgress, clear_progress, load_progress, progress_key, save_progress,
    )
    key = progress_key("", "Book", 123)
    entries = {
        1: ChapterProgress(summary="a", hash="h1", chunk_chars=12000),
        3: ChapterProgress(summary="c", hash="h3", chunk_chars=12000),
    }
    check("checkpoint save returns True", save_progress(key, entries) is True)
    check("checkpoint round-trip", load_progress(key) == entries)
    clear_progress(key)
    check("checkpoint cleared", load_progress(key) == {})


# ------------------------------------------------- book end-to-end resume ---
class FakeStatus:
    def __init__(self):
        self.texts = []

    async def edit_text(self, text, **_kw):
        self.texts.append(text)


class FakeMessage:
    async def reply_text(self, text, **_kw):
        return FakeStatus()


def test_book_resume():
    import bot
    from types import SimpleNamespace

    raw = "".join(f"Chapter {n}\n\n" + ("Sentence about topic. " * 1200) + "\n\n" for n in range(1, 4))
    meta = {"title": "Test Book", "authors": ["A"], "text": raw, "path": ""}
    upd = SimpleNamespace(message=FakeMessage())
    calls = []
    fail_after_first = [True]

    async def fake_summarize_chapter(make_prompt, text, chunk_chars=0):
        idx = len(calls) + 1
        calls.append(make_prompt(1, 1)[:40])
        if fail_after_first[0] and idx > 1:
            raise prov.ProviderRateLimitError("busy", retry_in=60)
        return f"summary {idx}"

    async def fake_chat(prompt, text, max_tokens=0, max_wait=0):
        return ('META_JSON: {"title": "Test Book — Study Notes", "category": "books", '
                '"tags": ["book"]}\n\n## 🎯 Synopsis\nGood book.'), {}

    with patch.object(bot, "summarize_chapter", fake_summarize_chapter), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st = FakeStatus()
        run(bot._process_book_task(upd, meta, "book", "", None, st))
        check("run 1 pauses (not 'failed') when models are busy", any("Paused" in t for t in st.texts))
        from storage.book_progress import load_progress, progress_key
        key = progress_key("", "Test Book", len(bot.clean_book_text(raw)))
        saved = load_progress(key)
        check("run 1 checkpointed finished chapter", list(saved) == [1])

        fail_after_first[0] = False
        calls.clear()
        st = FakeStatus()
        run(bot._process_book_task(upd, meta, "book", "", None, st))
        check("run 2 resumes: chapter 1 not re-summarized", len(calls) >= 1 and all("chapter 1 " not in c for c in calls))
        check("run 2 writes the note", any("Study notes ready" in t for t in st.texts))
        check("checkpoint cleared after success", load_progress(key) == {})


def test_book_pipeline_fixes() -> None:
    import json
    from types import SimpleNamespace
    import bot
    from storage.book_progress import clear_progress, load_progress, progress_key
    from storage.dedup_store import check_duplicate, record_processed

    orig_sleep = asyncio.sleep

    async def fast_sleep(_delay: float = 0) -> None:
        await orig_sleep(0)

    async def fake_chat(prompt: str, text: str, max_tokens: int = 0, max_wait: float = 0):
        return (
            'META_JSON: {"title": "Fix Book — Study Notes", "category": "books", '
            '"tags": ["book"]}\n\n## 🎯 Synopsis\nGood book.'
        ), {}

    def make_meta(title: str) -> dict:
        return {"title": title, "authors": ["A"], "text": "Sentence. " * 100, "path": "fake.epub"}

    def make_chapters(n: int, prefix: str = "body") -> list[dict]:
        return [{"title": f"Chapter {i}", "text": f"{prefix} chapter {i}"} for i in range(1, n + 1)]

    # (a) Two concurrent _process_book_task calls for the same book
    fp_a = "fp-concurrent-1"
    meta_a = make_meta("Concurrent Book")
    chapters_a = make_chapters(2, "conc")
    sum_calls_a: list[str] = []
    write_calls_a: list[dict] = []

    async def fake_sum_a(make_prompt, text: str, chunk_chars: int = 0) -> str:
        sum_calls_a.append(text)
        await orig_sleep(0)
        return f"sum:{text}"

    def fake_write_a(note_dict: dict) -> str:
        write_calls_a.append(note_dict)
        return "books/concurrent.md"

    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_a), \
            patch.object(bot, "summarize_chapter", fake_sum_a), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "write_note_to_vault", fake_write_a), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st1, st2 = FakeStatus(), FakeStatus()
        u1 = SimpleNamespace(message=FakeMessage())
        u2 = SimpleNamespace(message=FakeMessage())

        async def run_both() -> None:
            await asyncio.gather(
                bot._process_book_task(u1, meta_a, "book", "", None, st1, fingerprint=fp_a),
                bot._process_book_task(u2, meta_a, "book", "", None, st2, fingerprint=fp_a),
            )

        run(run_both())
    check("concurrent book: exactly one note written", len(write_calls_a) == 1)
    check("concurrent book: one summarize_chapter per chapter", len(sum_calls_a) == 2)
    check("concurrent book: second task notified already processing",
          any("already being processed" in t for t in st1.texts + st2.texts))
    check("concurrent book: active key released", not bot._active_book_keys)

    # (b) Active key released after pause and after RuntimeError
    meta_b = make_meta("Release Book")
    chapters_b = make_chapters(3, "rel")

    async def fake_sum_pause(make_prompt, text: str, chunk_chars: int = 0) -> str:
        raise prov.ProviderRateLimitError("busy", retry_in=60)

    async def fake_sum_boom(make_prompt, text: str, chunk_chars: int = 0) -> str:
        raise RuntimeError("unexpected boom")

    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_b), \
            patch.object(bot, "summarize_chapter", fake_sum_pause), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st_b1 = FakeStatus()
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), meta_b, "book", "", None, st_b1,
            fingerprint="fp-release-pause",
        ))
    check("active key released after pause", not bot._active_book_keys)

    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_b), \
            patch.object(bot, "summarize_chapter", fake_sum_boom), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st_b2 = FakeStatus()
        try:
            run(bot._process_book_task(
                SimpleNamespace(message=FakeMessage()), meta_b, "book", "", None, st_b2,
                fingerprint="fp-release-err",
            ))
        except RuntimeError:
            pass
    check("active key released after RuntimeError", not bot._active_book_keys)

    # (c) Changed chapter text at same chapter number is re-summarised
    fp_c = "fp-hash-check"
    meta_c = make_meta("Hash Book")
    chapters_c1 = [
        {"title": "Ch 1", "text": "ch1-original"},
        {"title": "Ch 2", "text": "ch2-original"},
        {"title": "Ch 3", "text": "ch3-original"},
    ]
    chapters_c2 = [
        {"title": "Ch 1", "text": "ch1-original"},
        {"title": "Ch 2", "text": "ch2-edited"},
        {"title": "Ch 3", "text": "ch3-original"},
    ]
    fail_ch3 = [True]
    called_c: list[str] = []

    async def fake_sum_c(make_prompt, text: str, chunk_chars: int = 0) -> str:
        called_c.append(text)
        if fail_ch3[0] and text == "ch3-original":
            raise prov.ProviderRateLimitError("busy", retry_in=60)
        return f"summary:{text}"

    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_c1), \
            patch.object(bot, "summarize_chapter", fake_sum_c), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), meta_c, "book", "", None, FakeStatus(),
            fingerprint=fp_c,
        ))
    fail_ch3[0] = False
    called_c.clear()
    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_c2), \
            patch.object(bot, "summarize_chapter", fake_sum_c), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), meta_c, "book", "", None, FakeStatus(),
            fingerprint=fp_c,
        ))
    check("changed chapter re-summarised; unchanged skipped",
          "ch1-original" not in called_c
          and "ch2-edited" in called_c
          and "ch3-original" in called_c)

    # (d) Old-format checkpoint does not crash and chapter 1 is re-summarised
    fp_d = "fp-old-format"
    meta_d = make_meta("Old Format Book")
    chapters_d = [{"title": "Ch 1", "text": "old-fmt-ch1"}, {"title": "Ch 2", "text": "old-fmt-ch2"}]
    pkey_d = progress_key(fp_d, meta_d["title"], len(bot.clean_book_text(meta_d["text"])))
    pfile_d = Path(os.environ["BOOK_PROGRESS_DIR"]) / f"{pkey_d}.json"
    pfile_d.parent.mkdir(parents=True, exist_ok=True)
    pfile_d.write_text(json.dumps({"chapters": {"1": "old summary"}}), encoding="utf-8")
    called_d: list[str] = []

    async def fake_sum_d(make_prompt, text: str, chunk_chars: int = 0) -> str:
        called_d.append(text)
        return f"fresh:{text}"

    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_d), \
            patch.object(bot, "summarize_chapter", fake_sum_d), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st_d = FakeStatus()
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), meta_d, "book", "", None, st_d,
            fingerprint=fp_d,
        ))
    check("old-format checkpoint re-summarises chapter 1 without crash",
          "old-fmt-ch1" in called_d and any("Study notes ready" in t for t in st_d.texts))

    # (e) Failed save wording on pause
    fp_e = "fp-failed-save"
    meta_e = make_meta("Failed Save Book")
    chapters_e = make_chapters(4, "fsave")

    async def fake_sum_e(make_prompt, text: str, chunk_chars: int = 0) -> str:
        if text.endswith("chapter 1"):
            return "sum 1"
        raise prov.ProviderRateLimitError("busy", retry_in=60)

    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_e), \
            patch.object(bot, "summarize_chapter", fake_sum_e), \
            patch.object(bot, "save_progress", lambda *_a, **_k: False), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st_e = FakeStatus()
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), meta_e, "book", "", None, st_e,
            fingerprint=fp_e,
        ))
    pause_e = st_e.texts[-1] if st_e.texts else ""
    check("failed save pause warns progress could not be saved (no resume promise)",
          "progress could not be saved" in pause_e.lower()
          and "0 chapters saved" in pause_e
          and "to resume" not in pause_e.lower()
          and "to finish" not in pause_e.lower())

    # (f) Failed dedup insert keeps checkpoint + record_processed return values
    fp_f = "fp-failed-dedup"
    meta_f = make_meta("Failed Dedup Book")
    chapters_f = make_chapters(2, "fdedup")
    pkey_f = progress_key(fp_f, meta_f["title"], len(bot.clean_book_text(meta_f["text"])))

    async def fake_sum_ok(make_prompt, text: str, chunk_chars: int = 0) -> str:
        return f"ok:{text}"

    record_calls = []

    async def fake_arecord_fail(*a, **_k) -> bool:
        record_calls.append(a)
        return False

    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_f), \
            patch.object(bot, "summarize_chapter", fake_sum_ok), \
            patch.object(bot, "arecord_processed", fake_arecord_fail), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st_f = FakeStatus()
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), meta_f, "book", "", None, st_f,
            fingerprint=fp_f,
        ))
    pfile_f = Path(os.environ["BOOK_PROGRESS_DIR"]) / f"{pkey_f}.json"
    check("dedup insert was attempted for the book",
          len(record_calls) == 1 and record_calls[0][0] == fp_f)
    check("failed dedup insert keeps checkpoint file", pfile_f.exists())
    clear_progress(pkey_f)
    check("record_processed returns True on insert",
          record_processed("fp-dedup-unit-1", "book", "src", "books/u1.md") is True)
    check("record_processed really inserted the row",
          (check_duplicate("fp-dedup-unit-1") or {}).get("note_path") == "books/u1.md")
    check("record_processed returns True on re-insert",
          record_processed("fp-dedup-unit-1", "book", "src", "books/u1.md") is True)
    check("record_processed returns False on empty fingerprint",
          record_processed("", "book", "src", "books/u1.md") is False)

    # (f2) Nothing finished yet: the pause must not promise a resume
    async def fail_all(make_prompt, text: str, chunk_chars: int = 0) -> str:
        raise prov.ProviderRateLimitError("busy", retry_in=60)

    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: make_chapters(5, "none")), \
            patch.object(bot, "summarize_chapter", fail_all), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st_n = FakeStatus()
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), make_meta("Nothing Done Book"), "book",
            "", None, st_n, fingerprint="fp-nothing-done",
        ))
    check("pause with no finished chapters promises no resume",
          "No chapters finished yet" in st_n.texts[-1] and "resume" not in st_n.texts[-1])

    # (g) Threshold: 1 failed of 5 pauses; 1 failed of 10 is accepted (and keeps checkpoint)
    async def fail_ch3_only(make_prompt, text: str, chunk_chars: int = 0) -> str:
        if text.endswith("chapter 3"):
            raise prov.ProviderRateLimitError("busy", retry_in=60)
        return f"ok:{text}"

    meta_5 = make_meta("Five Chapter Book")
    chapters_5 = make_chapters(5, "t5")
    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_5), \
            patch.object(bot, "summarize_chapter", fail_ch3_only), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st_5 = FakeStatus()
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), meta_5, "book", "", None, st_5,
            fingerprint="fp-thresh-5",
        ))
    check("threshold: 1 failed of 5 pauses",
          any("1 of 5 chapters could not be summarized" in t for t in st_5.texts)
          and not any("Study notes ready" in t for t in st_5.texts))

    fp_10 = "fp-thresh-10"
    meta_10 = make_meta("Ten Chapter Book")
    chapters_10 = make_chapters(10, "t10")
    pkey_10 = progress_key(fp_10, meta_10["title"], len(bot.clean_book_text(meta_10["text"])))
    with patch.object(asyncio, "sleep", fast_sleep), \
            patch.object(bot, "extract_chapters", lambda *_a, **_k: chapters_10), \
            patch.object(bot, "summarize_chapter", fail_ch3_only), \
            patch.object(bot, "chat", fake_chat), \
            patch.object(bot, "BOOK_FULLTEXT", False):
        st_10 = FakeStatus()
        run(bot._process_book_task(
            SimpleNamespace(message=FakeMessage()), meta_10, "book", "", None, st_10,
            fingerprint=fp_10,
        ))
    check("threshold: 1 failed of 10 is accepted",
          any("Study notes ready" in t for t in st_10.texts))
    check("placeholder note keeps checkpoint for --force retry",
          len(load_progress(pkey_10)) == 9)
    clear_progress(pkey_10)


# ------------------------------------------------------------ /models UI ---
def test_reset_and_catalog_races():
    err = classify_error(GEM_RPM)
    _setup_catalog()
    HEALTH.reset()

    async def reset_during_call(**_k):
        HEALTH.reset()
        raise RuntimeError(GEM_RPM if isinstance(GEM_RPM, str) else str(GEM_RPM))

    with patch.object(prov, "litellm_acompletion", reset_during_call):
        res = run(prov.probe_models(["groq/openai/gpt-oss-120b"]))
    check("failure of a call started before a reset is ignored",
          not res[0]["ok"] and not HEALTH.cooldown_until and not HEALTH.dead)
    HEALTH.record_failure("groq/m", "groq", err, 1, HEALTH.generation)
    check("failure after the reset still counts", HEALTH.cooldown_left("groq/m") > 0)
    HEALTH.reset()

    active, peak, order = 0, 0, []

    async def fetch():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        n = len(order)
        order.append(n)
        await asyncio.sleep(0.02 if n == 0 else 0)  # the older fetch is the slow one
        active -= 1
        return {"groq": [f"groq/{n}"]}

    async def both():
        return await asyncio.gather(prov.list_available_models(), prov.list_available_models())

    with patch.object(prov, "_fetch_catalog", fetch):
        got = run(both())
    check("catalog refreshes never overlap", peak == 1 and [g["groq"][0] for g in got] == ["groq/0", "groq/1"])


def test_interactive_wait():
    from types import SimpleNamespace

    import bot
    import llm.analyzer as an
    import llm.video_summarizer as vs
    waits = {}

    def fake(name):
        async def chat(*_a, max_wait=0.0, **_k):
            waits[name] = max_wait
            return 'META_JSON: {"title": "T", "category": "ai", "tags": []}\n\nBody', {}
        return chat

    with patch.object(an, "chat", fake("raw")):
        run(an._extract_metadata("text"))
    with patch.object(vs, "chat", fake("video")):
        run(vs.summarize_video({}, [SimpleNamespace(text="words")], "ai"))

    async def no_dup(*_a, **_k):
        return False

    async def page(_url):
        return "page text"

    async def quiet(*_a, **_k):
        return None

    status = SimpleNamespace(update=quiet, fail=quiet)
    upd = SimpleNamespace(message=SimpleNamespace(reply_text=quiet), callback_query=None)
    with patch.object(bot, "chat", fake("research")), \
            patch.object(bot, "_reject_duplicate", no_dup), \
            patch.object(bot, "search_web", lambda *_a: [{"title": "t", "url": "http://x"}]), \
            patch.object(bot, "parse_link", page), \
            patch.object(bot, "write_note_to_vault", lambda _n: None):
        run(bot._research_topic(upd, None, "topic", status))
    import llm.health as health
    check("interactive wait covers the default cool-down",
          an.INTERACTIVE_MAX_WAIT > health.RATE_LIMIT_COOLDOWN + 1)
    check("/raw, video and /research wait out short rate limits",
          waits == dict.fromkeys(("raw", "video", "research"), an.INTERACTIVE_MAX_WAIT))


def test_model_menu():
    from types import SimpleNamespace

    import model_menu as mm

    _setup_catalog()
    HEALTH.record_failure("gemini/gemini-4-hydrogen", "gemini", classify_error(GEM_RPM), 100)
    HEALTH.record_failure("groq/llama-3.1-8b-instant", "groq",
                          classify_error(ApiErr("model has been decommissioned", 400)), 100)
    catalog = prov.get_catalog()
    text = mm.overview_text(catalog)
    check("overview shows first choice", "First choice: gemini/gemini-4-hydrogen" in text)
    check("overview shows paid fallback usage", "Paid fallbacks today:" in text)
    check("overview shows cooling model + reason", "Cooling down" in text and "rate_limit" in text)
    check("overview shows dead model", "Unavailable this session: groq/llama-3.1-8b-instant" in text)
    check("overview lists provider status", "✅ groq" in text and "⚪ openrouter (no key)" in text)
    check("message fits Telegram limit", len(text) < 3500)

    ctx = SimpleNamespace(bot_data={})
    markup, count = mm.build_keyboard(catalog)
    rows = markup.inline_keyboard
    check("keyboard: Auto + Test/Reset rows first",
          rows[0][0].callback_data == "swm:auto"
          and [b.callback_data for b in rows[1]] == ["mdl:test", "mdl:reset"])
    check("keyboard: current model listed first with ✅", rows[2][0].text.startswith("✅ gemini/gemini-4-hydrogen"))
    check("keyboard: callback data ≤ 64 bytes", all(len(b.callback_data) <= 64 for r in rows for b in r))

    edits = []

    answers = []

    async def answer(*a, **k):
        answers.append((a, k))

    async def edit(text, **_k):
        edits.append(text)

    query = SimpleNamespace(data="swm:auto", answer=answer, edit_message_text=edit)
    run(mm.model_choice_callback(SimpleNamespace(callback_query=query), ctx))
    check("tap Auto sets 'auto' mode", prov.get_current_model() == "auto" and "Auto" in edits[-1])

    # A button of an older menu still selects the model on its label
    old_model = sorted(mm.selectable_models(catalog) - {prov.get_current_model()})[0]
    old_button = next(b for r in rows[2:] for b in r if old_model in b.text)
    changed = {"groq": ["groq/aaa-new-model", old_model]}  # every position shifts
    mm.build_keyboard(changed)
    query.data = old_button.callback_data
    with patch.object(mm, "get_catalog", lambda: changed):
        run(mm.model_choice_callback(SimpleNamespace(callback_query=query), ctx))
    check("old menu button selects its own model",
          prov.get_current_model() == old_model)
    answers.clear()
    query.data = "swm:3"  # index buttons sent before this change
    run(mm.model_choice_callback(SimpleNamespace(callback_query=query), ctx))
    check("unknown button: one 'expired' alert, choice unchanged",
          len(answers) == 1 and "expired" in answers[0][0][0]
          and answers[0][1].get("show_alert") is True
          and prov.get_current_model() == old_model)
    picker = mm.selectable_models({**catalog, "openrouter": ["openrouter/x/y:free"]})
    check("picker hides models without credentials",
          "openrouter/x/y:free" not in picker and len(picker - {old_model}) >= 2)

    query.data = "mdl:reset"
    run(mm.model_tools_callback(SimpleNamespace(callback_query=query), ctx))
    check("Reset clears health", not HEALTH.dead and not HEALTH.cooldown_until)

    async def fake_probe(models, timeout=25):
        return [{"model": m, "ok": i == 0, "secs": 0.4, "kind": "" if i == 0 else "rate_limit"}
                for i, m in enumerate(models)]

    query.data = "mdl:test"
    with patch.object(mm, "probe_models", fake_probe):
        run(mm.model_tools_callback(SimpleNamespace(callback_query=query), ctx))
    check("Test chain reports per-model result", "Chain test" in edits[-1] and "[rate_limit]" in edits[-1])
    prov.set_current_model("gemini/gemini-4-hydrogen")

    import bot
    src = Path(bot.__file__).read_text(encoding="utf-8")
    check("handlers registered for swm:auto and mdl:*",
          'pattern=r"^swm:(auto|[0-9a-f]+)$"' in src and 'pattern=r"^mdl:(test|reset)$"' in src)


def main():
    test_classify()
    test_health()
    test_registry()
    test_free_pool()
    test_chat()
    test_paid_guard()
    test_thinking_and_vision()
    test_book_summarizer()
    test_book_resume()
    test_book_pipeline_fixes()
    test_model_menu()
    test_reset_and_catalog_races()
    test_interactive_wait()
    print(f"\n{sum(1 for _, ok in results if ok)}/{len(results)} checks passed")
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
