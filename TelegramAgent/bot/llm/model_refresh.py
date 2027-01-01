"""Daily model catalog refresh, snapshot diffing, and change notifications.

Pure functions for building/diffing snapshots and formatting one plain-text
notification when relevant changes occur:
  - new or removed ``gemini/`` text models (new ones absent from the registry
    are flagged ``unclassified: add to data/models.yaml``)
  - first-choice model missing from its provider catalog, or its probe failing
  - set of usable providers changed

OpenRouter catalog churn is ignored. Providers whose listing failed (absent
from the current catalog) are never treated as having all models removed.
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set

logger = logging.getLogger(__name__)

# Probe failures that say nothing about the model itself (busy free tier, blip).
_INCONCLUSIVE = ("rate_limit", "transient")

_GEMINI_NON_TEXT = ("image", "tts", "audio", "live", "embedding", "vision", "robotics", "computer-use")


def is_gemini_text_model(model: str) -> bool:
    if not model.startswith("gemini/"):
        return False
    low = model.lower()
    return not any(tok in low for tok in _GEMINI_NON_TEXT)


def build_snapshot(
    catalog: Dict[str, List[str]],
    usable_providers: Iterable[str],
    first_choice: str,
    first_choice_missing: bool,
    first_choice_ok: Optional[bool],
    first_choice_error: str = "",
) -> Dict[str, Any]:
    """Build a serialisable snapshot of the current model environment."""
    gemini_text = sorted(m for m in catalog.get("gemini", []) if is_gemini_text_model(m))
    return {
        "gemini_text": gemini_text,
        "has_gemini": "gemini" in catalog,
        "usable_providers": sorted(set(usable_providers)),
        "first_choice": first_choice,
        "first_choice_missing": first_choice_missing,
        "first_choice_ok": first_choice_ok,
        "first_choice_error": first_choice_error,
    }


def diff_snapshots(
    prev: Optional[Dict[str, Any]],
    curr: Dict[str, Any],
    registry_models: Iterable[str],
) -> Dict[str, Any]:
    """Compute relevant differences between ``prev`` and ``curr`` snapshots."""
    reg_set: Set[str] = set(registry_models)
    is_first_run = prev is None

    new_gemini: List[str] = []
    removed_gemini: List[str] = []
    providers_added: List[str] = []
    providers_removed: List[str] = []

    if not is_first_run:
        # Only diff Gemini models when BOTH snapshots have a Gemini listing;
        # a failed Gemini listing (absent from catalog) must not look like removal.
        if prev.get("has_gemini") and curr.get("has_gemini"):
            prev_g = set(prev.get("gemini_text", []))
            curr_g = set(curr.get("gemini_text", []))
            new_gemini = sorted(curr_g - prev_g)
            removed_gemini = sorted(prev_g - curr_g)

        prev_p = set(prev.get("usable_providers", []))
        curr_p = set(curr.get("usable_providers", []))
        providers_added = sorted(curr_p - prev_p)
        providers_removed = sorted(prev_p - curr_p)

    unclassified = [m for m in new_gemini if m not in reg_set]

    fc = curr.get("first_choice", "")
    fc_missing = bool(curr.get("first_choice_missing"))
    fc_failed = curr.get("first_choice_ok") is False
    # Report a problem once, not every day: silent while the same model keeps
    # having the same problem. On the first run any problem is reported.
    if prev and prev.get("first_choice") == fc:
        fc_missing = fc_missing and not prev.get("first_choice_missing")
        fc_failed = fc_failed and prev.get("first_choice_ok") is not False

    relevant = bool(
        fc_missing
        or fc_failed
        or new_gemini
        or removed_gemini
        or providers_added
        or providers_removed
    )

    return {
        "is_first_run": is_first_run,
        "relevant": relevant,
        "new_gemini": new_gemini,
        "unclassified_gemini": unclassified,
        "removed_gemini": removed_gemini,
        "providers_added": providers_added,
        "providers_removed": providers_removed,
        "first_choice": fc,
        "first_choice_missing": fc_missing,
        "first_choice_failed": fc_failed,
        "first_choice_error": curr.get("first_choice_error", ""),
    }


def build_refresh_message(diff: Dict[str, Any]) -> Optional[str]:
    """Format one plain-text Telegram message from ``diff``, or None if silent."""
    if not diff.get("relevant"):
        return None

    lines = ["🔄 Daily model check:"]
    fc = diff.get("first_choice", "")
    if diff.get("first_choice_missing"):
        lines.append(f"⚠️ First choice missing from catalog: {fc}")
    elif diff.get("first_choice_failed"):
        err = diff.get("first_choice_error") or "probe failed"
        lines.append(f"⚠️ First choice probe failed: {fc} ({err})")

    unclassified = set(diff.get("unclassified_gemini", []))
    for m in diff.get("new_gemini", []):
        if m in unclassified:
            lines.append(f"➕ New Gemini model: {m} (unclassified: add to data/models.yaml)")
        else:
            lines.append(f"➕ New Gemini model: {m}")
    for m in diff.get("removed_gemini", []):
        lines.append(f"➖ Removed Gemini model: {m}")

    if diff.get("providers_added"):
        lines.append("✅ Providers now usable: " + ", ".join(diff["providers_added"]))
    if diff.get("providers_removed"):
        lines.append("❌ Providers no longer usable: " + ", ".join(diff["providers_removed"]))

    return "\n".join(lines)


async def run_model_refresh(
    *,
    refresh_catalog: Callable[[], Awaitable[Dict[str, List[str]]]],
    probe: Callable[[List[str]], Awaitable[List[Dict[str, Any]]]],
    get_current: Callable[[], str],
    get_candidates: Callable[[], List[str]],
    get_usable_providers: Callable[[], List[str]],
    provider_of: Callable[[str], str],
    load_snapshot: Callable[[], Optional[Dict[str, Any]]],
    save_snapshot: Callable[[Dict[str, Any]], None],
    notify: Callable[[str], Awaitable[None]],
    registry_models: Callable[[], List[str]],
    auto_model: str = "auto",
) -> Optional[str]:
    """Run one daily refresh cycle. Never raises."""
    try:
        catalog = await refresh_catalog()
        candidates = get_candidates()
        first_choice = get_current()

        probe_targets: List[str] = []
        if first_choice and first_choice != auto_model:
            probe_targets.append(first_choice)
        for m in candidates:
            if m not in probe_targets:
                probe_targets.append(m)
            if len(probe_targets) >= 4:
                break

        probe_results = await probe(probe_targets) if probe_targets else []
        by_model = {r["model"]: r for r in probe_results if "model" in r}

        fc_missing = False
        fc_ok: Optional[bool] = None
        fc_err = ""
        if first_choice and first_choice != auto_model:
            fc_prov = provider_of(first_choice)
            if fc_prov in catalog and first_choice not in catalog[fc_prov]:
                fc_missing = True
            res = by_model.get(first_choice)
            if res is not None and (res.get("ok") or res.get("kind") not in _INCONCLUSIVE):
                fc_ok = bool(res.get("ok"))
                fc_err = str(res.get("kind") or "")

        usable = get_usable_providers()
        curr = build_snapshot(
            catalog=catalog,
            usable_providers=usable,
            first_choice=first_choice,
            first_choice_missing=fc_missing,
            first_choice_ok=fc_ok,
            first_choice_error=fc_err,
        )
        prev = load_snapshot()
        if prev:
            # Carry over what today's run could not determine, so a failed
            # listing or a busy model doesn't hide a later change.
            if not curr["has_gemini"] and prev.get("has_gemini"):
                curr["gemini_text"], curr["has_gemini"] = prev.get("gemini_text", []), True
            if fc_ok is None and prev.get("first_choice") == first_choice:
                curr["first_choice_ok"] = prev.get("first_choice_ok")
        diff = diff_snapshots(prev, curr, registry_models())
        save_snapshot(curr)

        msg = build_refresh_message(diff)
        if msg:
            await notify(msg)
        return msg
    except Exception as e:
        logger.warning("Daily model refresh failed: %s", e, exc_info=True)
        return None
