"""Tests for multi-provider score ingestion, migration, and synchronization."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from model_manager.config import AppConfig
from model_manager.domain import scores


def _aa_payload(slug: str = "model-1", score: float = 80) -> dict:
    return {
        "data": [{
            "slug": slug,
            "name": slug.replace("-", " ").title(),
            "performance": {
                "median_time_to_first_token_seconds": 0.7,
                "median_output_tokens_per_second": 55.5,
            },
            "evaluations": {
                "artificial_analysis_intelligence_index": score,
                "artificial_analysis_coding_index": None,
                "artificial_analysis_agentic_index": None,
            },
        }]
    }


def _bl_bucket(slug: str = "model-1-bl", score: float = 65) -> dict:
    return {
        "meta": {"total_models": 1, "skipped_estimated": 1, "ranking_mode": "bench-align-v5"},
        "models": {slug: {
            "name": "Model One", "creator": "Acme", "score": score,
            "evidence": "supported", "ranking_mode": "bench-align-v5",
        }},
    }


def _mock_page(payload: dict) -> MagicMock:
    response = MagicMock()
    response.read.return_value = json.dumps(payload).encode()
    response.__enter__.return_value = response
    return response


def test_process_aa_data_uses_score_and_performance(mock_config):
    processed = scores.process_aa_data(_aa_payload())
    entry = processed["models"]["model-1"]
    assert entry["score"] == 80
    assert entry["performance"] == {"ttft": 0.7, "tps": 55.5}
    assert "intelligence" not in entry
    assert "coding" not in entry
    assert "agentic" not in entry
    assert processed["meta"]["total_models"] == 1


def test_process_aa_data_legacy_performance_shape(mock_config):
    payload = _aa_payload()
    model = payload["data"][0]
    model["median_time_to_first_token_seconds"] = 0.5
    model["median_output_tokens_per_second"] = 100.0
    del model["performance"]
    processed = scores.process_aa_data(payload)
    assert processed["models"]["model-1"]["performance"] == {"ttft": 0.5, "tps": 100.0}


def test_process_aa_data_merges_only_aa(mock_config):
    scores.save_provider_scores(mock_config, "BL", _bl_bucket())
    scores.process_aa_data(_aa_payload(), mock_config)
    data = scores.load_scores_data(mock_config)
    assert data["schema_version"] == 2
    assert set(data["providers"]) == {"AA", "BL"}
    assert data["providers"]["AA"]["models"]["model-1"]["score"] == 80
    assert data["providers"]["BL"]["models"]["model-1-bl"]["score"] == 65


def test_fetch_aa_data_success(mock_config):
    with patch("urllib.request.urlopen", return_value=_mock_page({"data": []})):
        result = scores.fetch_aa_data("fake-key", mock_config)
    assert result == {"data": []}
    assert (mock_config.data_dir / "aa_raw_response.json").exists()


def test_fetch_aa_data_failure_writes_nothing(mock_config):
    with patch("urllib.request.urlopen", side_effect=Exception("Network error")):
        assert scores.fetch_aa_data("fake-key", mock_config) is None
    assert not (mock_config.data_dir / "aa_raw_response.json").exists()


def test_fetch_aa_data_paginates_and_combines(mock_config):
    page1 = {"data": [{"slug": "a"}], "pagination": {"has_more": True}, "tier": "free"}
    page2 = {"data": [{"slug": "b"}], "pagination": {"has_more": False}, "tier": "free"}
    with patch("urllib.request.urlopen", side_effect=[_mock_page(page1), _mock_page(page2)]):
        result = scores.fetch_aa_data("fake-key", mock_config)
    assert [model["slug"] for model in result["data"]] == ["a", "b"]
    assert result["tier"] == "free"
    saved = json.loads((mock_config.data_dir / "aa_raw_response.json").read_text())
    assert [model["slug"] for model in saved["data"]] == ["a", "b"]


def test_fetch_aa_data_partial_failure_writes_nothing(mock_config):
    page1 = {"data": [{"slug": "a"}], "pagination": {"has_more": True}}
    with patch("urllib.request.urlopen", side_effect=[_mock_page(page1), Exception("boom")]):
        assert scores.fetch_aa_data("fake-key", mock_config) is None
    assert not (mock_config.data_dir / "aa_raw_response.json").exists()


def test_legacy_cache_migrates_with_backup_and_preserves_bl(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    path = tmp_path / "model_scores.json"
    legacy = {
        "meta": {"source": "Artificial Analysis API v2"},
        "models": {"old": {
            "name": "Old", "last_synced": "yesterday",
            "scores": {"intelligence": 40, "coding": 90, "agentic": 80, "ttft": 0.4, "tps": 50},
        }},
    }
    path.write_text(json.dumps(legacy))
    loaded = scores.load_scores_data(cfg)
    entry = loaded["providers"]["AA"]["models"]["old"]
    assert entry["score"] == 40
    assert entry["performance"] == {"ttft": 0.4, "tps": 50}

    scores.save_provider_scores(cfg, "BL", _bl_bucket())
    data = json.loads(path.read_text())
    assert data["providers"]["AA"]["models"]["old"]["score"] == 40
    assert data["providers"]["BL"]["models"]["model-1-bl"]["score"] == 65
    backups = list(tmp_path.glob("model_scores.json.pre-provider-v2-*.bak"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text()) == legacy


def test_sync_merges_providers_and_migrates_variant_once(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    scores.save_provider_scores(cfg, "AA", scores.process_aa_data(_aa_payload("aa-1", 40)))
    scores.save_provider_scores(cfg, "BL", _bl_bucket("bl-1", 70))
    models_path = tmp_path / "models.json"
    legacy_models = {"meta": {}, "models": {"m": {"variants": {"standard": {
        "aa_slug": "aa-1", "bl_slug": "bl-1", "provider_ids": {},
        "scores": {"intelligence": 1, "coding": 2, "agentic": 3, "ttft": 9, "tps": 9},
    }}}}}
    models_path.write_text(json.dumps(legacy_models))

    assert scores.sync_scores_to_models(cfg) == 1
    saved = json.loads(models_path.read_text())
    variant = saved["models"]["m"]["variants"]["standard"]
    assert variant["scores"] == {"AA": 40, "BL": 70}
    assert variant["performance"] == {"ttft": 0.7, "tps": 55.5}
    assert len(list(tmp_path.glob("models.json.pre-provider-v2-*.bak"))) == 1
    assert scores.sync_scores_to_models(cfg) == 0


def test_sync_also_migrates_legacy_cache_before_models(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    legacy = {
        "meta": {"source": "Artificial Analysis API v2"},
        "models": {"aa-1": {"name": "One", "scores": {"intelligence": 40, "ttft": 0.7, "tps": 55}}},
    }
    (tmp_path / "model_scores.json").write_text(json.dumps(legacy))
    (tmp_path / "models.json").write_text(json.dumps({"models": {"m": {"variants": {"v": {
        "aa_slug": "aa-1", "scores": {"intelligence": 40, "ttft": 0.7, "tps": 55},
    }}}}}))
    assert scores.sync_scores_to_models(cfg) == 1
    data = json.loads((tmp_path / "model_scores.json").read_text())
    assert data["schema_version"] == 2
    assert data["providers"]["AA"]["models"]["aa-1"]["score"] == 40
    assert len(list(tmp_path.glob("model_scores.json.pre-provider-v2-*.bak"))) == 1
    assert scores.sync_scores_to_models(cfg) == 0


def test_sync_clears_only_bl_when_support_is_lost(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    scores.save_provider_scores(cfg, "AA", scores.process_aa_data(_aa_payload("aa-1", 40)))
    scores.save_provider_scores(cfg, "BL", _bl_bucket("bl-1", 70))
    (tmp_path / "models.json").write_text(json.dumps({"models": {"m": {"variants": {"v": {
        "aa_slug": "aa-1", "bl_slug": "bl-1", "scores": {"AA": 40, "BL": 70},
    }}}}}))
    scores.save_provider_scores(cfg, "BL", {"meta": {"total_models": 0}, "models": {}})
    assert scores.sync_scores_to_models(cfg) == 1
    variant = json.loads((tmp_path / "models.json").read_text())["models"]["m"]["variants"]["v"]
    assert variant["scores"] == {"AA": 40}


def test_sync_requires_file_and_does_not_touch_models_on_corruption(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    with pytest.raises(RuntimeError, match="not found"):
        scores.sync_scores_to_models(cfg)
    (tmp_path / "model_scores.json").write_text("not json")
    models_path = tmp_path / "models.json"
    models_path.write_text('{"models": {}}')
    before = models_path.read_text()
    with pytest.raises(RuntimeError, match="corrupted"):
        scores.sync_scores_to_models(cfg)
    assert models_path.read_text() == before


def test_fetch_default_attempts_both_and_merges(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    with patch("model_manager.domain.scores.get_api_key", return_value="k"), \
         patch("model_manager.domain.scores.fetch_aa_data", return_value=_aa_payload()), \
         patch("model_manager.domain.scores.benchlm.fetch_bl_data", return_value={"processed": _bl_bucket()}):
        results = scores.fetch_selected_scores(cfg)
    assert set(results) == {"AA", "BL"}
    assert all(result["success"] for result in results.values())
    assert set(scores.load_scores_data(cfg)["providers"]) == {"AA", "BL"}


def test_fetch_failure_does_not_block_other_provider(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    with patch("model_manager.domain.scores.get_api_key", return_value="k"), \
         patch("model_manager.domain.scores.fetch_aa_data", return_value=None), \
         patch("model_manager.domain.scores.benchlm.fetch_bl_data", return_value={"processed": _bl_bucket()}):
        results = scores.fetch_selected_scores(cfg, "all")
    assert results["AA"]["success"] is False
    assert results["BL"]["success"] is True
    assert scores.list_provider_scores(cfg, "BL")["model-1-bl"]["score"] == 65


def test_fetch_bl_only_does_not_require_aa_key(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    with patch("model_manager.domain.scores.get_api_key", side_effect=AssertionError("AA key requested")), \
         patch("model_manager.domain.scores.benchlm.fetch_bl_data", return_value={"processed": _bl_bucket()}):
        results = scores.fetch_selected_scores(cfg, "bl")
    assert set(results) == {"BL"}
    assert results["BL"]["success"] is True
