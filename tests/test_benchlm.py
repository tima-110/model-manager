"""Tests for BenchLM export validation and Supported-score ingestion."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from model_manager.config import AppConfig
from model_manager.domain import benchlm, scores


def _export() -> tuple[dict, bytes, dict]:
    leaderboard = {
        "schemaVersion": "1.0",
        "rankingMode": "bench-align-v5",
        "dataVersion": "sha256:data",
        "generatedAt": "2026-11-28T00:00:00Z",
        "sourceLastUpdated": "November 27, 2026",
        "license": "CC BY-NC 4.0",
        "attribution": "Data from BenchLM.ai",
        "items": [
            {
                "canonicalModelKey": "gemma-4-31b", "slug": "gemma-4-31b",
                "model": "Gemma 4 31B", "creator": "Google", "score": 45.3,
                "rank": 2, "evidenceStatus": "supported", "rankingEligible": True,
                "rankingMode": "bench-align-v5", "scoreInterval90": {"lower": 40, "upper": 50},
            },
            {
                "canonicalModelKey": "acme-reasoner", "slug": "acme-reasoner",
                "model": "Acme Reasoner", "creator": "Acme", "score": 60,
                "rank": 1, "evidenceStatus": "supported", "rankingEligible": True,
                "rankingMode": "bench-align-v5",
            },
            {
                "canonicalModelKey": "estimated-model", "model": "Estimated", "score": 99,
                "evidenceStatus": "estimated", "rankingEligible": True,
                "rankingMode": "bench-align-v5",
            },
        ],
    }
    raw = json.dumps(leaderboard).encode()
    manifest = {
        "schemaVersion": "benchlm-export-manifest/v1",
        "dataVersion": "sha256:manifest",
        "files": [{"name": "leaderboard.json", "sha256": hashlib.sha256(raw).hexdigest()}],
    }
    return leaderboard, raw, manifest


def test_process_filters_supported_and_retains_provenance():
    leaderboard, raw, manifest = _export()
    processed = benchlm.process_bl_data(leaderboard, manifest, raw)
    assert processed["meta"]["total_models"] == 2
    assert processed["meta"]["input_models"] == 3
    assert processed["meta"]["skipped_estimated"] == 1
    assert processed["meta"]["ranking_mode"] == "bench-align-v5"
    assert processed["meta"]["data_version"] == "sha256:data"
    assert processed["meta"]["manifest_data_version"] == "sha256:manifest"
    assert set(processed["models"]) == {"gemma-4-31b", "acme-reasoner"}
    entry = processed["models"]["gemma-4-31b"]
    assert entry["score"] == 45.3
    assert entry["evidence"] == "supported"
    assert entry["score_interval90"] == {"lower": 40, "upper": 50}


def test_process_rejects_checksum_mismatch():
    leaderboard, raw, manifest = _export()
    manifest["files"][0]["sha256"] = "0" * 64
    with pytest.raises(benchlm.BenchLMError, match="checksum mismatch"):
        benchlm.process_bl_data(leaderboard, manifest, raw)


def test_process_rejects_duplicate_identities():
    leaderboard, raw, manifest = _export()
    leaderboard["items"].append(dict(leaderboard["items"][0]))
    raw = json.dumps(leaderboard).encode()
    manifest["files"][0]["sha256"] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(benchlm.BenchLMError, match="Duplicate"):
        benchlm.process_bl_data(leaderboard, manifest, raw)


@pytest.mark.parametrize("bad_score", [None, True, "45.3", float("nan")])
def test_process_rejects_invalid_supported_scores(bad_score):
    leaderboard, raw, manifest = _export()
    leaderboard["items"][0]["score"] = bad_score
    with pytest.raises(benchlm.BenchLMError, match="score is missing or invalid"):
        benchlm.process_bl_data(leaderboard, manifest)


def test_process_rejects_mixed_ranking_modes():
    leaderboard, _, manifest = _export()
    leaderboard["items"][0]["rankingMode"] = "different-mode"
    with pytest.raises(benchlm.BenchLMError, match="rankingMode mismatch"):
        benchlm.process_bl_data(leaderboard, manifest)


def test_fetch_writes_only_complete_valid_exports(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    leaderboard, raw, manifest = _export()
    manifest_raw = json.dumps(manifest).encode()
    with patch("model_manager.domain.benchlm._download", side_effect=[raw, manifest_raw]):
        fetched = benchlm.fetch_bl_data(cfg)
    assert fetched["processed"]["meta"]["total_models"] == 2
    assert (tmp_path / "bl_raw_response.json").read_bytes() == raw
    assert (tmp_path / "bl_manifest.json").read_bytes() == manifest_raw


def test_fetch_failure_writes_no_raw_files(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    leaderboard, raw, manifest = _export()
    manifest["files"][0]["sha256"] = "0" * 64
    with patch("model_manager.domain.benchlm._download", side_effect=[raw, json.dumps(manifest).encode()]):
        assert benchlm.fetch_bl_data(cfg) is None
    assert not (tmp_path / "bl_raw_response.json").exists()
    assert not (tmp_path / "bl_manifest.json").exists()


def test_candidate_search_suggests_but_does_not_write_mapping(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    leaderboard, raw, manifest = _export()
    processed = benchlm.process_bl_data(leaderboard, manifest, raw)
    scores.save_provider_scores(cfg, "BL", processed)
    candidates = benchlm.search_bl_candidates(cfg, "Gemma 4 31B", "Google")
    assert candidates[0]["slug"] == "gemma-4-31b"
    assert candidates[0]["score"] == 45.3
    assert not (tmp_path / "models.json").exists()
