"""Tests for the scoped model-list scan (domain/model_scan.py)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from model_manager.config import AppConfig
from model_manager.domain import blocks, discovery, model_scan, providers


def _write_models(data_dir: Path, variants: dict) -> None:
    """Write a models.json with one model holding the given variants."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "models.json").write_text(json.dumps({
        "meta": {},
        "models": {
            "m": {
                "display_name": "M",
                "family": "x",
                "default_variant": "standard",
                "variants": variants,
            },
        },
    }))


def _write_cache(data_dir: Path, filename: str, ids: list[str]) -> None:
    (data_dir / filename).write_text(json.dumps({
        "count": len(ids),
        "fetched_at": "2026-11-21T00:00:00Z",
        "models": [{"id": i} for i in ids],
    }))


@pytest.fixture
def cfg(tmp_path: Path) -> AppConfig:
    """Config with a fast scan loop (no inter-cycle delay)."""
    return AppConfig(data_dir=tmp_path, scan_frequency=0, scan_count=2)


class TestResolveTargets:
    def test_intersects_fetch_cache(self, cfg: AppConfig, tmp_path: Path):
        _write_models(tmp_path, {
            "standard": {
                "aa_slug": None,
                "provider_ids": {"nvidia": {"org/a": {}, "org/stale": {}}},
            },
        })
        _write_cache(tmp_path, "nvidia_available_models.json", ["org/a"])

        targets, warnings = model_scan.resolve_targets(cfg)

        assert targets == {"nvidia": ["org/a"]}
        assert any("1 mapped id(s) absent from fetch cache" in w for w in warnings)

    def test_missing_cache_skips_provider_without_raising(self, cfg: AppConfig, tmp_path: Path):
        _write_models(tmp_path, {
            "standard": {
                "aa_slug": None,
                "provider_ids": {"nvidia": {"org/a": {}}, "ollama": {"qwen": {}}},
            },
        })
        _write_cache(tmp_path, "ollama_available_models.json", ["qwen"])

        targets, warnings = model_scan.resolve_targets(cfg)

        assert targets == {"ollama": ["qwen"]}
        assert any("nvidia: fetch cache missing" in w for w in warnings)

    def test_exclusions_skipped_by_default(self, cfg: AppConfig, tmp_path: Path):
        _write_models(tmp_path, {
            "standard": {
                "aa_slug": None,
                "include_in_litellm": False,
                "provider_ids": {"nvidia": {"org/hidden-variant": {}}},
            },
            "provider-excluded": {
                "aa_slug": None,
                "provider_ids": {
                    "nvidia": {"org/hidden-provider": {}, "include_in_litellm": False},
                    "ollama": {"kept": {}},
                },
            },
        })
        _write_cache(tmp_path, "nvidia_available_models.json", ["org/hidden-variant", "org/hidden-provider"])
        _write_cache(tmp_path, "ollama_available_models.json", ["kept"])

        targets, _warnings = model_scan.resolve_targets(cfg)
        assert targets == {"ollama": ["kept"]}

        targets, _warnings = model_scan.resolve_targets(cfg, include_excluded=True)
        assert targets == {
            "nvidia": ["org/hidden-variant", "org/hidden-provider"],
            "ollama": ["kept"],
        }

    def test_metadata_keys_never_become_targets(self, cfg: AppConfig, tmp_path: Path):
        _write_models(tmp_path, {
            "standard": {
                "aa_slug": None,
                "provider_ids": {
                    "nvidia": {
                        "org/a": {},
                        "limits": {"rpm": 5},
                        "include_in_litellm": True,
                    },
                },
            },
        })
        _write_cache(tmp_path, "nvidia_available_models.json", ["org/a", "limits"])

        targets, _warnings = model_scan.resolve_targets(cfg)

        assert targets == {"nvidia": ["org/a"]}

    def test_duplicate_pids_deduped_in_order(self, cfg: AppConfig, tmp_path: Path):
        _write_models(tmp_path, {
            "standard": {"aa_slug": None, "provider_ids": {"nvidia": {"org/a": {}}}},
            "other": {"aa_slug": None, "provider_ids": {"nvidia": {"org/a": {}, "org/b": {}}}},
        })
        _write_cache(tmp_path, "nvidia_available_models.json", ["org/b", "org/a"])

        targets, _warnings = model_scan.resolve_targets(cfg)

        assert targets == {"nvidia": ["org/a", "org/b"]}

    def test_provider_and_substring_filters(self, cfg: AppConfig, tmp_path: Path):
        _write_models(tmp_path, {
            "standard": {
                "aa_slug": None,
                "provider_ids": {
                    "nvidia": {"org/alpha": {}, "org/beta": {}},
                    "ollama": {"alpha-local": {}},
                },
            },
        })
        _write_cache(tmp_path, "nvidia_available_models.json", ["org/alpha", "org/beta"])
        _write_cache(tmp_path, "ollama_available_models.json", ["alpha-local"])

        targets, _warnings = model_scan.resolve_targets(cfg, provider_names=["NVIDIA"])
        assert targets == {"nvidia": ["org/alpha", "org/beta"]}

        targets, _warnings = model_scan.resolve_targets(cfg, filter_str="ALPHA")
        assert targets == {"nvidia": ["org/alpha"], "ollama": ["alpha-local"]}

    def test_unknown_provider_warns(self, cfg: AppConfig, tmp_path: Path):
        _write_models(tmp_path, {
            "standard": {"aa_slug": None, "provider_ids": {"nvidia": {"org/a": {}}}},
        })
        _write_cache(tmp_path, "nvidia_available_models.json", ["org/a"])

        targets, warnings = model_scan.resolve_targets(cfg, provider_names=["bogus"])

        assert targets == {}
        assert any("bogus: unknown provider" in w for w in warnings)


class TestRunModelScan:
    def _patch_scan(self, monkeypatch, result_for=None):
        def fake_scan_models(provider_id, api_key, model_ids, concurrency=10,
                             delay_between_models_ms=0, debug=False):
            return {
                mid: result_for(mid) if result_for else discovery.PingResult(
                    status="up", latency_ms=100.0, code="200"
                )
                for mid in model_ids
            }

        monkeypatch.setattr(discovery, "scan_models", fake_scan_models)
        monkeypatch.setattr(model_scan.auth, "get_secret", lambda name: "key", raising=False)

    def test_writes_doc_models_json_and_releases_ledger(
        self, cfg: AppConfig, tmp_path: Path, monkeypatch
    ):
        _write_models(tmp_path, {
            "standard": {"aa_slug": None, "provider_ids": {"nvidia": {"org/a": {}}}},
            "unmapped": {"aa_slug": None, "provider_ids": {"nvidia": {"org/other": {}}}},
        })
        self._patch_scan(monkeypatch)

        summary = model_scan.run_model_scan(cfg, {"nvidia": ["org/a"]}, max_scans=2)

        assert summary["scanned"] == 1
        assert summary["cycles"] == 2
        assert summary["up"] == 1

        doc = json.loads((tmp_path / "model_scan.json").read_text())
        assert doc["metadata"]["scanned"] == 1
        assert doc["metadata"]["cycles"] == 2
        assert doc["metadata"]["providers"] == ["nvidia"]
        entry = doc["providers"]["nvidia"]["models"]["org/a"]
        assert entry["summary"]["assessment"] == "Good"
        assert entry["summary"]["availability"] == 1.0
        assert len(entry["history"]) == 2

        models_data = json.loads((tmp_path / "models.json").read_text())
        variants = models_data["models"]["m"]["variants"]
        scanned = variants["standard"]["provider_ids"]["nvidia"]["org/a"]
        assert scanned["assessment"] == "Good"
        assert scanned["availability"] == 1.0
        assert scanned["avg_latency"] == 100.0
        assert scanned["scan_timestamp"]
        assert "scan_timestamp" not in variants["unmapped"]["provider_ids"]["nvidia"]["org/other"]
        assert blocks.load_ledger(cfg) == {}

    def test_unhealthy_result_blocks_ledger(self, cfg: AppConfig, tmp_path: Path, monkeypatch):
        _write_models(tmp_path, {
            "standard": {"aa_slug": None, "provider_ids": {"nvidia": {"org/a": {}}}},
        })
        self._patch_scan(
            monkeypatch,
            result_for=lambda mid: discovery.PingResult(
                status="unauthorized", latency_ms=12.0, code="401"
            ),
        )

        summary = model_scan.run_model_scan(cfg, {"nvidia": ["org/a"]}, max_scans=1)

        assert summary["up"] == 0
        ledger = blocks.load_ledger(cfg)
        entry = ledger["provider:nvidia/org/a"]
        assert entry["source"] == "scan"
        assert "Unauthorized" in entry["reason"]

    def test_empty_targets_write_nothing(self, cfg: AppConfig, tmp_path: Path):
        summary = model_scan.run_model_scan(cfg, {})

        assert summary["scanned"] == 0
        assert summary["path"] is None
        assert not (tmp_path / "model_scan.json").exists()

    def test_missing_api_key_raises(self, cfg: AppConfig, tmp_path: Path, monkeypatch):
        _write_models(tmp_path, {
            "standard": {"aa_slug": None, "provider_ids": {"nvidia": {"org/a": {}}}},
        })
        monkeypatch.setattr(model_scan.auth, "get_secret", lambda name: None, raising=False)

        with pytest.raises(RuntimeError, match="NVIDIA_API_KEY"):
            model_scan.run_model_scan(cfg, {"nvidia": ["org/a"]}, max_scans=1)

    def test_incremental_save_survives_interrupt(self, cfg: AppConfig, tmp_path: Path, monkeypatch):
        _write_models(tmp_path, {
            "standard": {"aa_slug": None, "provider_ids": {"nvidia": {"org/a": {}}}},
        })
        calls = {"n": 0}

        def fake_scan_models(provider_id, api_key, model_ids, concurrency=10,
                             delay_between_models_ms=0, debug=False):
            if provider_id == "ollama":
                raise KeyboardInterrupt
            return {mid: discovery.PingResult(status="up", latency_ms=5.0, code="200") for mid in model_ids}

        monkeypatch.setattr(discovery, "scan_models", fake_scan_models)
        monkeypatch.setattr(model_scan.auth, "get_secret", lambda name: "key", raising=False)

        with pytest.raises(KeyboardInterrupt):
            model_scan.run_model_scan(
                cfg, {"nvidia": ["org/a"], "ollama": ["kept"]}, max_scans=1
            )

        doc = json.loads((tmp_path / "model_scan.json").read_text())
        assert list(doc["providers"]) == ["nvidia"]


class TestSummarizeHistory:
    def test_unsupported_excluded_from_availability(self):
        history = {
            "m": [
                discovery.PingResult(status="up", latency_ms=100.0, code="200"),
                discovery.PingResult(status="unsupported", latency_ms=5.0, code="400"),
            ],
        }

        summaries = providers.summarize_history(history)

        assert summaries["m"]["availability"] == 1.0
        assert summaries["m"]["assessment"] == "Good"

    def test_no_results_is_unknown(self):
        summaries = providers.summarize_history({"m": []})

        assert summaries["m"]["availability"] == 0
        assert summaries["m"]["assessment"] == "Unknown"
