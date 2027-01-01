"""Free-model pool: which zero-cost models to fall back to, and in what order.

Sources, merged and de-duplicated:
  1. LLM_FREE_MODELS (env, comma-separated) — explicit order, always first
  2. curated defaults from the YAML registry — dropped when the live catalog
     for that provider is known and no longer lists them
  3. the live catalog (/models discovery): every Groq chat model (free tier),
     OpenRouter ``:free`` models, Gemini models listed in registry ``free``,
     Z.AI *flash*, Ollama

Ranking: provider reliability + capability within each provider, then
round-robin interleaving across providers so every available provider gets at
least one entry within ``limit`` before any provider takes remaining slots.
Pure functions — no provider imports.
"""
from __future__ import annotations

import os
from typing import Dict, Iterable, List, Optional

from llm.model_registry import (
    context_for,
    free_models,
    is_listed_free,
    is_listed_paid,
)

AUTO_MODEL = "auto"  # /models "🆓 Auto": free pool first, no fixed primary

# Higher = tried first. Groq/Z.AI: fast + generous free tiers; OpenRouter
# :free is capped per day without credits; local Ollama is slow on CPU.
PROVIDER_PRIORITY = {"groq": 40, "zai": 35, "gemini": 30, "openrouter": 20, "ollama": 10}

# Openrouter lists dozens of :free models; trying them all would make one
# failed request take minutes. Keep the largest-context few.
OPENROUTER_FREE_MAX = 4

_GROQ_NON_CHAT = ("whisper", "guard", "tts", "playai", "orpheus", "distil", "compound", "allam")

_QUALITY_HINTS = (
    ("235b", 13), ("120b", 12), ("405b", 12), ("70b", 10), ("72b", 10),
    ("glm-4.5", 9), ("flash", 8), ("32b", 7), ("27b", 6), ("20b", 5),
    ("8b", 3), ("mini", 2), ("lite", -2), ("1b", -4), ("3b", -3),
)


def provider_of(model: str) -> str:
    prefix = model.split("/", 1)[0] if "/" in model else model
    return "zai" if prefix == "zhipu" else prefix


def is_free(model: str) -> bool:
    """True for models served on a zero-cost tier.

    An explicit ``paid`` registry entry always wins. Gemini models are free
    only when explicitly listed in the registry ``free`` section.
    """
    if is_listed_paid(model):
        return False
    p = provider_of(model)
    if p == "gemini":
        return is_listed_free(model)
    low = model.lower()
    if p in ("groq", "ollama"):
        return not any(x in low for x in _GROQ_NON_CHAT)
    if p == "openrouter":
        return low.endswith(":free")
    if p == "zai":
        return "flash" in low
    return is_listed_free(model)


def quality(model: str) -> int:
    low = model.lower()
    return sum(w for hint, w in _QUALITY_HINTS if hint in low)


def _env_list(name: str) -> List[str]:
    return [m.strip() for m in os.getenv(name, "").split(",") if m.strip()]


def free_pool(catalog: Dict[str, List[str]], info: Dict[str, dict],
              limit: Optional[int] = None) -> List[str]:
    """Ordered free models. ``catalog``: {provider: [models]}, ``info``: {model: {"ctx": int}}."""
    if limit is None:
        try:
            limit = int(os.getenv("LLM_FREE_POOL_MAX", "10"))
        except ValueError:
            limit = 10

    explicit = _env_list("LLM_FREE_MODELS")
    reg_free = free_models()
    reg_order = {m: i for i, m in enumerate(reg_free)}

    curated = [
        m for m in reg_free
        if provider_of(m) not in catalog or m in catalog[provider_of(m)]
    ]
    live: List[str] = []
    for provider, models in catalog.items():
        free = [m for m in models if is_free(m)]
        if provider == "openrouter":
            free.sort(key=lambda m: -(info.get(m, {}).get("ctx") or 0))
            free = free[:OPENROUTER_FREE_MAX]
        live.extend(free)

    by_provider: Dict[str, List[str]] = {}
    for m in _dedup(curated + live):
        by_provider.setdefault(provider_of(m), []).append(m)

    for prov, models in by_provider.items():
        if prov == "gemini":
            models.sort(key=lambda m: (reg_order.get(m, 10_000), m))
        else:
            models.sort(key=lambda m: (-quality(m), -(context_of(m, info) or 0), m))

    ordered_providers = sorted(
        by_provider,
        key=lambda p: (-PROVIDER_PRIORITY.get(p, 0), p),
    )

    interleaved: List[str] = []
    idx = 0
    while True:
        added = False
        for prov in ordered_providers:
            models = by_provider[prov]
            if idx < len(models):
                interleaved.append(models[idx])
                added = True
        if not added:
            break
        idx += 1

    return _dedup(explicit + interleaved)[:limit]


def context_of(model: str, info: Dict[str, dict]) -> Optional[int]:
    ctx = info.get(model, {}).get("ctx")
    return int(ctx) if ctx else context_for(model)


def _dedup(items: Iterable[str]) -> List[str]:
    seen, out = set(), []
    for m in items:
        if m not in seen:
            seen.add(m)
            out.append(m)
    return out
