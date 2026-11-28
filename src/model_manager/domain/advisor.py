"""High-level advisory logic for model selection and comparison."""
from __future__ import annotations

from model_manager.config import AppConfig
from model_manager.domain import aliases, scoring, storage, tags


def compare_models(config: AppConfig, provider_ids: list[str]) -> list[dict]:
    """Resolve IDs and compare raw/normalized provider scores."""
    results = []
    for pid in provider_ids:
        resolved = aliases.resolve_id(pid, config)
        if resolved:
            snapshot = resolved["scores"] or {"scores": {}, "performance": {}}
            results.append({
                "provider_id": pid,
                "model": resolved["model"],
                "variant": resolved["variant"],
                "aa_slug": resolved.get("aa_slug"),
                "bl_slug": resolved.get("bl_slug"),
                "scores": snapshot["scores"],
                "performance": snapshot.get("performance", {}),
            })
        else:
            results.append({
                "provider_id": pid,
                "model": None,
                "variant": None,
                "aa_slug": None,
                "bl_slug": None,
                "scores": {},
                "error": "No mapping found",
            })
    normalized, _ = scoring.normalize_cohort({
        str(index): result["scores"] for index, result in enumerate(results)
    })
    for index, result in enumerate(results):
        view = normalized[str(index)]
        result["normalized_scores"] = view["normalized_scores"]
        result["composite"] = view["composite"]
    return results


def find_best_model(config: AppConfig, metric: str = "composite") -> dict | None:
    """Find the default variant with the highest AA, BL, or composite score."""
    metric = metric.lower()
    if metric not in ("aa", "bl", "composite"):
        raise ValueError("Metric must be one of: aa, bl, composite")
    models_data = storage.load_models_data(config)
    view = tags.variant_scores(models_data)
    best_model = None
    best_score = -1.0
    for model_id, model_data in models_data.get("models", {}).items():
        default_variant = model_data.get("default_variant")
        if not default_variant:
            continue
        variant_data = model_data.get("variants", {}).get(default_variant)
        if not variant_data:
            continue
        key = f"{model_id}/{default_variant}"
        if key not in view:
            continue
        if metric == "composite":
            score = view[key]["composite"]
        else:
            score = view[key]["raw_scores"].get(metric.upper())
        if score is not None and score > best_score:
            best_score = score
            best_model = {
                "model": model_id,
                "variant": default_variant,
                "slug": variant_data.get(scoring.PROVIDER_SLUG_FIELDS.get(metric.upper(), "aa_slug")) or key,
                "score": score,
                "metric": metric,
            }
    return best_model


def get_mapping_gaps(config: AppConfig, known_ids: list[str]) -> list[str]:
    """Return known provider IDs without a conceptual model mapping."""
    return aliases.audit_mappings(config, known_ids)["missing_ids"]
