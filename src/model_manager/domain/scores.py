"""Multi-provider score ingestion, persistence, lookup, and synchronization."""
from __future__ import annotations

import json
import sys
import urllib.request
from datetime import datetime, timezone
from typing import Any

from model_manager.config import AppConfig, get_models_path, get_raw_scores_path, get_scores_path
from model_manager.domain import auth, benchlm, scoring, storage

AA_LANGUAGE_MODELS_FREE_URL = "https://artificialanalysis.ai/api/v2/language/models/free"
SCORE_SCHEMA_VERSION = 2


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_api_key() -> str | None:
    """Load the AA API key from environment or keychain. BL needs no key."""
    return auth.get_secret("ARTIFICIAL_ANALYSIS_API_KEY")


def selected_providers(selection: str = "all") -> tuple[str, ...]:
    """Resolve a CLI/provider selection to canonical provider codes."""
    value = selection.lower() if isinstance(selection, str) else str(selection).lower()
    if value == "all":
        return scoring.SCORE_PROVIDERS
    value = value.upper()
    if value not in scoring.SCORE_PROVIDERS:
        raise ValueError(f"Unknown score provider {selection!r}; choose aa, bl, or all")
    return (value,)


def fetch_aa_data(api_key: str, config: AppConfig) -> dict | None:
    """Fetch every AA page and save the raw response only after success."""
    headers = {"x-api-key": api_key}
    models: list[dict] = []
    envelope: dict = {}
    page = 1
    max_pages = 50
    try:
        while page <= max_pages:
            request = urllib.request.Request(
                f"{AA_LANGUAGE_MODELS_FREE_URL}?page={page}", headers=headers,
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode())
            page_models = payload.get("data")
            if not isinstance(page_models, list):
                raise RuntimeError("AA response data must be a list")
            models.extend(page_models)
            envelope = payload
            if not (payload.get("pagination") or {}).get("has_more"):
                break
            page += 1
        else:
            raise RuntimeError(f"AA pagination exceeded the {max_pages}-page safety cap")
    except Exception as exc:
        print(f"Error fetching AA data: {exc}", file=sys.stderr)
        return None

    data: dict = {"data": models}
    for key in ("tier", "intelligence_index_version"):
        if envelope.get(key) is not None:
            data[key] = envelope[key]
    storage.atomic_write_json(get_raw_scores_path(config), data)
    return data


def _perf_metric(perf: dict, model: dict, key: str):
    """Prefer V2 nested performance, falling back to legacy top-level data."""
    return perf[key] if key in perf else model.get(key)


def process_aa_data(aa_response: dict, config: AppConfig | None = None) -> dict | None:
    """Transform AA data into a provider bucket and optionally merge it."""
    if not aa_response or not isinstance(aa_response.get("data"), list):
        return None
    models_data = aa_response["data"]
    now = _utc_now()
    processed = {
        "meta": {
            "last_updated": now,
            "source": "Artificial Analysis API v2",
            "total_models": len(models_data),
            "intelligence_index_version": aa_response.get("intelligence_index_version"),
        },
        "models": {},
    }
    for model in models_data:
        slug = model.get("slug")
        if not slug:
            continue
        evaluations = model.get("evaluations") or {}
        performance = model.get("performance") or {}
        processed["models"][slug] = {
            "name": model.get("name"),
            "score": scoring.numeric_score(evaluations.get("artificial_analysis_intelligence_index")),
            "performance": {
                "ttft": scoring.numeric_score(_perf_metric(
                    performance, model, "median_time_to_first_token_seconds",
                )),
                "tps": scoring.numeric_score(_perf_metric(
                    performance, model, "median_output_tokens_per_second",
                )),
            },
            "last_synced": now,
        }
    if config is not None:
        save_provider_scores(config, "AA", processed)
    return processed


def _empty_score_data() -> dict:
    return {"schema_version": SCORE_SCHEMA_VERSION, "providers": {}}


def _legacy_to_v2(data: dict) -> dict:
    """Translate the legacy AA-only document in memory, without writing it."""
    legacy_models = data.get("models") or {}
    models = {}
    for slug, entry in legacy_models.items():
        if not isinstance(entry, dict):
            continue
        old = entry.get("scores") or {}
        models[slug] = {
            "name": entry.get("name"),
            "score": scoring.numeric_score(old.get("intelligence")),
            "performance": {
                "ttft": scoring.numeric_score(old.get("ttft")),
                "tps": scoring.numeric_score(old.get("tps")),
            },
            "last_synced": entry.get("last_synced"),
        }
    meta = dict(data.get("meta") or {})
    meta["total_models"] = len(models)
    return {
        "schema_version": SCORE_SCHEMA_VERSION,
        "providers": {"AA": {"meta": meta, "models": models}},
    }


def load_scores_data(config: AppConfig) -> dict:
    """Load v2 scores or translate the legacy AA document in memory."""
    path = get_scores_path(config)
    if not path.exists():
        return _empty_score_data()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("Processed scores file is corrupted.") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Processed scores file must contain a JSON object.")
    if data.get("schema_version") == SCORE_SCHEMA_VERSION:
        if not isinstance(data.get("providers"), dict):
            raise RuntimeError("Processed scores v2 file is missing its providers object.")
        return data
    if "models" not in data:
        raise RuntimeError("Unrecognized processed scores schema.")
    return _legacy_to_v2(data)


def save_scores_data(config: AppConfig, data: dict) -> None:
    """Back up a legacy file once, then atomically write the v2 document."""
    path = get_scores_path(config)
    if path.exists():
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise RuntimeError("Processed scores file is corrupted.") from exc
        if not isinstance(current, dict) or current.get("schema_version") != SCORE_SCHEMA_VERSION:
            storage.backup_file(path, "pre-provider-v2")
    storage.atomic_write_json(path, data)


def save_provider_scores(config: AppConfig, provider: str, provider_data: dict) -> None:
    """Replace one provider bucket while preserving every other provider."""
    if provider not in scoring.SCORE_PROVIDERS:
        raise ValueError(f"Unknown score provider: {provider}")
    data = load_scores_data(config)
    data["providers"][provider] = provider_data
    save_scores_data(config, data)


def list_provider_scores(config: AppConfig, provider: str) -> dict:
    """Return raw source entries for one provider, keyed in its own namespace."""
    if provider not in scoring.SCORE_PROVIDERS:
        raise ValueError(f"Unknown score provider: {provider}")
    data = load_scores_data(config)
    return (data["providers"].get(provider) or {}).get("models") or {}


def list_all_scores(config: AppConfig, provider: str = "AA") -> dict:
    """Compatibility name for listing one provider's source entries."""
    return list_provider_scores(config, provider)


def get_score_entry(config: AppConfig, slug: str, provider: str = "AA") -> dict | None:
    """Return one raw provider record."""
    return list_provider_scores(config, provider).get(slug)


def _snapshot_from_entry(provider: str, entry: dict) -> dict:
    snapshot: dict[str, dict] = {"scores": {}, "performance": {}}
    score = scoring.numeric_score(entry.get("score"))
    if score is not None:
        snapshot["scores"][provider] = score
    for key, value in (entry.get("performance") or {}).items():
        value = scoring.numeric_score(value)
        if key in ("ttft", "tps") and value is not None:
            snapshot["performance"][key] = value
    return snapshot


def get_scores_for_slug(config: AppConfig, slug: str, provider: str = "AA") -> dict | None:
    """Return a variant-style snapshot for one explicitly selected source ID."""
    entry = get_score_entry(config, slug, provider)
    if entry is None:
        return None
    snapshot = _snapshot_from_entry(provider, entry)
    return snapshot if snapshot["scores"] or snapshot["performance"] else None


def get_scores_for_variant(config: AppConfig, variant_info: dict) -> dict | None:
    """Resolve fresh provider records for a variant, falling back to snapshots."""
    snapshot = {
        "scores": scoring.provider_scores(variant_info),
        "performance": scoring.performance_metrics(variant_info),
    }
    for provider in scoring.SCORE_PROVIDERS:
        slug = variant_info.get(scoring.PROVIDER_SLUG_FIELDS[provider])
        if not slug:
            continue
        entry = get_score_entry(config, slug, provider)
        if entry is None:
            # A complete BL export is authoritative about Supported coverage.
            # AA retains its historical behavior of preserving data on gaps.
            if provider == "BL":
                snapshot["scores"].pop("BL", None)
            continue
        fresh = _snapshot_from_entry(provider, entry)
        if provider in fresh["scores"]:
            snapshot["scores"][provider] = fresh["scores"][provider]
        else:
            snapshot["scores"].pop(provider, None)
        snapshot["performance"].update(fresh["performance"])
    return snapshot if snapshot["scores"] or snapshot["performance"] else None


def sync_scores_to_models(config: AppConfig) -> int:
    """Merge provider caches into variant snapshots and migrate legacy fields."""
    if not get_scores_path(config).exists():
        raise RuntimeError("Processed scores file not found. Please run 'scores fetch' first.")
    score_data = load_scores_data(config)  # Fail before touching models.json on corruption.
    # A sync is also the one-time cache migration point: do not leave the
    # legacy AA document in place until the next network refresh.
    current_on_disk = json.loads(get_scores_path(config).read_text(encoding="utf-8"))
    if current_on_disk.get("schema_version") != SCORE_SCHEMA_VERSION:
        save_scores_data(config, score_data)
    models_data = storage.load_models_data(config)
    variants = [
        variant
        for model in models_data.get("models", {}).values()
        for variant in (model.get("variants") or {}).values()
    ]
    needs_backup = any(scoring.has_legacy_snapshot(variant) for variant in variants)
    updated_count = 0

    for variant in variants:
        before = json.dumps(variant, sort_keys=True)
        provider_snapshot = scoring.provider_scores(variant)
        performance = scoring.performance_metrics(variant)
        for provider in scoring.SCORE_PROVIDERS:
            slug_field = scoring.PROVIDER_SLUG_FIELDS[provider]
            slug = variant.get(slug_field)
            if not slug:
                if provider == "BL":
                    provider_snapshot.pop("BL", None)
                continue
            entries = (score_data["providers"].get(provider) or {}).get("models") or {}
            entry = entries.get(slug)
            if entry is None:
                if provider == "BL":
                    provider_snapshot.pop("BL", None)
                continue
            fresh = _snapshot_from_entry(provider, entry)
            if provider in fresh["scores"]:
                provider_snapshot[provider] = fresh["scores"][provider]
            else:
                provider_snapshot.pop(provider, None)
            performance.update(fresh["performance"])

        if provider_snapshot or "scores" in variant:
            variant["scores"] = provider_snapshot
        if performance or "performance" in variant:
            variant["performance"] = performance
        if json.dumps(variant, sort_keys=True) != before:
            updated_count += 1

    if updated_count:
        if needs_backup:
            storage.backup_file(get_models_path(config), "pre-provider-v2")
        models_data.setdefault("meta", {})["last_updated"] = _utc_now()
        storage.save_models_data(config, models_data)
    return updated_count


def fetch_selected_scores(config: AppConfig, selection: str = "all") -> dict[str, dict[str, Any]]:
    """Fetch each selected provider independently and merge successful updates."""
    results: dict[str, dict[str, Any]] = {}
    for provider in selected_providers(selection):
        try:
            if provider == "AA":
                api_key = get_api_key()
                if not api_key:
                    raise RuntimeError("ARTIFICIAL_ANALYSIS_API_KEY not found in environment or keychain")
                raw = fetch_aa_data(api_key, config)
                if not raw:
                    raise RuntimeError("failed to fetch AA data")
                processed = process_aa_data(raw)
            else:
                raw = benchlm.fetch_bl_data(config)
                if not raw:
                    raise RuntimeError("failed to fetch or validate BL data")
                processed = raw["processed"]
            if not processed:
                raise RuntimeError(f"failed to process {provider} data")
            save_provider_scores(config, provider, processed)
            results[provider] = {
                "success": True,
                "count": processed["meta"]["total_models"],
                "meta": processed["meta"],
            }
        except Exception as exc:
            results[provider] = {"success": False, "error": str(exc)}
    return results
