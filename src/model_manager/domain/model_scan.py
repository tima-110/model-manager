"""Scoped health scan for the models mapped in models.json.

Complements the per-provider scans. Those probe every model a provider
lists; this one probes only what the library actually ships: mapped
provider IDs intersected with the provider's fetch cache. Results land in
``data_dir/model_scan.json`` and feed the same availability ledger
(``model_blocks.json``), so provider scans and model scans are peers.

Target selection respects user exclusions by default (variant-level and
provider-level ``include_in_litellm: false``); ``include_excluded`` opts
back in for pre-flight checks of models that are not deployed yet.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List

from model_manager.config import AppConfig
from model_manager.domain import auth, blocks, discovery, models as models_mod, providers, storage

SCAN_FILENAME = "model_scan.json"


def scan_path(config: AppConfig) -> Path:
    """Path of the aggregate model-scan file."""
    return config.data_dir / SCAN_FILENAME


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _registry() -> Dict[str, providers.Provider]:
    """Provider adapters keyed by lowercase provider name."""
    return {p.name.lower(): p for p in providers.list_providers()}


def _cache_ids(
    config: AppConfig,
    provider: providers.Provider,
    warnings: List[str],
) -> set[str] | None:
    """Model IDs from the provider's fetch cache, or None when unavailable."""
    path = provider.path_fn(config)
    if not path.exists():
        warnings.append(
            f"{provider.name.lower()}: fetch cache missing ({path}), run fetch first"
        )
        return None
    try:
        data = json.loads(path.read_text())
    except Exception as e:  # corrupt JSON must not abort a multi-provider scan
        warnings.append(f"{provider.name.lower()}: unreadable fetch cache ({e}), skipped")
        return None
    return {str(m["id"]) for m in (data.get("models") or []) if m.get("id")}


def resolve_targets(
    config: AppConfig,
    *,
    provider_names: List[str] | None = None,
    include_excluded: bool = False,
    filter_str: str | None = None,
) -> tuple[Dict[str, List[str]], List[str]]:
    """Resolve scan targets as ``({provider: [provider_id, ...]}, warnings)``.

    Targets are mapped provider IDs from models.json, de-duplicated in
    models.json order, intersected with the provider's fetch cache so
    models the provider no longer lists are never probed. Excluded
    mappings are skipped unless ``include_excluded`` is set.
    """
    models_data = storage.load_models_data(config)
    registry = _registry()
    wanted = [n.strip().lower() for n in (provider_names or []) if n and n.strip()]

    targets: Dict[str, List[str]] = {}
    seen: Dict[str, set[str]] = {}
    for target in models_mod.iter_mapped_targets(models_data):
        if not include_excluded and not target.include:
            continue
        if wanted and target.provider not in wanted:
            continue
        if filter_str and filter_str.lower() not in target.pid.lower():
            continue
        bucket = seen.setdefault(target.provider, set())
        if target.pid in bucket:
            continue
        bucket.add(target.pid)
        targets.setdefault(target.provider, []).append(target.pid)

    warnings: List[str] = []
    resolved: Dict[str, List[str]] = {}

    for provider_key, pids in targets.items():
        provider = registry.get(provider_key)
        if provider is None:
            warnings.append(f"{provider_key}: no provider adapter, skipped")
            continue
        cache_ids = _cache_ids(config, provider, warnings)
        if cache_ids is None:
            continue
        kept = [pid for pid in pids if pid in cache_ids]
        dropped = len(pids) - len(kept)
        if dropped:
            warnings.append(
                f"{provider_key}: {dropped} mapped id(s) absent from fetch cache, skipped"
            )
        if kept:
            resolved[provider_key] = kept
        else:
            warnings.append(
                f"{provider_key}: no mapped models present in fetch cache, skipped"
            )

    for name in wanted:
        if name in targets or name in resolved:
            continue
        if name in registry:
            warnings.append(f"{name}: no mapped models" + (
                " (all excluded; use --include-excluded)" if not include_excluded else ""
            ))
        else:
            warnings.append(
                f"{name}: unknown provider (known: {', '.join(sorted(registry))})"
            )

    return resolved, warnings


def run_model_scan(
    config: AppConfig,
    targets: Dict[str, List[str]],
    *,
    max_scans: int | None = None,
    debug: bool = False,
    on_provider_start: Callable[[str, int], None] | None = None,
    on_cycle: Callable[[str, int, Dict[str, discovery.PingResult]], None] | None = None,
    on_result: Callable[[str, str, Dict[str, Any]], None] | None = None,
) -> Dict[str, Any]:
    """Probe resolved targets for up to ``max_scans`` cycles per provider.

    Folds assessments into the availability ledger and writes scan status
    back into models.json after each provider, then persists
    ``model_scan.json`` incrementally so an interrupted run keeps finished
    providers. Returns a summary dict; ``doc`` holds the written document.
    """
    registry = _registry()
    cycles_target = max_scans if max_scans is not None else config.scan_count
    timestamp = _stamp()
    doc: Dict[str, Any] = {
        "metadata": {
            "timestamp": timestamp,
            "cycles": 0,
            "scanned": 0,
            "up": 0,
            "empty": 0,
            "providers": [],
        },
        "providers": {},
    }
    summary: Dict[str, Any] = {
        "scanned": 0,
        "up": 0,
        "empty": 0,
        "cycles": 0,
        "providers": [],
        "path": None,
        "doc": doc,
        "models_updated": False,
    }
    if not targets:
        return summary

    for provider_key, pids in targets.items():
        provider = registry[provider_key]
        api_key = auth.get_secret(provider.secret_key)
        if not api_key and provider.name != "OpenRouter":
            raise RuntimeError(f"API key {provider.secret_key} missing from keychain.")
        if on_provider_start is not None:
            on_provider_start(provider.name, len(pids))

        concurrency, delay, cycle_delay = providers.resolve_scan_params(config, provider)
        history: Dict[str, List[discovery.PingResult]] = {pid: [] for pid in pids}
        debug_logs: List[Dict[str, Any]] = []
        cycles_run = 0
        while True:
            cycles_run += 1
            results = discovery.scan_models(
                provider.probe_id, api_key or "", pids,
                concurrency=concurrency, delay_between_models_ms=delay, debug=debug,
            )
            for pid in pids:
                result = results.get(pid)
                if result is None:
                    continue
                history[pid].append(result)
                if debug and result.debug_info:
                    debug_logs.append({
                        "cycle": cycles_run, "model_id": pid, "debug": result.debug_info,
                    })
            if on_cycle is not None:
                on_cycle(provider.name, cycles_run, results)
            if cycles_target > 0 and cycles_run >= cycles_target:
                break
            time.sleep(cycle_delay)

        summaries = providers.summarize_history(history)
        assessments = {pid: s["assessment"] for pid, s in summaries.items()}
        blocks.record_assessment_observations(config, provider.name, assessments)
        if models_mod.update_scan_status(
            config, provider.name, summaries, timestamp=timestamp
        ):
            summary["models_updated"] = True

        doc["providers"][provider_key] = {
            "models": {
                pid: {
                    "history": [vars(r) for r in history[pid]],
                    "summary": summaries[pid],
                }
                for pid in pids
            }
        }

        if debug and debug_logs:
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            debug_path = config.data_dir / f"debug_scan_{provider_key}_{ts}.json"
            debug_path.write_text(json.dumps(
                {
                    "metadata": {
                        "provider": provider.name,
                        "cycles": cycles_run,
                        "timestamp": timestamp,
                    },
                    "logs": debug_logs,
                },
                indent=2,
            ))

        up = sum(1 for pid in pids if summaries[pid]["availability"] > 0)
        empty = sum(
            1 for pid in pids
            if history[pid] and history[pid][-1].status == "empty"
        )
        doc["metadata"]["providers"].append(provider_key)
        doc["metadata"]["scanned"] += len(pids)
        doc["metadata"]["up"] += up
        doc["metadata"]["empty"] += empty
        doc["metadata"]["cycles"] = max(doc["metadata"]["cycles"], cycles_run)
        save_model_scan(config, doc)

        summary["scanned"] += len(pids)
        summary["up"] += up
        summary["empty"] += empty
        summary["cycles"] = max(summary["cycles"], cycles_run)
        summary["providers"].append(provider_key)
        summary["path"] = scan_path(config)

        if on_result is not None:
            for pid in pids:
                on_result(provider.name, pid, summaries[pid])

    return summary


def save_model_scan(config: AppConfig, doc: Dict[str, Any]) -> Path:
    """Write the aggregate scan document to data_dir/model_scan.json."""
    path = scan_path(config)
    path.write_text(json.dumps(doc, indent=2))
    return path


def load_model_scan(config: AppConfig) -> Dict[str, Any] | None:
    """Load model_scan.json, or None when it does not exist or is unreadable."""
    path = scan_path(config)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except Exception:
        return None
