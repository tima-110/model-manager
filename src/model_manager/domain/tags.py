"""Tier classification and tag management for conceptual model variants."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from model_manager.config import AppConfig
from model_manager.domain import blocks as blocks_mod
from model_manager.domain import scoring, storage

TIER_TAG_PREFIX = "tier-"


def _flatten_variants(models_data: dict) -> dict[str, dict]:
    """Flatten variants without calculating cohort-dependent scores."""
    flat: dict[str, dict] = {}
    for mid, model_info in models_data.get("models", {}).items():
        for vid, info in model_info.get("variants", {}).items():
            flat[f"{mid}/{vid}"] = {
                "model": mid,
                "variant": vid,
                "info": info,
                "raw_scores": scoring.provider_scores(info),
            }
    return flat


def score_view(
    models_data: dict, only: set[str] | None = None,
) -> tuple[dict[str, dict], dict[str, dict[str, float | int | None]]]:
    """Return one normalized variant view and its provider anchors."""
    flat = _flatten_variants(models_data)
    normalized, anchors = scoring.normalize_cohort(
        {key: value["raw_scores"] for key, value in flat.items()}, only=only,
    )
    for key, values in normalized.items():
        flat[key].update(values)
    if only is not None:
        flat = {key: flat[key] for key in normalized}
    return flat, anchors


def variant_scores(models_data: dict, only: set[str] | None = None) -> dict[str, dict]:
    """Flatten variants with raw, normalized, and composite provider scores."""
    flat, _ = score_view(models_data, only=only)
    return flat


def compute_tiers_detailed(
    models_data: dict,
    t1_ratio: float = 0.85,
    t2_ratio: float = 0.70,
    only: set[str] | None = None,
) -> tuple[dict[str, str], dict[str, dict], dict[str, dict]]:
    """Return tiers plus the normalized view and anchors used to derive them."""
    flat, anchors = score_view(models_data, only=only)
    composites = [v["composite"] for v in flat.values() if v.get("composite") is not None]
    if not composites:
        return {}, flat, anchors
    leader = max(composites)
    tiers: dict[str, str] = {}
    for key, value in flat.items():
        composite = value.get("composite")
        if composite is None:
            continue
        if composite >= leader * t1_ratio:
            tiers[key] = "tier-1"
        elif composite >= leader * t2_ratio:
            tiers[key] = "tier-2"
        else:
            tiers[key] = "tier-3"
    return tiers, flat, anchors


def compute_tiers(
    models_data: dict,
    t1_ratio: float = 0.85,
    t2_ratio: float = 0.70,
    only: set[str] | None = None,
) -> dict[str, str]:
    """Return {variant_key: tier} using normalized leader-relative bands."""
    tiers, _, _ = compute_tiers_detailed(
        models_data, t1_ratio=t1_ratio, t2_ratio=t2_ratio, only=only,
    )
    return tiers


def live_variant_keys(
    models_data: dict,
    config: AppConfig,
    blocked: set[str] | None = None,
) -> set[str]:
    """Return scored variants with at least one emittable provider leg."""
    ledger = blocked if blocked is not None else blocks_mod.blocked_set(config)
    live: set[str] = set()
    for key, value in _flatten_variants(models_data).items():
        info = value["info"]
        if info.get("include_in_litellm") is False or not value["raw_scores"]:
            continue
        provider_map = info.get("provider_ids", {}) or {}
        for provider_name, provider_config in config.providers.items():
            if not (provider_config.keys and provider_config.litellm_prefix):
                continue
            provider_ids = provider_map.get(provider_name) or provider_map.get(provider_name.capitalize())
            if isinstance(provider_ids, dict):
                if provider_ids.get("include_in_litellm") is False:
                    continue
                pids = [p for p in provider_ids if not str(p).startswith("include_")]
            elif isinstance(provider_ids, (list, tuple)):
                pids = [p for p in provider_ids if not str(p).startswith("include_")]
            else:
                continue
            for pid in pids:
                derived = blocks_mod.derived_keys(config, provider_name, pid)
                if not any(k in ledger for k in derived):
                    live.add(key)
                    break
            if key in live:
                break
    return live


def _replace_tier_tags(tags: list[str], tier: str) -> list[str]:
    """Drop all tier-* tags and append the new tier tag. Preserve manual tags."""
    return [tag for tag in tags if not tag.startswith(TIER_TAG_PREFIX)] + [tier]


def _strip_tier_tags(tags: list[str]) -> list[str]:
    """Drop all tier-* tags. Preserve manual tags."""
    return [tag for tag in tags if not tag.startswith(TIER_TAG_PREFIX)]


def assign_tier_tags(
    config: AppConfig,
    t1_ratio: float = 0.85,
    t2_ratio: float = 0.70,
    respect_blocks: bool = True,
) -> tuple[int, dict[str, str], float]:
    """Write tier tags using the normalized live cohort; return count/map/leader."""
    data = storage.load_models_data(config)
    only = live_variant_keys(data, config) if respect_blocks else None
    tiers, view, _ = compute_tiers_detailed(
        data, t1_ratio=t1_ratio, t2_ratio=t2_ratio, only=only,
    )
    live_composites = [view[key]["composite"] for key in tiers]
    leader = max(live_composites) if live_composites else 0.0

    updated = 0
    for key, value in _flatten_variants(data).items():
        info = value["info"]
        tags = info.setdefault("tags", [])
        replaced = _replace_tier_tags(tags, tiers[key]) if key in tiers else _strip_tier_tags(tags)
        if replaced != tags:
            info["tags"] = replaced
            updated += 1

    if updated:
        data.setdefault("meta", {})["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        storage.save_models_data(config, data)
    return updated, tiers, leader


def list_tags(config: AppConfig) -> dict[str, list[str]]:
    """Return {model/variant: tags} for all variants with tags."""
    data = storage.load_models_data(config)
    return {
        f"{mid}/{vid}": list(info.get("tags", []))
        for mid, model_info in data.get("models", {}).items()
        for vid, info in model_info.get("variants", {}).items()
        if info.get("tags")
    }


def set_tag(config: AppConfig, model_id: str, variant_id: str, tag: str) -> bool:
    """Add a tag to a variant manually. Returns False if not found."""
    return _update_tags(config, model_id, variant_id, lambda tags: tags if tag in tags else tags + [tag])


def remove_tag(config: AppConfig, model_id: str, variant_id: str, tag: str) -> bool:
    """Remove a manually managed tag from a variant."""
    return _update_tags(config, model_id, variant_id, lambda tags: [t for t in tags if t != tag])


def _update_tags(config: AppConfig, model_id: str, variant_id: str, transform: Any) -> bool:
    data = storage.load_models_data(config)
    variant = data.get("models", {}).get(model_id, {}).get("variants", {}).get(variant_id)
    if not variant:
        return False
    tags = variant.setdefault("tags", [])
    new_tags = transform(list(tags))
    if new_tags != tags:
        variant["tags"] = new_tags
        data.setdefault("meta", {})["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        storage.save_models_data(config, data)
    return True
