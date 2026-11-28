"""Domain logic for managing conceptual models."""
from __future__ import annotations

import json
import difflib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from model_manager.config import AppConfig, get_raw_scores_path, get_free_models_path, get_nvidia_models_path, get_ollama_models_path, get_gemini_models_path, get_huggingface_models_path
from model_manager.domain import storage

# Keys stored inside a provider_ids map that are metadata, not model IDs.
# Written there by set_provider_mapping / update_variant_limits.
PROVIDER_MAP_META_KEYS = frozenset({"include_in_litellm", "limits"})


@dataclass(frozen=True)
class MappedTarget:
    """One provider-mapped model ID from models.json.

    ``include`` is False when the variant or the provider entry is excluded
    from generated LiteLLM configs. The mapping still exists; it is just not
    deployed, which is what scan target selection needs to know.
    """

    provider: str
    pid: str
    include: bool


def iter_provider_ids(provider_ids: Any) -> list[str]:
    """Return the model IDs held in a provider_ids value.

    Accepts the legacy list shape and the current dict shape. Metadata
    sentinels (``include_in_litellm``, ``limits``) are skipped so they can
    never leak into generated model names or scan targets as phantom models.
    """
    if isinstance(provider_ids, dict):
        return [pid for pid in provider_ids if pid not in PROVIDER_MAP_META_KEYS]
    if isinstance(provider_ids, list):
        return [pid for pid in provider_ids if pid not in PROVIDER_MAP_META_KEYS]
    return []


def iter_mapped_targets(models_data: dict) -> Iterator[MappedTarget]:
    """Yield every (provider, provider_id) mapping with its inclusion flag.

    Provider keys are lowercased so callers can match them against provider
    adapter names. Duplicates across variants are preserved here; callers
    that scan should dedupe (see ``domain.model_scan.resolve_targets``).
    """
    for model_info in (models_data.get("models") or {}).values():
        for variant in (model_info.get("variants") or {}).values():
            variant_included = variant.get("include_in_litellm") is not False
            for provider, provider_ids in (variant.get("provider_ids") or {}).items():
                provider_included = not (
                    isinstance(provider_ids, dict)
                    and provider_ids.get("include_in_litellm") is False
                )
                for pid in iter_provider_ids(provider_ids):
                    yield MappedTarget(
                        provider=str(provider).lower(),
                        pid=pid,
                        include=variant_included and provider_included,
                    )


def update_scan_status(
    config: AppConfig,
    provider: str,
    summaries: dict[str, dict[str, Any]],
    timestamp: str | None = None,
) -> bool:
    """Write scan summaries into matching provider_id entries in models.json.

    ``summaries`` maps provider_id to ``{availability, avg_latency,
    assessment}`` (see ``providers.summarize_history``). Only mapped IDs are
    touched; unmapped ones are ignored. Returns True when anything changed.
    """
    if not summaries:
        return False
    models_data = storage.load_models_data(config)
    ts = timestamp or datetime.now(timezone.utc).isoformat()
    updated = False
    for model_info in (models_data.get("models") or {}).values():
        for variant_info in (model_info.get("variants") or {}).values():
            for prov, pids in (variant_info.get("provider_ids") or {}).items():
                if str(prov).lower() != provider.lower() or not isinstance(pids, dict):
                    continue
                for pid, summary in summaries.items():
                    target = pids.get(pid)
                    if isinstance(target, dict):
                        target.update({
                            "availability": summary["availability"],
                            "avg_latency": summary["avg_latency"],
                            "assessment": summary["assessment"],
                            "scan_timestamp": ts,
                        })
                        updated = True
    if updated:
        storage.save_models_data(config, models_data)
    return updated


def list_models(config: AppConfig) -> list[str]:
    """Return a sorted list of all defined conceptual model IDs."""
    data = storage.load_models_data(config)
    return sorted(data.get("models", {}).keys())

def add_model(
    config: AppConfig,
    model_id: str,
    family: str | None = None,
    display_name: str | None = None,
    default_variant: str | None = None
) -> None:
    """Create or update a conceptual model."""
    data = storage.load_models_data(config)

    if "models" not in data:
        data["models"] = {}

    if model_id not in data["models"]:
        data["models"][model_id] = {
            "display_name": display_name or model_id.replace("-", " ").title(),
            "family": family or "unknown",
            "variants": {},
            "default_variant": "standard"
        }

    model = data["models"][model_id]
    if family:
        model["family"] = family
    if display_name:
        model["display_name"] = display_name
    if default_variant:
        model["default_variant"] = default_variant

    if "meta" not in data:
        data["meta"] = {}
    data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    storage.save_models_data(config, data)

def resolve_model(model_id: str, config: AppConfig) -> dict | None:
    """Resolve a conceptual model_id to its metadata and variants."""
    data = storage.load_models_data(config)
    model_data = data.get("models", {}).get(model_id)

    if not model_data:
        return None

    return {
        "model": model_id,
        "display_name": model_data.get("display_name"),
        "family": model_data.get("family"),
        "default_variant": model_data.get("default_variant"),
        "variants": [
            {
                "variant_id": vid,
                "aa_slug": vdata.get("aa_slug"),
                "bl_slug": vdata.get("bl_slug"),
                "provider_ids": vdata.get("provider_ids", {})
            }
            for vid, vdata in model_data.get("variants", {}).items()
        ]
    }

def remove_model(config: AppConfig, model_id: str) -> bool:
    """Remove a conceptual model from the library. Returns True if removed, False if not found."""
    data = storage.load_models_data(config)
    if model_id in data.get("models", {}):
        del data["models"][model_id]

        if "meta" not in data:
            data["meta"] = {}
        data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

        storage.save_models_data(config, data)
        return True
    return False

def remove_variant(config: AppConfig, model_id: str, variant_id: str) -> bool:
    """Remove a variant from a conceptual model.

    Returns True if removed, False if the model or variant was not found.
    Raises ValueError when the variant is the model's only one — remove the
    whole conceptual model instead. If the removed variant was the model's
    ``default_variant``, the first remaining variant becomes the default.
    """
    data = storage.load_models_data(config)
    model = data.get("models", {}).get(model_id)
    if not model:
        return False

    variants = model.get("variants", {})
    if variant_id not in variants:
        return False

    if len(variants) == 1:
        raise ValueError(
            f"Cannot remove variant '{variant_id}' from '{model_id}': it is the last "
            f"variant. Use 'model-manager models remove {model_id}' to remove the model."
        )

    del variants[variant_id]
    if model.get("default_variant") == variant_id:
        model["default_variant"] = next(iter(variants))

    if "meta" not in data:
        data["meta"] = {}
    data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    storage.save_models_data(config, data)
    return True

def update_variant(
    config: AppConfig,
    model_id: str,
    variant_id: str,
    include_in_litellm: bool | None = None,
    provider: str | None = None,
    include_in_litellm_provider: bool | None = None,
) -> bool:
    """Update variant-level settings in models.json.

    ``include_in_litellm`` controls the entire variant.
    ``provider`` + ``include_in_litellm_provider`` controls inclusion
    for a specific provider within the variant (sets the
    ``include_in_litellm`` key inside the provider's entry in
    ``provider_ids``).

    Returns True if the variant was found and updated, False otherwise.
    """
    data = storage.load_models_data(config)
    model = data.get("models", {}).get(model_id)
    if not model:
        return False

    variant = model.get("variants", {}).get(variant_id)
    if not variant:
        return False

    if include_in_litellm is not None:
        variant["include_in_litellm"] = include_in_litellm

    if provider and include_in_litellm_provider is not None:
        provider_ids_map = variant.get("provider_ids", {}).get(provider)
        if provider_ids_map is None:
            return False
        provider_ids_map["include_in_litellm"] = include_in_litellm_provider

    if "meta" not in data:
        data["meta"] = {}
    data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    storage.save_models_data(config, data)
    return True


def normalize_variant_key(target: str, models_data: dict) -> str:
    """Normalize 'model' or 'model/variant' string to canonical 'model/variant'."""
    if "/" in target:
        return target
    model_info = models_data.get("models", {}).get(target)
    if model_info:
        default_var = model_info.get("default_variant", "standard")
        return f"{target}/{default_var}"
    return f"{target}/standard"


def resolve_fallback_target(target: str, models_data: dict) -> str:
    """Normalize *target* and validate that the model/variant exists.

    Raises ValueError naming the unknown model or variant. Short
    ``'model'`` forms resolve via the model's ``default_variant``.
    """
    norm = normalize_variant_key(target, models_data)
    mid, _, vid = norm.partition("/")
    model_info = models_data.get("models", {}).get(mid)
    if model_info is None:
        raise ValueError(f"Unknown fallback target model '{mid}'.")
    if vid not in model_info.get("variants", {}):
        raise ValueError(f"Unknown fallback target variant '{norm}'.")
    return norm


def _check_no_variant_cycle(models_data: dict, subj_key: str, proposed: list[str]) -> None:
    """Raise ValueError if *proposed* fallbacks for *subj_key* close a cycle.

    Runs DFS over the variant-level graph (``model/variant`` nodes, edges
    from each variant's ``fallbacks`` list, with *proposed* substituted for
    the subject). Targets with no outgoing edges are leaves. Mirrors the
    semantics of ``fallbacks.find_cycles`` without importing it (models must
    stay importable from fallbacks).
    """
    adj: dict[str, list[str]] = {}
    for mid, m_info in models_data.get("models", {}).items():
        for vid, v_info in m_info.get("variants", {}).items():
            key = f"{mid}/{vid}"
            fbs = proposed if key == subj_key else (v_info.get("fallbacks") or [])
            if fbs:
                adj[key] = list(fbs)

    visited: dict[str, int] = {}
    stack: list[str] = []
    cycle: list[str] | None = None

    def dfs(node: str) -> bool:
        nonlocal cycle
        visited[node] = 1
        stack.append(node)
        for nxt in adj.get(node, []):
            if nxt == node:
                cycle = [node, node]
                return True
            state = visited.get(nxt, 0)
            if state == 1:
                cycle = stack[stack.index(nxt):] + [nxt]
                return True
            if state == 0 and nxt in adj and dfs(nxt):
                return True
        stack.pop()
        visited[node] = 2
        return False

    for node in adj:
        if visited.get(node, 0) == 0 and dfs(node):
            break
    if cycle:
        raise ValueError(
            "Setting this fallback would create a cycle: "
            + " -> ".join(cycle)
            + "."
        )


def set_variant_fallbacks(config: AppConfig, model_id: str, variant_id: str, fallbacks_list: list[str]) -> bool:
    """Set user-defined fallbacks for a model variant. Returns False if variant not found.

    Raises ValueError for unknown targets, self-edges, or cycles.
    An empty result removes the ``fallbacks`` key instead of storing ``[]``.
    """
    data = storage.load_models_data(config)
    variant = data.get("models", {}).get(model_id, {}).get("variants", {}).get(variant_id)
    if variant is None:
        return False

    subj_key = f"{model_id}/{variant_id}"
    normalized: list[str] = []
    for item in fallbacks_list:
        norm = resolve_fallback_target(item, data)
        if norm == subj_key:
            raise ValueError("A variant cannot be set as its own fallback.")
        if norm not in normalized:
            normalized.append(norm)

    if not normalized:
        if "fallbacks" in variant:
            del variant["fallbacks"]
            if "meta" not in data:
                data["meta"] = {}
            data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            storage.save_models_data(config, data)
        return True

    _check_no_variant_cycle(data, subj_key, normalized)
    variant["fallbacks"] = normalized

    if "meta" not in data:
        data["meta"] = {}
    data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    storage.save_models_data(config, data)
    return True


#: Rate/capacity limit fields understood by ``litellm generate config``.
#: ``weight`` accepts floats; the rest must be positive integers.
LIMIT_FIELDS: tuple[str, ...] = ("rpm", "tpm", "rpd", "max_parallel_requests", "weight")


def validate_limits(values: dict[str, Any]) -> dict[str, int | float]:
    """Validate a limits mapping. Returns the cleaned mapping.

    Raises ValueError on unknown fields or non-positive values.
    """
    cleaned: dict[str, int | float] = {}
    for field, value in values.items():
        if field not in LIMIT_FIELDS:
            raise ValueError(
                f"Unknown limit field '{field}'. "
                f"Known fields: {', '.join(LIMIT_FIELDS)}."
            )
        if value is None:
            continue
        if field == "weight":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"Limit '{field}' must be a positive number, got {value!r}.")
            cleaned[field] = value
        else:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"Limit '{field}' must be a positive integer, got {value!r}.")
            cleaned[field] = value
    return cleaned


def update_variant_limits(
    config: AppConfig,
    model_id: str,
    variant_id: str,
    values: dict[str, Any] | None = None,
    provider: str | None = None,
    clear: bool = False,
) -> bool:
    """Set or clear rate/capacity limits for a model variant.

    Without ``provider`` the limits apply variant-wide (``variant["limits"]``).
    With ``provider`` they apply to that provider only
    (``variant["provider_ids"][provider]["limits"]``), overriding the
    variant-wide values per field. Legacy list-format provider mappings are
    migrated to dict shape on write.

    Returns True if the variant was found and updated, False otherwise.
    Raises ValueError on invalid limit fields/values.
    """
    data = storage.load_models_data(config)
    model = data.get("models", {}).get(model_id)
    if not model:
        return False

    variant = model.get("variants", {}).get(variant_id)
    if not variant:
        return False

    if clear:
        if provider:
            provider_ids = variant.get("provider_ids", {})
            entry = provider_ids.get(provider)
            if entry is None:
                return False
            if isinstance(entry, dict):
                entry.pop("limits", None)
            # legacy lists carry no limits; nothing to clear
        else:
            variant.pop("limits", None)
    else:
        cleaned = validate_limits(values or {})
        if not cleaned:
            raise ValueError("No limit values provided. Pass a limit flag or --clear-limits.")
        if provider:
            provider_ids = variant.setdefault("provider_ids", {})
            entry = provider_ids.get(provider)
            if entry is None:
                return False
            if isinstance(entry, list):
                entry = {pid: {} for pid in entry}
                provider_ids[provider] = entry
            entry.setdefault("limits", {}).update(cleaned)
        else:
            variant.setdefault("limits", {}).update(cleaned)

    if "meta" not in data:
        data["meta"] = {}
    data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    storage.save_models_data(config, data)
    return True


def add_variant_fallback(config: AppConfig, model_id: str, variant_id: str, fallback_target: str) -> bool:
    """Add a fallback target to a model variant. Returns False if variant not found.

    Raises ValueError for unknown targets, self-edges, or cycles.
    """
    data = storage.load_models_data(config)
    variant = data.get("models", {}).get(model_id, {}).get("variants", {}).get(variant_id)
    if variant is None:
        return False

    norm_target = normalize_variant_key(fallback_target, data)
    subj_key = f"{model_id}/{variant_id}"
    if norm_target == subj_key:
        raise ValueError("A variant cannot be set as its own fallback.")

    current = variant.get("fallbacks", [])
    if norm_target in current:
        return True
    norm_target = resolve_fallback_target(fallback_target, data)

    proposed = current + [norm_target]
    _check_no_variant_cycle(data, subj_key, proposed)
    variant["fallbacks"] = proposed
    if "meta" not in data:
        data["meta"] = {}
    data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    storage.save_models_data(config, data)
    return True


def remove_variant_fallback(config: AppConfig, model_id: str, variant_id: str, fallback_target: str) -> bool:
    """Remove a fallback target from a model variant. Returns False if variant not found or target missing."""
    data = storage.load_models_data(config)
    variant = data.get("models", {}).get(model_id, {}).get("variants", {}).get(variant_id)
    if variant is None:
        return False

    norm_target = normalize_variant_key(fallback_target, data)
    current = variant.get("fallbacks", [])
    if norm_target in current or fallback_target in current:
        variant["fallbacks"] = [f for f in current if f != norm_target and f != fallback_target]
        if "meta" not in data:
            data["meta"] = {}
        data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        storage.save_models_data(config, data)
        return True
    return False


def clear_variant_fallbacks(config: AppConfig, model_id: str, variant_id: str) -> bool:
    """Clear user-defined fallbacks for a model variant. Returns False if variant not found."""
    data = storage.load_models_data(config)
    variant = data.get("models", {}).get(model_id, {}).get("variants", {}).get(variant_id)
    if variant is None:
        return False

    if "fallbacks" in variant:
        del variant["fallbacks"]
        if "meta" not in data:
            data["meta"] = {}
        data["meta"]["last_updated"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        storage.save_models_data(config, data)
    return True


def get_variant_fallbacks(config: AppConfig, model_id: str | None = None, variant_id: str | None = None) -> dict[str, list[str]]:
    """Return {model/variant: [fallback_targets]} for variants with defined fallbacks."""
    data = storage.load_models_data(config)
    result: dict[str, list[str]] = {}
    for mid, m_info in data.get("models", {}).items():
        if model_id and mid != model_id:
            continue
        for vid, v_info in m_info.get("variants", {}).items():
            if variant_id and vid != variant_id:
                continue
            fb = v_info.get("fallbacks")
            if fb:
                result[f"{mid}/{vid}"] = list(fb)
    return result


def search_aa_candidates(config: AppConfig, query: str) -> List[Dict[str, str]]:
    """Search the raw AA dataset for potential model candidates based on a query."""
    path = get_raw_scores_path(config)
    if not path.exists():
        return []

    try:
        data = json.loads(path.read_text())
        models_list = data.get("data", [])
        query_lower = query.lower().replace(".", "-")
        candidates = []

        for m in models_list:
            slug = m.get("slug", "").lower()
            name = m.get("name", "").lower()

            # Substring match (Highest confidence)
            if query_lower in slug or query_lower in name:
                candidates.append({"slug": m.get("slug"), "name": m.get("name")})
                continue

            # Fuzzy match (Slightly lower confidence)
            slug_ratio = difflib.SequenceMatcher(None, query_lower, slug).ratio()
            name_ratio = difflib.SequenceMatcher(None, query_lower, name).ratio()
            if max(slug_ratio, name_ratio) > 0.6:
                candidates.append({"slug": m.get("slug"), "name": m.get("name")})

        # Remove duplicates and sort
        seen = set()
        unique_candidates = []
        for c in candidates:
            if c["slug"] and c["slug"] not in seen:
                unique_candidates.append(c)
                seen.add(c["slug"])

        return unique_candidates
    except Exception:
        return []

def discover_provider_ids(config: AppConfig, model_id: str, variant_slugs: List[Tuple[str, str]], provider: str | None = None) -> List[Dict[str, Any]]:
    """Discover potential provider IDs for multiple model variants using AA + string approach."""
    matches = []

    # 1. AA-First Match for all variants
    aa_matches = _match_via_aa_multi(config, variant_slugs)
    for m in aa_matches:
        matches.append({
            "provider": m["provider"],
            "provider_id": m["provider_id"],
            "method": "aa",
            "score": 1.0,
            "variant_id": m["variant_id"],
            "aa_name": m.get("aa_name")
        })

    # 2. String-Based Match
    string_matches = _match_via_string(config, model_id, provider)
    for m in string_matches:
        # Avoid duplicating AA matches
        if not any(match["provider_id"] == m["provider_id"] for match in matches):
            matches.append({
                "provider": m["provider"],
                "provider_id": m["provider_id"],
                "method": "string",
                "score": m["score"],
                "variant_id": "standard" # Default for string matches
            })

    return matches

def _match_via_aa_multi(config: AppConfig, variant_slugs: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
    """Match multiple slugs to providers in the AA dataset."""
    path = get_raw_scores_path(config)
    if not path.exists():
        return []

    try:
        data = json.loads(path.read_text())
        models_list = data.get("data", [])
        results = []

        for var_id, slug in variant_slugs:
            if not slug:
                continue

            # Find the AA model entry for this slug
            for m in models_list:
                if m.get("slug") == slug:
                    providers = m.get("providers", []) or m.get("deployments", [])
                    # Use a representative model_id for sanity checking (approximate from slug)
                    model_keywords = set(slug.lower().split("-"))

                    for p in providers:
                        pid = p.get("id", "").lower()
                        if not pid:
                            continue

                        pid_keywords = set(pid.replace("/", " ").replace("_", " ").replace(".", "-").split("-"))
                        if model_keywords & pid_keywords:
                            results.append({
                                "provider": p.get("provider", "unknown"),
                                "provider_id": p.get("id"),
                                "variant_id": var_id,
                                "aa_name": m.get("name", "unknown"),
                                "ttft": m.get("median_time_to_first_token_seconds"),
                                "tps": m.get("median_output_tokens_per_second"),
                            })
                    break # Found the model for this slug
        return results
    except Exception:
        return []

def _match_via_string(config: AppConfig, model_id: str, provider: str | None = None) -> List[Dict[str, Any]]:
    """Match via string similarity across provider caches, prioritizing substring matches."""
    provider_paths = {
        "openrouter": get_free_models_path(config),
        "nvidia": get_nvidia_models_path(config),
        "ollama": get_ollama_models_path(config),
        "gemini": get_gemini_models_path(config),
        "huggingface": get_huggingface_models_path(config),
    }

    matches = []
    model_id_lower = model_id.lower().replace(".", "-")

    for p_name, path in provider_paths.items():
        if provider and p_name != provider:
            continue

        if not path.exists():
            continue

        try:
            data = json.loads(path.read_text())
            models_list = data.get("models", [])
            for m in models_list:
                mid = m.get("id", "").lower()
                name = m.get("name", "").lower()

                # Normalize dots for comparison (provider IDs use dots, AA slugs use hyphens)
                mid_norm = mid.replace(".", "-")
                name_norm = name.replace(".", "-")

                # 1. Substring Match (Highest Confidence)
                if model_id_lower in mid_norm or model_id_lower in name_norm:
                    matches.append({
                        "provider": p_name,
                        "provider_id": m.get("id", ""),
                        "score": 1.0
                    })
                    continue

                # 2. Fuzzy Match on stripped ID
                # Remove common provider prefixes to get a better ratio
                stripped_id = mid.split("/")[-1]
                stripped_id_norm = stripped_id.replace(".", "-")
                score_id = difflib.SequenceMatcher(None, model_id_lower, stripped_id_norm).ratio()
                score_name = difflib.SequenceMatcher(None, model_id_lower, name_norm).ratio()
                best_score = max(score_id, score_name)

                if best_score > 0.6:
                    matches.append({
                        "provider": p_name,
                        "provider_id": m.get("id", ""),
                        "score": best_score
                    })
        except Exception:
            continue

    # Sort by score descending
    return sorted(matches, key=lambda x: x["score"], reverse=True)
