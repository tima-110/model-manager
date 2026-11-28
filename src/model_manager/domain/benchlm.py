"""BenchLM public leaderboard ingestion and candidate search."""
from __future__ import annotations

import difflib
import hashlib
import json
import sys
import urllib.request
from datetime import datetime, timezone
from typing import Any

from model_manager.config import AppConfig, get_bl_manifest_path, get_raw_bl_scores_path
from model_manager.domain import storage
from model_manager.domain.scoring import numeric_score

BL_LEADERBOARD_URL = "https://benchlm.ai/data/leaderboard.json"
BL_MANIFEST_URL = "https://benchlm.ai/data/manifest.json"
BL_ATTRIBUTION = "Data from BenchLM.ai"


class BenchLMError(RuntimeError):
    """Raised when a BenchLM export does not satisfy its public contract."""


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "model-manager/1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def _manifest_checksum(manifest: dict, leaderboard_bytes: bytes) -> None:
    if manifest.get("schemaVersion") != "benchlm-export-manifest/v1":
        raise BenchLMError("Unsupported BenchLM manifest schema")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise BenchLMError("BenchLM manifest is missing its files list")
    record = next((item for item in files if isinstance(item, dict) and item.get("name") == "leaderboard.json"), None)
    expected = record.get("sha256") if record else None
    if not isinstance(expected, str) or len(expected) != 64:
        raise BenchLMError("BenchLM manifest has no leaderboard SHA-256")
    actual = hashlib.sha256(leaderboard_bytes).hexdigest()
    if actual != expected:
        raise BenchLMError(f"BenchLM leaderboard checksum mismatch: expected {expected}, got {actual}")


def process_bl_data(
    leaderboard: dict,
    manifest: dict,
    leaderboard_bytes: bytes | None = None,
) -> dict:
    """Validate a complete export and return the processed BL provider bucket."""
    if not isinstance(leaderboard, dict) or leaderboard.get("schemaVersion") != "1.0":
        raise BenchLMError("Unsupported BenchLM leaderboard schema")
    if leaderboard_bytes is not None:
        _manifest_checksum(manifest, leaderboard_bytes)
    items = leaderboard.get("items")
    if not isinstance(items, list) or not items:
        raise BenchLMError("BenchLM leaderboard items must be a non-empty list")
    root_mode = leaderboard.get("rankingMode")
    data_version = leaderboard.get("dataVersion")
    if not isinstance(root_mode, str) or not root_mode:
        raise BenchLMError("BenchLM leaderboard is missing rankingMode")
    if not isinstance(data_version, str) or not data_version:
        raise BenchLMError("BenchLM leaderboard is missing dataVersion")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    models: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    estimated = 0
    ineligible = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise BenchLMError(f"BenchLM item {index} is not an object")
        slug = item.get("canonicalModelKey")
        if not isinstance(slug, str) or not slug.strip():
            raise BenchLMError(f"BenchLM item {index} has no canonicalModelKey")
        if slug in seen:
            raise BenchLMError(f"Duplicate BenchLM canonicalModelKey: {slug}")
        seen.add(slug)
        evidence = item.get("evidenceStatus")
        if evidence not in ("supported", "estimated"):
            raise BenchLMError(f"Unknown BenchLM evidenceStatus for {slug}: {evidence!r}")
        eligible = item.get("rankingEligible")
        if not isinstance(eligible, bool):
            raise BenchLMError(f"BenchLM rankingEligible must be boolean for {slug}")
        mode = item.get("rankingMode")
        if mode != root_mode:
            raise BenchLMError(f"BenchLM rankingMode mismatch for {slug}: {mode!r} != {root_mode!r}")
        if evidence == "estimated":
            estimated += 1
        if not eligible:
            ineligible += 1
            continue
        if evidence != "supported":
            continue
        score = numeric_score(item.get("score"))
        if score is None:
            raise BenchLMError(f"BenchLM Supported score is missing or invalid for {slug}")
        models[slug] = {
            "name": item.get("model") or slug,
            "creator": item.get("creator"),
            "source_slug": item.get("slug"),
            "score": score,
            "rank": item.get("rank"),
            "evidence": evidence,
            "ranking_mode": mode,
            "score_interval90": item.get("scoreInterval90"),
            "score_confidence": item.get("scoreConfidence"),
            "url": item.get("url"),
            "last_synced": now,
        }

    if not models:
        raise BenchLMError("BenchLM export contains no eligible Supported scores")
    return {
        "meta": {
            "last_updated": now,
            "source": BL_LEADERBOARD_URL,
            "schema_version": leaderboard["schemaVersion"],
            "total_models": len(models),
            "input_models": len(items),
            "skipped_estimated": estimated,
            "skipped_ineligible": ineligible,
            "data_version": data_version,
            "generated_at": leaderboard.get("generatedAt"),
            "source_last_updated": leaderboard.get("sourceLastUpdated"),
            "ranking_mode": root_mode,
            "attribution": leaderboard.get("attribution") or BL_ATTRIBUTION,
            "license": leaderboard.get("license"),
            "license_url": leaderboard.get("licenseUrl"),
            "terms_url": leaderboard.get("termsUrl"),
            "manifest_data_version": manifest.get("dataVersion"),
        },
        "models": models,
    }


def fetch_bl_data(config: AppConfig) -> dict | None:
    """Fetch and validate BenchLM exports, writing no partial raw files."""
    try:
        leaderboard_bytes = _download(BL_LEADERBOARD_URL)
        manifest_bytes = _download(BL_MANIFEST_URL)
        leaderboard = json.loads(leaderboard_bytes.decode("utf-8"))
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        processed = process_bl_data(leaderboard, manifest, leaderboard_bytes)
    except Exception as exc:
        print(f"Error fetching BL data: {exc}", file=sys.stderr)
        return None

    # The exact downloaded bytes are retained for provenance/debugging. Both
    # writes happen only after the complete export and checksum have passed.
    storage.atomic_write_text(get_raw_bl_scores_path(config), leaderboard_bytes.decode("utf-8"))
    storage.atomic_write_text(get_bl_manifest_path(config), manifest_bytes.decode("utf-8"))
    return {"leaderboard": leaderboard, "manifest": manifest, "processed": processed}


def _normalized_name(value: Any) -> str:
    text = str(value or "").lower().replace(".", "-")
    return "-".join("".join(char if char.isalnum() else " " for char in text).split())


def search_bl_candidates(config: AppConfig, query: str, creator: str | None = None) -> list[dict]:
    """Suggest Supported BL mappings without automatically accepting them."""
    from model_manager.domain import scores

    entries = scores.list_provider_scores(config, "BL")
    query_norm = _normalized_name(query)
    creator_norm = _normalized_name(creator)
    candidates: list[dict] = []
    for slug, entry in entries.items():
        slug_norm = _normalized_name(slug)
        name_norm = _normalized_name(entry.get("name"))
        if query_norm and (query_norm in slug_norm or query_norm in name_norm):
            match = 1.0
        else:
            match = max(
                difflib.SequenceMatcher(None, query_norm, slug_norm).ratio(),
                difflib.SequenceMatcher(None, query_norm, name_norm).ratio(),
            )
        if match <= 0.6:
            continue
        entry_creator = _normalized_name(entry.get("creator"))
        if creator_norm and entry_creator and (creator_norm in entry_creator or entry_creator in creator_norm):
            match = min(1.0, match + 0.05)
        candidates.append({
            "slug": slug,
            "name": entry.get("name") or slug,
            "creator": entry.get("creator"),
            "score": entry.get("score"),
            "match_score": match,
        })
    return sorted(
        candidates,
        key=lambda item: (-item["match_score"], -(numeric_score(item["score"]) or 0), item["slug"]),
    )
