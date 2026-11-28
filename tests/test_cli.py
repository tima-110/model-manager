"""CLI smoke tests for model-manager."""
from __future__ import annotations

import pytest
from typer.testing import CliRunner
from model_manager.cli import app

runner = CliRunner()

def test_version():
    """Verify --version prints the version and exits."""
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    # Check if result.stdout contains a version string (e.g., 0.1.0)
    assert len(result.stdout.strip()) > 0

def test_help():
    """Verify --help displays the help message."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Usage:" in result.stdout

def test_scores_fetch_no_key(monkeypatch: pytest.MonkeyPatch):
    """Verify scores fetch fails gracefully without an API key."""
    monkeypatch.delenv("ARTIFICIAL_ANALYSIS_API_KEY", raising=False)
    from unittest.mock import patch
    with patch("model_manager.domain.scores.fetch_selected_scores", return_value={
        "AA": {"success": False, "error": "ARTIFICIAL_ANALYSIS_API_KEY not found in environment or keychain"},
        "BL": {"success": True, "count": 2, "meta": {}},
    }):
        result = runner.invoke(app, ["scores", "fetch"])
    assert result.exit_code == 1
    assert "Error: AA: ARTIFICIAL_ANALYSIS_API_KEY not found" in result.stdout
    assert "BL: synced 2 models" in result.stdout

def test_scores_sync_no_file():
    """Verify scores sync fails gracefully when scores file is missing."""
    result = runner.invoke(app, ["scores", "sync"])
    assert result.exit_code == 1
    assert "Error: Processed scores file not found" in result.stdout

def test_aliases_resolve_not_found():
    """Verify resolve command handles unknown IDs."""
    result = runner.invoke(app, ["aliases", "resolve", "unknown-model"])
    assert result.exit_code == 1
    assert "Error: No mapping found" in result.stdout


def _scan_config(tmp_path, models: dict, caches: dict[str, list[str]]):
    import json

    data = tmp_path / "data"
    data.mkdir()
    (data / "models.json").write_text(json.dumps(models))
    for filename, ids in caches.items():
        (data / filename).write_text(json.dumps({
            "count": len(ids), "models": [{"id": i} for i in ids],
        }))
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(f'data_dir = "{data}"\n')
    return cfg_file


def test_models_scan_dry_run_lists_targets(tmp_path):
    cfg_file = _scan_config(
        tmp_path,
        {"meta": {}, "models": {"m": {
            "display_name": "M", "family": "x", "default_variant": "standard",
            "variants": {"standard": {"aa_slug": None, "provider_ids": {
                "nvidia": {"org/a": {}}, "gemini": {"g-1": {}},
            }}},
        }}},
        {
            "nvidia_available_models.json": ["org/a"],
            "gemini_available_models.json": ["g-1"],
        },
    )

    result = runner.invoke(app, ["models", "scan", "--dry-run", "--config", str(cfg_file)])

    assert result.exit_code == 0
    assert "nvidia" in result.stdout
    assert "gemini" in result.stdout
    assert "total" in result.stdout


def test_models_scan_no_targets_exits_one(tmp_path):
    cfg_file = _scan_config(
        tmp_path,
        {"meta": {}, "models": {"m": {
            "display_name": "M", "family": "x", "default_variant": "standard",
            "variants": {"standard": {"aa_slug": None, "provider_ids": {
                "nvidia": {"org/a": {}},
            }}},
        }}},
        {"nvidia_available_models.json": ["org/other"]},
    )

    result = runner.invoke(app, ["models", "scan", "--config", str(cfg_file)])

    assert result.exit_code == 1
    assert "Nothing to scan" in result.stdout


def test_scores_fetch_explicit_provider_forwarded():
    from unittest.mock import patch
    with patch("model_manager.domain.scores.fetch_selected_scores", return_value={
        "BL": {"success": True, "count": 3, "meta": {}},
    }) as fetch:
        result = runner.invoke(app, ["scores", "fetch", "--provider", "bl"])
    assert result.exit_code == 0
    fetch.assert_called_once()
    assert fetch.call_args.args[1] == "bl"


def test_scores_list_json_filters_provider(tmp_path):
    import json
    data = tmp_path / "data"
    data.mkdir()
    (data / "model_scores.json").write_text(json.dumps({
        "schema_version": 2,
        "providers": {
            "AA": {"meta": {}, "models": {"a": {"name": "A", "score": 10}}},
            "BL": {"meta": {"ranking_mode": "bench-align-v5"}, "models": {"b": {"name": "B", "score": 20}}},
        },
    }))
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{data}"\n')
    result = runner.invoke(app, ["scores", "list", "--provider", "bl", "--json", "--config", str(config)])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert set(payload["providers"]) == {"BL"}
    assert payload["providers"]["BL"]["models"]["b"]["score"] == 20
