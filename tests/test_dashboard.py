"""Tests for dashboard generation, including the fallback chains section."""
from __future__ import annotations

import json
import re
from pathlib import Path

from model_manager.config import AppConfig
from model_manager.dashboard import generate_dashboard


def _empty_cfg(tmp_path: Path, fallbacks_path: Path | None = None) -> AppConfig:
    return AppConfig(data_dir=tmp_path, litellm_fallbacks_path=fallbacks_path or (tmp_path / "fallbacks.yaml"))


def _write_fallbacks(path: Path) -> None:
    path.write_text(
        "fallbacks:\n"
        "  - nvidia_nim/deepseek-v4-flash:\n"
        "      - openrouter/deepseek-v4-flash:free\n"
        "      - ollama/glm-5.1\n"
        "  - ollama/glm-5.1:\n"
        "      - nvidia_nim/glm-5.1\n"
    )


def test_dashboard_renders_fallback_chains(tmp_path: Path):
    cfg = _empty_cfg(tmp_path)
    _write_fallbacks(cfg.litellm_fallbacks_path)
    output = generate_dashboard(cfg)
    html = output.read_text()

    assert "Fallback Chains" in html
    assert "nvidia_nim/deepseek-v4-flash" in html
    assert "openrouter/deepseek-v4-flash:free" in html
    assert "ollama/glm-5.1" in html
    assert "2 chains, 3 entries" in html


def test_dashboard_missing_fallbacks(tmp_path: Path):
    cfg = _empty_cfg(tmp_path)
    output = generate_dashboard(cfg)
    html = output.read_text()

    assert "Fallback Chains" in html
    assert "litellm generate fallbacks" in html


def test_dashboard_invalid_fallbacks_yaml(tmp_path: Path):
    cfg = _empty_cfg(tmp_path)
    cfg.litellm_fallbacks_path.write_text("fallbacks: [unclosed\n")
    output = generate_dashboard(cfg)
    html = output.read_text()

    assert "Fallback Chains" in html
    assert "&#9679;" in html


def test_dashboard_renders_scores_table(tmp_path: Path):
    cfg = _empty_cfg(tmp_path)
    scores_path = cfg.data_dir / "model_scores.json"
    scores_path.write_text('{"schema_version": 2, "providers": {"AA": {"models": {"claude-3-5-sonnet": {"score": 90, "performance": {}}}}, "BL": {"models": {"claude-bl": {"score": 85}}}}}')
    models_path = cfg.data_dir / "models.json"
    models_path.write_text('{"models": {"anthropic/claude-3-5-sonnet": {"variants": {"standard": {"aa_slug": "claude-3-5-sonnet", "bl_slug": "claude-bl"}}}}}')
    output = generate_dashboard(cfg)
    html = output.read_text()
    assert "Scores" in html
    assert ">AA " in html
    assert ">BL " in html
    assert "Composite" in html
    assert "sortTable" in html


def test_dashboard_explains_composite_and_coverage(tmp_path: Path):
    cfg = _empty_cfg(tmp_path)
    (cfg.data_dir / "model_scores.json").write_text(
        '{"schema_version": 2, "providers": {"AA": {"models": {"with-both": {"score": 90, "performance": {}}, '
        '"aa-only": {"score": 70, "performance": {}}}}, "BL": {"models": {"with-both": {"score": 85}}}}}'
    )
    (cfg.data_dir / "models.json").write_text(json.dumps({"models": {
        "m/with-both": {"variants": {"standard": {"aa_slug": "with-both", "bl_slug": "with-both"}}},
        "m/aa-only": {"variants": {"standard": {"aa_slug": "aa-only"}}},
    }}))
    html = generate_dashboard(cfg).read_text()
    # One note defines the metric and its scale, then states per-provider coverage.
    note = re.search(r'<div class="score-note">(.*?)</div>', html, re.S)
    assert note, "score note missing"
    body = note.group(1)
    assert "0&ndash;1" in body
    assert "never counted as zero" in body
    assert "over 2 scored variants" in body
    assert "AA 2" in body and "BL 1" in body and "Composite 2" in body
    # BenchLM is credited alongside Artificial Analysis now that BL feeds the composite.
    assert "benchlm.ai" in html


def test_dashboard_renders_user_defined_fallbacks(tmp_path: Path):
    cfg = _empty_cfg(tmp_path)
    models_path = cfg.data_dir / "models.json"
    models_path.write_text(
        '{"models": {"deepseek-v4": {"variants": {"flash": {"fallbacks": ["minimax-m2.7/standard", "glm-5.1/standard"]}}}}}'
    )
    output = generate_dashboard(cfg)
    html = output.read_text()
    assert "User-Defined Variant Fallbacks" in html
    assert "deepseek-v4/flash" in html
    assert "minimax-m2.7/standard" in html
    assert "glm-5.1/standard" in html
