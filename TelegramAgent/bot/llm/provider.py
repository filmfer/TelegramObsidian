"""Multi-provider LLM layer.

Features:
  - Unified completion through litellm with a size- and health-aware
    fallback chain: chosen model → LLM_FALLBACKS → free-model pool
  - Error classification (llm/errors.py) + per-model health (llm/health.py):
    cool-downs, dead models, rejected keys, learned request-size ceilings
  - Waits out short rate limits when the caller allows it (max_wait)
  - Dynamic model discovery (Gemini / Groq / OpenRouter / Ollama) with
    context sizes, refreshed lazily every 24h
  - Persistent runtime config (chosen model, cached catalog) in config.json
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from llm.errors import ClassifiedError, ErrorKind, classify_error, estimate_tokens
from llm.free_pool import AUTO_MODEL, context_of, free_pool, is_free
from llm.health import HEALTH
from llm.model_registry import free_models, is_vision

logger = logging.getLogger(__name__)

# Runtime config lives in <bot dir>/data/ — the `agent-data` Docker volume —
# so the chosen model survives `docker compose up --build`. The old default
# (cwd/config.json = /app, the image layer) was wiped on every rebuild.
_BOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.getenv("AGENT_CONFIG_PATH", str(_BOT_DIR / "data" / "config.json")))
_LEGACY_CONFIG_PATH = _BOT_DIR / "config.json"  # read-only fallback for one-time migration

# LLM_MODEL: a litellm model id, or "auto" (free pool first, see llm/free_pool.py).
DEFAULT_MODEL = os.getenv("LLM_MODEL", "gemini/gemini-4-hydrogen")
# LLM_FALLBACKS: models you explicitly want tried right after LLM_MODEL (e.g. a
# paid model). The free pool is appended automatically — no need to list it.
DEFAULT_FALLBACKS = [
    m.strip() for m in os.getenv("LLM_FALLBACKS", "").split(",") if m.strip()
]

# Name fragments that usually indicate cheaper/free-tier models
_FREE_HINTS = ("flash", "mini", "small", "free", "nitro", "8b")

CATALOG_TTL_SECONDS = 24 * 3600
_MIN_OUTPUT_TOKENS = 256
_SAFETY_TOKENS = 64  # slack between estimated and real token counts
THINKING_HEADROOM = 8192
THINKING_MAX_OUTPUT_TOKENS = 65536
_paid_skip_logged: set = set()


class AllProvidersFailedError(Exception):
    """Raised when every model in the fallback chain failed.

    ``too_large`` is True when request size was (part of) the reason — the
    caller can split the input and retry; resending the same size can't work.
    """

    def __init__(self, message: str, attempts: Optional[List[Dict[str, str]]] = None,
                 too_large: bool = False):
        super().__init__(message)
        self.attempts = attempts or []
        self.too_large = too_large


class ProviderRateLimitError(Exception):
    """Raised when every candidate is rate-limited / out of quota (or cooling down)."""
    def __init__(self, message: str, provider: str = "Unknown",
                 retry_in: Optional[float] = None):
        super().__init__(message)
        self.provider = provider
        self.retry_in = retry_in


# ---------------------------------------------------------------- config ---

def _load_config() -> Dict[str, Any]:
    # Fall back to the legacy location once; the next _save_config writes the new path.
    path = CONFIG_PATH if CONFIG_PATH.exists() or not _LEGACY_CONFIG_PATH.exists() else _LEGACY_CONFIG_PATH
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning("Could not read config %s: %s — using defaults", path, e)
        return {}


def _save_config(cfg: Dict[str, Any]) -> bool:
    """Write atomically, so a full disk can't truncate the file. True on success."""
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
        return True
    except Exception as e:
        logger.error(f"Could not persist config: {e}")
        return False


def get_current_model() -> str:
    cfg = _load_config()
    return cfg.get("llm", {}).get("current_model") or DEFAULT_MODEL


def get_fallbacks(current: Optional[str] = None) -> List[str]:
    cur = current or get_current_model()
    return [m for m in DEFAULT_FALLBACKS if m != cur]


def set_current_model(model: str) -> None:
    cfg = _load_config()
    cfg.setdefault("llm", {})["current_model"] = model
    cfg["llm"]["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_config(cfg)
    logger.info(f"Current LLM model set to: {model}")


def get_detail_level(chat_id: int) -> Optional[str]:
    return _load_config().get("detail_levels", {}).get(str(chat_id))


def set_detail_level(chat_id: int, level: str) -> bool:
    cfg = _load_config()
    cfg.setdefault("detail_levels", {})[str(chat_id)] = level
    return _save_config(cfg)


def get_catalog() -> Dict[str, List[str]]:
    return _load_config().get("models_catalog", {})


def get_refresh_snapshot() -> Optional[Dict[str, Any]]:
    snap = _load_config().get("model_refresh_snapshot")
    return snap if isinstance(snap, dict) else None


def set_refresh_snapshot(snapshot: Dict[str, Any]) -> None:
    cfg = _load_config()
    cfg["model_refresh_snapshot"] = snapshot
    _save_config(cfg)


def paid_daily_limit() -> int:
    try:
        return max(0, int(os.getenv("LLM_PAID_DAILY_LIMIT", "0")))
    except ValueError:
        return 0


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def get_paid_usage_today() -> Tuple[int, int]:
    """Return ``(used_today, daily_limit)`` for automatic paid fallbacks."""
    today = _utc_today()
    usage = _load_config().get("paid_usage") or {}
    used = int(usage.get("count", 0)) if usage.get("date") == today else 0
    return used, paid_daily_limit()


def _count_paid_call() -> bool:
    """Record one automatic paid call. False (don't call) if it can't be saved."""
    today = _utc_today()
    cfg = _load_config()
    usage = cfg.get("paid_usage") or {}
    count = (int(usage.get("count", 0)) if usage.get("date") == today else 0) + 1
    cfg["paid_usage"] = {"date": today, "count": count}
    return _save_config(cfg)


def _is_paid_fallback(model: str, first_choice: str) -> bool:
    """True when ``model`` is non-free and used as an automatic fallback."""
    if is_free(model):
        return False
    return first_choice == AUTO_MODEL or model != first_choice


def _paid_fallback_allowed(model: str, first_choice: str) -> bool:
    """Check whether an automatic paid fallback is within the UTC daily limit."""
    if not _is_paid_fallback(model, first_choice):
        return True
    used, limit = get_paid_usage_today()
    if used < limit:
        return True
    key = (_utc_today(), model)
    if key not in _paid_skip_logged:
        _paid_skip_logged.add(key)
        logger.info(
            "Skipping automatic paid fallback '%s' (daily limit %d/%d reached)",
            model, used, limit,
        )
    return False


# ------------------------------------------------------------ discovery ----

def _provider_ready(prefix: str) -> bool:
    """Whether we have credentials for a given provider prefix."""
    keys = {
        "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "groq": ("GROQ_API_KEY",),
        "openrouter": ("OPENROUTER_API_KEY",),
                "zai": ("ZHIPU_API_KEY", "ZAI_API_KEY"),
        "ollama": ("OLLAMA_HOST",),
    }
    return any(os.getenv(k) for k in keys.get(prefix, []))


def _provider_from_model(model: str) -> str:
    """Extract the provider prefix from a litellm model id.

    Normalises legacy aliases so litellm 1.83+ recognises them::
        zhipu/...   -> zai/...     (Zhipu / Z.AI rebrand)
    """
    prefix = model.split("/")[0].split(":")[0] if "/" in model else model
    if prefix == "zhipu":
        return "zai"
    return prefix


def _litellm_model_id(model: str) -> str:
    """Model id as litellm accepts it: legacy ``zhipu/`` becomes ``zai/``.

    Without this, a ``zhipu/...`` entry in LLM_MODEL/LLM_FALLBACKS passes the
    credential check (via _provider_from_model) but litellm rejects it with
    "LLM Provider NOT provided", wasting minutes before the fallback runs.
    """
    if model.startswith("zhipu/"):
        return "zai/" + model[len("zhipu/"):]
    return model


def _list_gemini_sync() -> Tuple[List[str], Dict[str, dict]]:
    """Blocking google-genai listing — run via asyncio.to_thread."""
    from google import genai

    client = genai.Client(api_key=os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
    names, info = [], {}
    for m in client.models.list():
        actions = getattr(m, "supported_actions", None) or ["generateContent"]
        if "generateContent" not in actions:
            continue
        name = "gemini/" + m.name.replace("models/", "", 1)
        names.append(name)
        ctx = getattr(m, "input_token_limit", None)
        if ctx:
            info[name] = {"ctx": int(ctx)}
    return sorted(set(names)), info


_catalog_lock = asyncio.Lock()


async def list_available_models() -> Dict[str, List[str]]:
    """Refresh the catalog, one refresh at a time so an older result never wins."""
    async with _catalog_lock:
        return await _fetch_catalog()


async def _fetch_catalog() -> Dict[str, List[str]]:
    """
    Query every configured provider for its live model catalog.
    Returns {provider_prefix: ["provider/model", ...]} and caches it together
    with per-model context sizes ({model: {"ctx": tokens}}) in config.json.
    Providers without credentials or unreachable are omitted.
    """
    catalog: Dict[str, List[str]] = {}
    info: Dict[str, dict] = {}

    # --- Google Gemini --- (sync SDK: keep it off the event loop)
    if _provider_ready("gemini"):
        try:
            names, ginfo = await asyncio.wait_for(asyncio.to_thread(_list_gemini_sync), 20)
            catalog["gemini"] = names
            info.update(ginfo)
        except Exception as e:
            logger.warning(f"Gemini model listing failed: {e}")

    # --- Groq --- (every chat model is on the free tier)
    if _provider_ready("groq"):
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(
                    "https://api.groq.com/openai/v1/models",
                    headers={"Authorization": f"Bearer {os.getenv('GROQ_API_KEY')}"},
                )
                r.raise_for_status()
                models = []
                for m in r.json().get("data", []):
                    name = f"groq/{m['id']}"
                    if not is_free(name) or m.get("active") is False:
                        continue  # whisper/guard/tts are not chat models
                    models.append(name)
                    if m.get("context_window"):
                        info[name] = {"ctx": int(m["context_window"])}
                catalog["groq"] = sorted(models)
        except Exception as e:
            logger.warning(f"Groq model listing failed: {e}")

    # --- OpenRouter (free models only) ---
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            headers = {}
            if os.getenv("OPENROUTER_API_KEY"):
                headers["Authorization"] = f"Bearer {os.getenv('OPENROUTER_API_KEY')}"
            r = await client.get("https://openrouter.ai/api/v1/models", headers=headers)
            r.raise_for_status()
            free = []
            for m in r.json().get("data", []):
                mid = m.get("id", "")
                if not mid.endswith(":free"):
                    continue
                name = f"openrouter/{mid}"
                free.append(name)
                if m.get("context_length"):
                    info[name] = {"ctx": int(m["context_length"])}
            if free:
                catalog["openrouter"] = sorted(free)
    except Exception as e:
        logger.debug(f"OpenRouter model listing skipped: {e}")

    # --- Local Ollama ---
    ollama_host = os.getenv("OLLAMA_HOST")
    if ollama_host:
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                r = await client.get(f"{ollama_host.rstrip('/')}/api/tags")
                r.raise_for_status()
                catalog["ollama"] = sorted(
                    f"ollama/{m['name']}" for m in r.json().get("models", [])
                )
        except Exception:
            logger.debug("Ollama not reachable — skipped.")

    _set_catalog(catalog, info)
    total = sum(len(v) for v in catalog.values())
    logger.info(f"Model catalog refreshed: {total} models across {len(catalog)} providers")
    return catalog


# ------------------------------------------------------------- selection ---

def _free_score(name: str) -> int:
    low = name.lower()
    score = sum(2 for h in _FREE_HINTS if h in low)
    if ":free" in low:
        score += 3
    return score


def pick_replacement(catalog: Dict[str, List[str]], dead_model: str) -> Optional[str]:
    """Choose best available replacement, preferring same provider + free tier."""
    provider = dead_model.split("/", 1)[0]
    pools: List[List[str]] = []
    if provider in catalog:
        pools.append(catalog[provider])
    pools.append([m for lst in catalog.values() for m in lst])

    for pool in pools:
        usable = [m for m in pool if m != dead_model]
        if usable:
            return max(usable, key=_free_score)
    return None


async def validate_and_autoswitch() -> Optional[str]:
    """
    Refresh catalog; if the current model disappeared, report and suggest
    a replacement without overwriting the user's chosen model.
    """
    catalog = await list_available_models()
    if not catalog:
        return None
    flat = [m for lst in catalog.values() for m in lst]
    current = get_current_model()

    # "auto" has no fixed model; providers without a listing API (zai) can't be checked.
    if current == AUTO_MODEL or current in flat or _provider_from_model(current) not in catalog:
        return None

    replacement = pick_replacement(catalog, current)
    if not replacement:
        logger.warning("Current model unavailable and no replacement found.")
        return (
            f"🚨 Current model *{current}* is unavailable and no alternative "
            f"was found among your providers."
        )

    free_tag = " (free tier)" if _free_score(replacement) > 0 else ""
    return (
        f"⚠️ Model *{current}* is no longer available in the catalog.\n"
        f"💡 Suggested replacement: *{replacement}*{free_tag}.\n"
        f"Your current choice was kept; use /models to switch."
    )


# ------------------------------------------------------------ completion ---

def candidate_models() -> List[str]:
    """Ordered candidates before health/size filtering.

    Fixed model:  chosen model → LLM_FALLBACKS → free pool.
    Auto mode:    free pool → LLM_FALLBACKS (paid models only as last resort).
    """
    current = get_current_model()
    pool = free_pool(get_catalog(), get_models_info())
    fallbacks = [m for m in DEFAULT_FALLBACKS if m != current]
    ordered = pool + fallbacks if current == AUTO_MODEL else [current] + fallbacks + pool
    seen, out = set(), []
    for m in ordered:
        if m not in seen and m != AUTO_MODEL:
            seen.add(m)
            out.append(m)
    ready = [m for m in out if _provider_ready(_provider_from_model(m))]
    return ready or out  # provider-agnostic configs (custom base_url) stay usable


def probe_candidates() -> List[str]:
    """Candidates safe to probe automatically: never a paid fallback."""
    first_choice = get_current_model()
    return [m for m in candidate_models()
            if not _is_paid_fallback(m, first_choice)
            and HEALTH.usable(m, _provider_from_model(m))]


def usable_providers() -> List[str]:
    """Providers with a key that has not been rejected."""
    return [p for p in ("gemini", "groq", "zai", "openrouter", "ollama")
            if _provider_ready(p) and p not in HEALTH.auth_failed]


def _request_limit(model: str) -> Optional[int]:
    """Max request tokens (input + output) for a model: learned ceiling ∧ context."""
    limits = [x for x in (HEALTH.max_request(model), context_of(model, get_models_info())) if x]
    return min(limits) if limits else None


def _is_thinking_model(model: str) -> bool:
    """True for Gemini 3/4 models: their output cap also covers thinking tokens."""
    if _provider_from_model(model) != "gemini":
        return False
    name = model.split("/", 1)[-1].lower()
    return name.startswith(("gemini-3", "gemini-4")) or name == "gemini-helium"


def _fit_max_tokens(model: str, input_tokens: int, max_tokens: int) -> Optional[int]:
    """Output budget that fits the model's limit, or None if the input can't fit."""
    limit = _request_limit(model)
    if limit is None:
        return max_tokens
    headroom = THINKING_HEADROOM if _is_thinking_model(model) else 0
    room = limit - input_tokens - _SAFETY_TOKENS - headroom
    floor = min(max_tokens, max(_MIN_OUTPUT_TOKENS, max_tokens // 3))
    return min(max_tokens, room) if room >= floor else None


def plan_chain(input_tokens: int, max_tokens: int) -> Dict[str, Any]:
    """Split candidates into ready / cooling / blocked-by-size for one request."""
    first_choice = get_current_model()
    ready: List[Tuple[str, int]] = []
    cooling: Dict[str, float] = {}
    size_blocked: List[str] = []
    for m in candidate_models():
        if not HEALTH.usable(m, _provider_from_model(m)):
            continue
        if not _paid_fallback_allowed(m, first_choice):
            continue
        fitted = _fit_max_tokens(m, input_tokens, max_tokens)
        if fitted is None:
            size_blocked.append(m)
            continue
        left = HEALTH.cooldown_left(m)
        if left > 0:
            cooling[m] = left
        else:
            ready.append((m, fitted))
    return {"ready": ready, "cooling": cooling, "size_blocked": size_blocked}


async def _maybe_refresh_catalog() -> None:
    """Refresh the model catalog at most every CATALOG_TTL_SECONDS (never raises)."""
    last = _load_config().get("last_model_check")
    try:
        if last:
            dt = datetime.fromisoformat(last)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - dt).total_seconds()
        else:
            age = None
    except ValueError:
        age = None
    if age is not None and age < CATALOG_TTL_SECONDS:
        return
    if _catalog_lock.locked():
        return  # another request is refreshing; use the cached catalog meanwhile
    try:
        await asyncio.wait_for(list_available_models(), 45)
    except Exception as e:  # discovery is best-effort; the chain works without it
        logger.warning("Model catalog refresh failed: %s", e)


async def chat(system_prompt: str, user_content: str, max_tokens: int = 8192,
               *, max_wait: float = 0.0, timeout: float | None = None) -> tuple:
    """
    Run a completion over the fallback chain (see candidate_models()).

    - Each failure is classified (llm/errors.py) and remembered (llm/health.py):
      cooling-down, dead and size-blocked models are skipped on later calls.
    - max_tokens is shrunk per model to fit its known request limit, so a
      Groq free-tier model (≈6–12k tokens/min) still gets a turn.
    - TRANSIENT errors get one immediate retry on the same model (except
      timeouts: a model that timed out is skipped, not retried).
    - max_wait > 0: if every candidate is cooling down, sleep until the first
      one recovers (bounded by max_wait) instead of failing — long jobs like
      /book use this to ride out per-minute rate limits.
    - The user's chosen model is never overwritten by a fallback.

    Raises ProviderRateLimitError when only rate limits/quotas stand in the
    way, otherwise AllProvidersFailedError (``too_large`` set when request
    size was a factor). Returns (text, {"model", "usage", "fallback"}).
    """
    await _maybe_refresh_catalog()
    input_tokens = estimate_tokens(system_prompt) + estimate_tokens(user_content)
    deadline = time.monotonic() + max(0.0, max_wait)
    first_choice = get_current_model()
    attempts: List[Dict[str, str]] = []
    too_large = False

    while True:
        plan = plan_chain(input_tokens, max_tokens)
        too_large = too_large or bool(plan["size_blocked"])
        for model, fitted in plan["ready"]:
            if not _paid_fallback_allowed(model, first_choice):
                continue
            provider = _provider_from_model(model)
            headroom = THINKING_HEADROOM if _is_thinking_model(model) else 0
            for attempt in (1, 2):
                if not _paid_fallback_allowed(model, first_choice):
                    break  # the retry would exceed the daily limit
                if _is_paid_fallback(model, first_choice) and not _count_paid_call():
                    break  # uncounted paid calls would defeat the limit
                generation = HEALTH.generation
                try:
                    resp, usage_dict = await litellm_acompletion(
                        model=model, system=system_prompt, user=user_content,
                        max_tokens=fitted, timeout=timeout,
                    )
                    if not resp:
                        raise _EmptyResponse("empty response")
                except Exception as e:
                    err = ClassifiedError(ErrorKind.EMPTY, message="empty response") \
                        if isinstance(e, _EmptyResponse) else classify_error(e)
                    if err.kind is ErrorKind.TRANSIENT and attempt == 1 and not err.timeout:
                        await asyncio.sleep(2)
                        continue  # one quick retry on the same model
                    HEALTH.record_failure(model, provider, err, input_tokens + fitted + headroom,
                                          generation)
                    too_large = too_large or err.kind is ErrorKind.TOO_LARGE
                    attempts.append({"model": model, "kind": err.kind.value, "error": err.message[:200]})
                    log = logger.error if err.kind in (ErrorKind.AUTH, ErrorKind.UNKNOWN) else logger.warning
                    log("LLM '%s' failed [%s]: %s", model, err.kind.value, err.message[:200])
                    break
                HEALTH.record_success(model)
                if model != first_choice:
                    logger.info("Fallback model '%s' answered (first choice: %s)", model, first_choice)
                return resp, {"model": model, "usage": usage_dict, "fallback": model != first_choice}

        # Nothing answered. Wait for the earliest cool-down if the caller allows it.
        cooling = plan_chain(input_tokens, max_tokens)["cooling"]
        if cooling:
            wait = min(cooling.values()) + 1
            if time.monotonic() + wait <= deadline:
                logger.info("All candidates cooling down — waiting %.0fs", wait)
                await asyncio.sleep(wait)
                continue
        break

    kinds = {a["kind"] for a in attempts}
    # Size problems win: the caller can split the input, waiting won't help.
    if not too_large and (cooling or attempts) \
            and kinds <= {ErrorKind.RATE_LIMIT.value, ErrorKind.QUOTA.value}:
        retry_in = min(cooling.values()) if cooling else None
        detail = attempts[0]["error"] if attempts else "all models are cooling down"
        raise ProviderRateLimitError(
            f"Rate limit / quota on every available model. Details: {detail}",
            provider=_provider_from_model(first_choice), retry_in=retry_in,
        )
    if not attempts:
        attempts.append({"model": "-", "kind": "none",
                         "error": "no usable model (too large, dead, or missing keys)"})
    raise AllProvidersFailedError("All LLM providers failed.", attempts, too_large=too_large)


class _EmptyResponse(Exception):
    pass


async def probe_models(models: List[str], timeout: float = 25) -> List[Dict[str, Any]]:
    """Ping models concurrently with a tiny prompt; results feed HEALTH too."""
    async def one(model: str) -> Dict[str, Any]:
        t0 = time.monotonic()
        generation = HEALTH.generation
        try:
            resp, _ = await asyncio.wait_for(
                litellm_acompletion(model=model, system="Reply with OK.", user="ping", max_tokens=5),
                timeout,
            )
            HEALTH.record_success(model)
            return {"model": model, "ok": True, "secs": time.monotonic() - t0, "kind": ""}
        except Exception as e:
            err = classify_error(e)
            HEALTH.record_failure(model, _provider_from_model(model), err, 50, generation)
            return {"model": model, "ok": False, "secs": time.monotonic() - t0, "kind": err.kind.value}

    return list(await asyncio.gather(*(one(m) for m in models)))


def _build_completion_kwargs(
    model: str,
    messages: List[Dict[str, Any]],
    max_tokens: int,
    temperature: float,
    timeout: float,
) -> Dict[str, Any]:
    """Build litellm.acompletion kwargs for both text and vision calls."""
    kwargs: Dict[str, Any] = {
        "model": _litellm_model_id(model),
        "messages": messages,
        "num_retries": 0,
        "timeout": timeout,
    }
    if _is_thinking_model(model):
        kwargs["max_tokens"] = min(max_tokens + THINKING_HEADROOM, THINKING_MAX_OUTPUT_TOKENS)
        kwargs["thinkingConfig"] = {"thinkingLevel": "low"}
    else:
        kwargs["temperature"] = temperature
        kwargs["max_tokens"] = max_tokens
    return kwargs


async def litellm_acompletion(
    model: str, system: str, user: str, max_tokens: int, timeout: float | None = None
):
    """Single litellm async completion. Imported lazily to speed startup."""
    import litellm

    if timeout is None:
        try:
            timeout = float(os.getenv("LLM_TIMEOUT_SECONDS", "60"))
        except ValueError:
            timeout = 60.0
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    kwargs = _build_completion_kwargs(
        model, messages, max_tokens=max_tokens, temperature=0.4, timeout=timeout
    )
    response = await litellm.acompletion(**kwargs)
    content = (response.choices[0].message.content or "").strip()
    usage = getattr(response, "usage", None)
    usage_dict = None
    if usage:
        usage_dict = {
            "prompt_tokens": getattr(usage, "prompt_tokens", 0),
            "completion_tokens": getattr(usage, "completion_tokens", 0),
            "total_tokens": getattr(usage, "total_tokens", 0)
        }
    return content, usage_dict


# Tried first for images: fast and reliable on the free tiers (checked 2027-01-02).
# The registry's other free vision models follow. VISION_MODEL overrides the pick.
_VISION_FIRST = ("gemini/gemini-3.5-flash-lite", "groq/qwen/qwen3.8-27b")


def vision_fallback_chain() -> List[str]:
    """Ordered vision models: VISION_MODEL override, the fast free ones, then
    the registry's other free vision models. Only providers with credentials."""
    chain: List[str] = []
    override = os.getenv("VISION_MODEL", "").strip()
    if override:
        chain.append(override)
    for model in [*_VISION_FIRST, *(m for m in free_models() if is_vision(m))]:
        if _provider_ready(_provider_from_model(model)) and model not in chain:
            chain.append(model)
    return chain or [_VISION_FIRST[0]]  # no keys: fails cleanly, caller uses OCR


def default_vision_model() -> str:
    """First vision model that would be tried."""
    return vision_fallback_chain()[0]


async def chat_vision(
    system_prompt: str,
    user_content: str,
    image_data_uris: List[str],
    max_tokens: int = 4096,
) -> Optional[tuple]:
    """Vision completion: text + one or more base64 data-URI images via litellm.

    Tries every model in ``vision_fallback_chain()`` (VISION_MODEL override →
    free Gemini vision models → other free tiers), skipping models HEALTH marks
    dead / cooling down / key-rejected, and records outcomes in HEALTH like
    chat(). The caller's active TEXT model is never touched. Returns
    ``(text, {"model": ...})`` on success, ``None`` when every candidate
    failed. Callers fall back to OCR.
    """
    import litellm

    chain = vision_fallback_chain()
    content: List[Dict[str, Any]] = [{"type": "text", "text": user_content}]
    for uri in image_data_uris:
        content.append({"type": "image_url", "image_url": {"url": uri}})

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": content},
    ]
    last_error: Optional[Exception] = None
    try:
        timeout = max(5, int(os.getenv("VISION_TIMEOUT_SECONDS", "60")))
    except ValueError:
        timeout = 60
    for model in chain:
        provider = _provider_from_model(model)
        if not HEALTH.usable(model, provider) or HEALTH.cooldown_left(model) > 0:
            continue
        generation = HEALTH.generation
        try:
            kwargs = _build_completion_kwargs(
                model, messages, max_tokens=max_tokens, temperature=0.2, timeout=timeout
            )
            response = await litellm.acompletion(**kwargs)
            text = (response.choices[0].message.content or "").strip()
            if not text:
                raise _EmptyResponse("empty response")
        except Exception as e:
            last_error = e
            err = ClassifiedError(ErrorKind.EMPTY, message="empty response") \
                if isinstance(e, _EmptyResponse) else classify_error(e)
            if err.kind is not ErrorKind.TOO_LARGE:  # image size can't be estimated → no ceiling
                HEALTH.record_failure(model, provider, err, 0, generation)
            log = logger.error if err.kind in (ErrorKind.AUTH, ErrorKind.UNKNOWN) else logger.warning
            log("Vision completion failed on '%s' [%s]: %s", model, err.kind.value, err.message[:200])
            continue
        HEALTH.record_success(model)
        logger.info("Vision extraction succeeded with '%s'", model)
        return text, {"model": model}
    logger.error("All vision models failed (%s); chain=%s", last_error, chain)
    return None

def _set_catalog(catalog: Dict[str, List[str]], info: Optional[Dict[str, dict]] = None) -> None:
    cfg = _load_config()
    cfg["models_catalog"] = catalog
    if info is not None:
        cfg["models_info"] = info
    cfg["last_model_check"] = datetime.now(timezone.utc).isoformat()
    _save_config(cfg)


def get_models_info() -> Dict[str, dict]:
    return _load_config().get("models_info", {})
