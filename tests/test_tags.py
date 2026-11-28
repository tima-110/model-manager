"""Tests for provider-normalized tier tagging and tag management."""
from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from model_manager.cli import app
from model_manager.config import AppConfig
from model_manager.domain import scoring, tags

runner = CliRunner()


def _write_library(data_dir: Path, models: dict) -> None:
    (data_dir / "models.json").write_text(json.dumps({"meta": {}, "models": models}, indent=2))


def _live_cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        data_dir=tmp_path,
        providers={"acme": {"keys": ["K1"], "litellm_prefix": "acme"}},
    )


def _scored(variants: dict[str, tuple[float | None, float | None]], legs: bool = True) -> dict:
    models = {}
    for key, (aa, bl) in variants.items():
        mid, vid = key.rsplit("/", 1)
        models.setdefault(mid, {
            "display_name": mid, "family": "unknown", "default_variant": "standard", "variants": {},
        })
        provider_scores = {}
        if aa is not None:
            provider_scores["AA"] = aa
        if bl is not None:
            provider_scores["BL"] = bl
        variant = {"aa_slug": None, "bl_slug": None, "scores": provider_scores}
        variant["provider_ids"] = {
            "acme": {f"{mid}-pid": {"assessment": "Good", "availability": 1.0}}
        } if legs else {}
        models[mid]["variants"][vid] = variant
    return {"models": models}


def _config_file(tmp_path: Path, data_dir: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'data_dir = "{data_dir}"\n'
        '[providers.acme]\nkeys = ["K1"]\nlitellm_prefix = "acme"\n'
    )
    return path


def test_normalize_known_ranges_and_available_providers():
    raw = {
        "low": {"AA": 0, "BL": 20},
        "high": {"AA": 100, "BL": 80},
        "aa_only": {"AA": 50},
        "bl_only": {"BL": 50},
    }
    view, anchors = scoring.normalize_cohort(raw)
    assert anchors == {"AA": {"min": 0, "max": 100}, "BL": {"min": 20, "max": 80}}
    assert view["low"]["normalized_scores"] == {"AA": 0, "BL": 0}
    assert view["high"]["normalized_scores"] == {"AA": 1, "BL": 1}
    assert view["low"]["composite"] == 0
    assert view["high"]["composite"] == 1
    assert view["aa_only"]["composite"] == 0.5  # Missing BL is not zero.
    assert view["bl_only"]["composite"] == 0.5  # Missing AA is not zero.


def test_normalize_zero_span_is_neutral():
    view, _ = scoring.normalize_cohort({"only": {"AA": 40}, "other": {"BL": 80}})
    assert view["only"]["composite"] == 0.5
    assert view["other"]["composite"] == 0.5


def test_normalize_rejects_invalid_and_empty_scores():
    view, anchors = scoring.normalize_cohort({
        "bad": {"AA": True, "BL": "80"},
        "empty": {},
        "valid": {"AA": 10},
    })
    assert view["bad"]["composite"] is None
    assert view["empty"]["composite"] is None
    assert view["valid"]["composite"] == 0.5
    assert anchors["BL"]["min"] is None


def test_legacy_snapshot_maps_only_intelligence_to_aa():
    legacy = {"scores": {"intelligence": 40, "coding": 99, "agentic": 99, "ttft": 0.4, "tps": 50}}
    assert scoring.provider_scores(legacy) == {"AA": 40}
    assert scoring.performance_metrics(legacy) == {"ttft": 0.4, "tps": 50}


def test_compute_tiers_uses_normalized_leader_bands():
    tiers = tags.compute_tiers(_scored({
        "alpha/std": (100, None),  # 1.0
        "beta/std": (85, None),    # 0.85
        "gamma/std": (70, None),   # 0.70
        "delta/std": (0, None),    # 0.0
    }))
    assert tiers == {
        "alpha/std": "tier-1", "beta/std": "tier-1",
        "gamma/std": "tier-2", "delta/std": "tier-3",
    }


def test_dual_provider_composite_is_equal_weight_average():
    view = tags.variant_scores(_scored({
        "both_high/std": (100, 100),
        "aa_high/std": (100, 0),
        "bl_high/std": (0, 100),
        "both_low/std": (0, 0),
    }))
    assert view["both_high/std"]["composite"] == 1.0
    assert view["aa_high/std"]["composite"] == 0.5
    assert view["bl_high/std"]["composite"] == 0.5
    assert view["both_low/std"]["composite"] == 0.0


def test_compute_tiers_omits_unscored_and_empty():
    data = _scored({"alpha/std": (60, None)})
    data["models"]["alpha"]["variants"]["bare"] = {"scores": {}, "provider_ids": {}}
    tiers = tags.compute_tiers(data)
    assert "alpha/bare" not in tiers
    assert tags.compute_tiers({"models": {}}) == {}


def test_assign_tier_tags_preserves_manual_tags(tmp_path: Path):
    cfg = _live_cfg(tmp_path)
    data = _scored({"alpha/std": (60, None), "beta/std": (30, None)})
    data["models"]["beta"]["variants"]["std"]["tags"] = ["manual-shard"]
    _write_library(tmp_path, data["models"])
    updated, tiers, leader = tags.assign_tier_tags(cfg)
    assert updated == 2
    assert leader == 1.0
    assert tiers["alpha/std"] == "tier-1"
    assert tiers["beta/std"] == "tier-3"
    saved = json.loads((tmp_path / "models.json").read_text())
    assert saved["models"]["alpha"]["variants"]["std"]["tags"] == ["tier-1"]
    assert saved["models"]["beta"]["variants"]["std"]["tags"] == ["manual-shard", "tier-3"]


def test_assign_tier_tags_idempotent(tmp_path: Path):
    cfg = _live_cfg(tmp_path)
    _write_library(tmp_path, _scored({"alpha/std": (60, None)})["models"])
    tags.assign_tier_tags(cfg)
    updated, _, leader = tags.assign_tier_tags(cfg)
    assert updated == 0
    assert leader == 0.5  # One covered AA score has no span.


def test_assign_strips_ledger_blocked(tmp_path: Path):
    from model_manager.domain import blocks
    cfg = _live_cfg(tmp_path)
    data = _scored({"alpha/std": (60, None), "beta/std": (55, None)})
    data["models"]["beta"]["variants"]["std"]["tags"] = ["tier-1"]
    _write_library(tmp_path, data["models"])
    blocks.record_observation(
        cfg, [blocks.provider_key("acme", "beta-pid")],
        blocked=True, reason="scan assessment: unauthorized", source="scan",
    )
    _, tiers, leader = tags.assign_tier_tags(cfg)
    assert leader == 0.5
    assert tiers == {"alpha/std": "tier-1"}
    saved = json.loads((tmp_path / "models.json").read_text())
    assert saved["models"]["beta"]["variants"]["std"]["tags"] == []


def test_assign_excluded_high_score_does_not_pin_anchor(tmp_path: Path):
    cfg = _live_cfg(tmp_path)
    data = _scored({
        "alpha/std": (60, None), "beta/std": (30, None), "ghost/std": (100, None),
    })
    data["models"]["ghost"]["variants"]["std"]["include_in_litellm"] = False
    _write_library(tmp_path, data["models"])
    live = tags.live_variant_keys(data, cfg)
    view = tags.variant_scores(data, only=live)
    assert view["alpha/std"]["normalized_scores"]["AA"] == 1.0
    assert view["beta/std"]["normalized_scores"]["AA"] == 0.0
    _, tiers, leader = tags.assign_tier_tags(cfg)
    assert leader == 1.0
    assert tiers["alpha/std"] == "tier-1"
    assert tiers["beta/std"] == "tier-3"
    assert "ghost/std" not in tiers


def test_assign_all_mode_uses_all_scored_anchors(tmp_path: Path):
    from model_manager.domain import blocks
    cfg = _live_cfg(tmp_path)
    data = _scored({"alpha/std": (60, None), "beta/std": (55, None), "delta/std": (30, None)})
    _write_library(tmp_path, data["models"])
    blocks.record_observation(
        cfg, [blocks.provider_key("acme", "beta-pid")],
        blocked=True, reason="scan assessment: unauthorized", source="scan",
    )
    _, tiers, leader = tags.assign_tier_tags(cfg, respect_blocks=False)
    assert leader == 1.0
    assert tiers["beta/std"] == "tier-2"  # (55 - 30) / (60 - 30) = .833


def test_live_variant_keys_unconfigured_provider(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path)
    assert tags.live_variant_keys(_scored({"alpha/std": (60, None)}), cfg) == set()


def test_set_remove_tag(tmp_path: Path):
    cfg = _live_cfg(tmp_path)
    _write_library(tmp_path, _scored({"alpha/std": (60, None)})["models"])
    assert tags.set_tag(cfg, "alpha", "std", "my-tag") is True
    assert tags.set_tag(cfg, "missing", "std", "my-tag") is False
    assert tags.list_tags(cfg) == {"alpha/std": ["my-tag"]}
    assert tags.remove_tag(cfg, "alpha", "std", "my-tag") is True
    assert tags.list_tags(cfg) == {}


def test_cli_tag_tier_dry_run_json_exposes_scores(tmp_path: Path):
    data = _scored({"alpha/std": (60, 30), "beta/std": (30, 60)})
    _write_library(tmp_path, data["models"])
    config_file = _config_file(tmp_path, tmp_path)
    before = (tmp_path / "models.json").read_text()
    result = runner.invoke(app, ["models", "tag", "tier", "--dry-run", "--json", "--config", str(config_file)])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["normalization"]["AA"] == {"min": 30, "max": 60}
    assert payload["scores"]["alpha/std"]["raw_scores"] == {"AA": 60, "BL": 30}
    assert "composite" in payload["scores"]["alpha/std"]
    assert (tmp_path / "models.json").read_text() == before


def test_cli_tag_tier_writes(tmp_path: Path):
    data = _scored({"alpha/std": (60, None), "beta/std": (30, None)})
    _write_library(tmp_path, data["models"])
    config_file = _config_file(tmp_path, tmp_path)
    result = runner.invoke(app, ["models", "tag", "tier", "--config", str(config_file)])
    assert result.exit_code == 0
    saved = json.loads((tmp_path / "models.json").read_text())
    assert saved["models"]["alpha"]["variants"]["std"]["tags"] == ["tier-1"]
    assert saved["models"]["beta"]["variants"]["std"]["tags"] == ["tier-3"]


def test_cli_tag_tier_all_flag(tmp_path: Path):
    from model_manager.domain import blocks
    data = _scored({"alpha/std": (60, None), "beta/std": (55, None), "delta/std": (30, None)})
    _write_library(tmp_path, data["models"])
    config_file = _config_file(tmp_path, tmp_path)
    blocks.record_observation(
        _live_cfg(tmp_path), [blocks.provider_key("acme", "beta-pid")],
        blocked=True, reason="scan assessment: unauthorized", source="scan",
    )
    result = runner.invoke(app, ["models", "tag", "tier", "--all", "--config", str(config_file)])
    assert result.exit_code == 0
    saved = json.loads((tmp_path / "models.json").read_text())
    assert saved["models"]["beta"]["variants"]["std"]["tags"] == ["tier-2"]


def test_cli_tag_ratio_validation(tmp_path: Path):
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'data_dir = "{tmp_path}"\n')
    result = runner.invoke(app, [
        "models", "tag", "tier", "--t1-ratio", "0.5", "--t2-ratio", "0.8",
        "--config", str(config_file),
    ])
    assert result.exit_code == 2
    assert "must satisfy" in result.stdout


def test_cli_tag_list_set_remove(tmp_path: Path):
    _write_library(tmp_path, _scored({"alpha/std": (60, None)})["models"])
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'data_dir = "{tmp_path}"\n')
    assert runner.invoke(app, ["models", "tag", "list", "--config", str(config_file)]).exit_code == 0
    assert runner.invoke(app, ["models", "tag", "set", "alpha", "std", "flag", "--config", str(config_file)]).exit_code == 0
    assert runner.invoke(app, ["models", "tag", "remove", "alpha", "std", "flag", "--config", str(config_file)]).exit_code == 0
    assert runner.invoke(app, ["models", "tag", "set", "missing", "std", "flag", "--config", str(config_file)]).exit_code == 1
