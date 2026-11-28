"""Provider-oriented score extraction and cohort normalization."""
from __future__ import annotations

import math
from typing import Any, Iterable

SCORE_PROVIDERS: tuple[str, ...] = ("AA", "BL")
PROVIDER_SLUG_FIELDS = {"AA": "aa_slug", "BL": "bl_slug"}


def numeric_score(value: Any) -> float | int | None:
    """Return a finite numeric score, rejecting booleans and invalid values."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def provider_scores(variant_info: dict | None) -> dict[str, float | int]:
    """Read provider scores from a variant, including legacy AA snapshots."""
    if not isinstance(variant_info, dict):
        return {}
    snapshot = variant_info.get("scores")
    if variant_info and "scores" not in variant_info:
        snapshot = variant_info
    if not isinstance(snapshot, dict):
        return {}

    # New snapshots contain at least one explicit provider key. Additional
    # provider keys are ignored until a provider is registered here.
    if any(provider in snapshot for provider in SCORE_PROVIDERS):
        result = {}
        for provider in SCORE_PROVIDERS:
            value = numeric_score(snapshot.get(provider))
            if value is not None:
                result[provider] = value
        return result

    # Before the first sync, models.json may still hold the legacy dimensions.
    value = numeric_score(snapshot.get("intelligence"))
    return {"AA": value} if value is not None else {}


def performance_metrics(variant_info: dict | None) -> dict[str, float | int]:
    """Read TTFT/TPS from the new performance block or a legacy score block."""
    if not isinstance(variant_info, dict):
        return {}
    performance = variant_info.get("performance")
    legacy = variant_info.get("scores")
    performance = performance if isinstance(performance, dict) else {}
    legacy = legacy if isinstance(legacy, dict) else {}
    result = {}
    for key in ("ttft", "tps"):
        value = numeric_score(performance.get(key, legacy.get(key)))
        if value is not None:
            result[key] = value
    return result


def has_legacy_snapshot(variant_info: dict) -> bool:
    """Whether a variant still stores dimensions/performance in legacy form."""
    scores = variant_info.get("scores")
    if not isinstance(scores, dict):
        return False
    return any(key in scores for key in ("intelligence", "coding", "agentic", "ttft", "tps"))


def normalize_cohort(
    raw_scores: dict[str, dict[str, float | int]],
    only: Iterable[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, float | int | None]]]:
    """Normalize each provider over the same selected variant cohort.

    Returns ``(view, anchors)``. Each view row contains ``raw_scores``,
    ``normalized_scores`` and ``composite``. Missing providers never count as
    zero. A provider with no score span contributes a neutral 0.5.
    """
    selected_set = set(raw_scores) if only is None else set(only)
    selected_keys = [key for key in raw_scores if key in selected_set]
    anchors: dict[str, dict[str, float | int | None]] = {}
    for provider in SCORE_PROVIDERS:
        values = []
        for key in selected_keys:
            value = numeric_score(raw_scores[key].get(provider))
            if value is not None:
                values.append(value)
        anchors[provider] = {
            "min": min(values) if values else None,
            "max": max(values) if values else None,
        }

    view: dict[str, dict[str, Any]] = {}
    for key in selected_keys:
        raw = {
            provider: value
            for provider in SCORE_PROVIDERS
            if (value := numeric_score(raw_scores[key].get(provider))) is not None
        }
        normalized: dict[str, float] = {}
        for provider, value in raw.items():
            low = anchors[provider]["min"]
            high = anchors[provider]["max"]
            if low is None or high is None:
                continue
            span = high - low
            normalized[provider] = 0.5 if span == 0 else (value - low) / span
        view[key] = {
            "raw_scores": raw,
            "normalized_scores": normalized,
            "composite": sum(normalized.values()) / len(normalized) if normalized else None,
        }
    return view, anchors
