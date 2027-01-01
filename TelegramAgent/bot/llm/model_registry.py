"""YAML-backed registry of free and paid LLM models.

Reads the packaged ``config/models.yaml`` by default, or replaces it with
``data/models.yaml`` (persistent Docker volume) when present and valid.
Malformed or missing override files log a warning and fall back to the
packaged registry without crashing.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

_BOT_DIR = Path(__file__).resolve().parent.parent
PACKAGED_MODELS_PATH = _BOT_DIR / "config" / "models.yaml"
DEFAULT_OVERRIDE_PATH = _BOT_DIR / "data" / "models.yaml"

_CACHE: Optional[Dict[str, Any]] = None


def _override_path() -> Path:
    env = os.getenv("MODELS_OVERRIDE_PATH", "").strip()
    return Path(env) if env else DEFAULT_OVERRIDE_PATH


def _parse_entries(raw: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(raw, list):
        return None
    entries: List[Dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            entries.append({"id": item.strip()})
        elif isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
            entry: Dict[str, Any] = {"id": item["id"].strip()}
            if item.get("ctx") is not None:
                try:
                    entry["ctx"] = int(item["ctx"])
                except (TypeError, ValueError):
                    return None
            if item.get("vision"):
                entry["vision"] = True
            entries.append(entry)
        else:
            return None
    return entries


def _load_yaml_file(path: Path) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning("Could not read model registry %s: %s", path, e)
        return None

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        logger.warning("Malformed YAML in model registry %s: %s", path, e)
        return None

    if not isinstance(data, dict):
        logger.warning("Model registry %s must be a YAML mapping", path)
        return None

    free_raw = data.get("free", [])
    paid_raw = data.get("paid", [])
    free_entries = _parse_entries(free_raw)
    paid_entries = _parse_entries(paid_raw)
    if free_entries is None or paid_entries is None:
        logger.warning("Invalid 'free' or 'paid' list in model registry %s", path)
        return None
    if not free_entries and not paid_entries:
        logger.warning("Model registry %s has no entries", path)
        return None

    return {"free": free_entries, "paid": paid_entries}


def _build_index(parsed: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    free_ids = [e["id"] for e in parsed["free"]]
    paid_ids = [e["id"] for e in parsed["paid"]]
    meta: Dict[str, Dict[str, Any]] = {}
    for e in parsed["free"] + parsed["paid"]:
        meta[e["id"]] = e
    return {
        "free": free_ids,
        "paid": paid_ids,
        "free_set": frozenset(free_ids),
        "paid_set": frozenset(paid_ids),
        "meta": meta,
    }


def load_registry(
    override_path: Optional[Path] = None,
    packaged_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Load the model registry, preferring a valid override file."""
    global _CACHE
    ov_path = Path(override_path) if override_path is not None else _override_path()
    pkg_path = Path(packaged_path) if packaged_path is not None else PACKAGED_MODELS_PATH

    if ov_path.exists():
        parsed = _load_yaml_file(ov_path)
        if parsed is not None:
            _CACHE = _build_index(parsed)
            return _CACHE
        logger.warning("Falling back to packaged model registry: %s", pkg_path)
    elif override_path is not None:
        logger.warning("Override model registry %s missing — using packaged %s", ov_path, pkg_path)

    parsed = _load_yaml_file(pkg_path)
    if parsed is None:
        logger.warning("Packaged model registry %s unavailable — using empty registry", pkg_path)
        parsed = {"free": [], "paid": []}
    _CACHE = _build_index(parsed)
    return _CACHE


def _get_registry() -> Dict[str, Any]:
    if _CACHE is None:
        return load_registry()
    return _CACHE


def free_models() -> List[str]:
    """Ordered list of free-tier model ids."""
    return list(_get_registry()["free"])


def paid_models() -> List[str]:
    """Ordered list of paid-only model ids."""
    return list(_get_registry()["paid"])


def is_listed_free(model: str) -> bool:
    return model in _get_registry()["free_set"]


def is_listed_paid(model: str) -> bool:
    return model in _get_registry()["paid_set"]


def context_for(model: str) -> Optional[int]:
    """Known context window (tokens) from the registry, or None."""
    ctx = _get_registry()["meta"].get(model, {}).get("ctx")
    return int(ctx) if ctx else None


def is_vision(model: str) -> bool:
    """True when the model is marked ``vision: true`` in the registry."""
    return bool(_get_registry()["meta"].get(model, {}).get("vision"))
