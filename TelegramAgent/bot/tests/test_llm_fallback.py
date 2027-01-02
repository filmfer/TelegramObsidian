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

    from parsers.book_parser import split_into_chunks
    chunks_zero = split_into_chunks("a" * 2500, max_chars=0)
    check("split_into_chunks(max_chars=0) terminates safely", len(chunks_zero) >= 1)
    chunks_tiny = split_into_chunks("a" * 50, max_chars=1)
    check("split_into_chunks(max_chars=1) advances and terminates", len(chunks_tiny) == 50)

    from storage.book_progress import clear_progress, load_progress, progress_key, save_progress
    key = progress_key("", "Book", 123)
    save_progress(key, {1: "a", 3: "c"})
    check("checkpoint round-trip", load_progress(key) == {1: "a", 3: "c"})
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


# ------------------------------------------------------------ /models UI ---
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
    markup, count = mm.build_keyboard(ctx, catalog)
    rows = markup.inline_keyboard
    check("keyboard: Auto + Test/Reset rows first",
          rows[0][0].callback_data == "swm:auto"
          and [b.callback_data for b in rows[1]] == ["mdl:test", "mdl:reset"])
    check("keyboard: current model listed first with ✅", rows[2][0].text.startswith("✅ gemini/gemini-4-hydrogen"))
    check("keyboard: callback data ≤ 64 bytes", all(len(b.callback_data) <= 64 for r in rows for b in r))

    edits = []

    async def answer(*_a, **_k):
        return None

    async def edit(text, **_k):
        edits.append(text)

    query = SimpleNamespace(data="swm:auto", answer=answer, edit_message_text=edit)
    run(mm.model_choice_callback(SimpleNamespace(callback_query=query), ctx))
    check("tap Auto sets 'auto' mode", prov.get_current_model() == "auto" and "Auto" in edits[-1])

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
          'pattern=r"^swm:(\\d+|auto)$"' in src and 'pattern=r"^mdl:(test|reset)$"' in src)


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
    test_model_menu()
    print(f"\n{sum(1 for _, ok in results if ok)}/{len(results)} checks passed")
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
