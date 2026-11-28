"""Tests for LiteLLM fallback generation."""
from __future__ import annotations

import json
from pathlib import Path

import yaml
from typer.testing import CliRunner

from model_manager.config import AppConfig, ProviderConfig
from model_manager.domain import fallbacks

from model_manager.cli.litellm import generate_app

runner = CliRunner()


def _provider(prefix: str) -> ProviderConfig:
    return ProviderConfig(keys=["K1"], litellm_prefix=prefix)


def _cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        data_dir=tmp_path,
        providers={
            "nvidia": _provider("nvidia_nim"),
            "ollama": _provider("ollama"),
        },
        litellm_fallbacks_path=(tmp_path / "out.yaml"),
    )


def _variant(assessment_by_pid: dict[str, dict], scores: dict, tag: str = "tier-2") -> dict:
    provider_ids: dict = {}
    for prov, pid_map in assessment_by_pid.items():
        provider_ids[prov] = {pid: {"assessment": a, "availability": av} for pid, a, av in (
            (pid, d["assessment"], d.get("availability", 0.0)) for pid, d in pid_map.items()
        )}
    return {
        "aa_slug": None,
        "provider_ids": provider_ids,
        "include_in_litellm": True,
        "scores": scores,
        "tags": [tag],
    }


def _write(data_dir: Path, models: dict) -> None:
    (data_dir / "models.json").write_text(json.dumps({"meta": {}, "models": models}, indent=2))


def _library(tmp_path: Path) -> AppConfig:
    cfg = _cfg(tmp_path)
    _write(tmp_path, {
        "deepseek-v4": {
            "display_name": "DeepSeek V4", "family": "x", "default_variant": "standard",
            "variants": {
                "flash": _variant({
                    "nvidia": {"deepseek-ai/deepseek-v4-flash": {"assessment": "Dead", "availability": 0.0}},
                    "ollama": {"deepseek-v4-flash": {"assessment": "Active", "availability": 1.0}},
                }, {"intelligence": 50, "coding": 50}),
            },
        },
        "minimax-m2.7": {
            "display_name": "Minimax M2.7", "family": "x", "default_variant": "standard",
            "variants": {
                "standard": _variant({
                    "nvidia": {"minimaxai/minimax-m2.7": {"assessment": "Dead", "availability": 0.0}},
                    "ollama": {"minimax-m2.7": {"assessment": "Active", "availability": 1.0}},
                }, {"intelligence": 45, "coding": 45}),
            },
        },
        "glm-5.1": {
            "display_name": "GLM 5.1", "family": "x", "default_variant": "standard",
            "variants": {
                "standard": _variant({
                    "nvidia": {"z-ai/glm-5.1": {"assessment": "Dead", "availability": 0.0}},
                    "ollama": {"glm-5.1": {"assessment": "Ratelimited", "availability": 0.0}},
                }, {"intelligence": 40, "coding": 40}),
            },
        },
    })
    return cfg


def test_dual_provider_normalized_composite_drives_fallback_order(tmp_path: Path):
    cfg = _cfg(tmp_path)
    _write(tmp_path, {
        "raw-a": {"variants": {"standard": _variant(
            {"nvidia": {"org/raw-a": {"assessment": "Active", "availability": 1.0}}},
            {"AA": 1000, "BL": 0.1}, tag="tier-1")}},
        "normalized-b": {"variants": {"standard": _variant(
            {"nvidia": {"org/normalized-b": {"assessment": "Active", "availability": 1.0}}},
            {"AA": 999, "BL": 1}, tag="tier-1")}},
        "anchor-low": {"variants": {"standard": _variant(
            {"nvidia": {"org/anchor-low": {"assessment": "Active", "availability": 1.0}}},
            {"AA": 0, "BL": 0}, tag="tier-3")}},
    })
    groups = fallbacks._collect_variants(cfg)
    raw_a = groups["raw-a/standard"]
    normalized_b = groups["normalized-b/standard"]
    assert (1000 + 0.1) / 2 > (999 + 1) / 2  # Raw averaging favors A.
    assert normalized_b["composite"] > raw_a["composite"]  # Normalization favors B.
    assert normalized_b["composite"] == 0.9995
    assert raw_a["composite"] == 0.55


def test_status_rank_order():
    assert fallbacks.status_rank("active") < fallbacks.status_rank("good")
    assert fallbacks.status_rank("good") < fallbacks.status_rank("ratelimited")
    assert fallbacks.status_rank("ratelimited") < fallbacks.status_rank("slow")
    assert fallbacks.status_rank("slow") < fallbacks.status_rank("weak")
    assert fallbacks.status_rank("weak") < fallbacks.status_rank("dead")
    assert fallbacks.status_rank(None) == fallbacks.UNKNOWN_RANK
    assert fallbacks.status_rank("Active") == fallbacks.status_rank("active")


def test_seg_a_same_variant_then_seg_b_same_tier(tmp_path: Path):
    cfg = _library(tmp_path)
    result = fallbacks.build_fallbacks(cfg)

    by_key = {next(iter(m)): list(m.values())[0] for m in result}
    subj = "nvidia_nim/deepseek-v4-flash"

    assert subj in by_key
    # Active ollama copy of same variant first
    assert by_key[subj][0] == "ollama/deepseek-v4-flash"
    # Then same-tier models, each via best provider (Active > Ratelimited > Dead)
    # minimax best is ollama (Active), glm best is ollama (Ratelimited)
    assert "ollama/minimax-m2.7" in by_key[subj]
    assert "ollama/glm-5.1" in by_key[subj]
    # composite ordering: minimax (45) before glm (40)
    assert by_key[subj].index("ollama/minimax-m2.7") < by_key[subj].index("ollama/glm-5.1")


def test_limit_caps_fallback_list(tmp_path: Path):
    cfg = _library(tmp_path)
    result = fallbacks.build_fallbacks(cfg, limit=1)
    assert all(len(list(m.values())[0]) <= 1 for m in result)


def test_ledger_blocked_excluded(tmp_path: Path):
    from model_manager.domain import blocks

    cfg = _cfg(tmp_path)
    _write(tmp_path, {
        "deepseek-v4": {
            "display_name": "DeepSeek V4", "family": "x", "default_variant": "standard",
            "variants": {
                "flash": _variant({
                    "nvidia": {"deepseek-ai/deepseek-v4-flash": {"assessment": "Active", "availability": 1.0}},
                    "ollama": {"deepseek-v4-flash": {"assessment": "Active", "availability": 1.0}},
                }, {"intelligence": 50, "coding": 50}),
                "pro": _variant({
                    "nvidia": {"deepseek-ai/deepseek-v4-pro": {"assessment": "Active", "availability": 1.0}},
                }, {"intelligence": 60, "coding": 60}),
            },
        },
    })
    # ledger-block the nvidia flash mapping: it must vanish from subjects and targets
    blocks.record_observation(
        cfg, [blocks.provider_key("nvidia", "deepseek-ai/deepseek-v4-flash")],
        blocked=True, reason="scan assessment: unauthorized", source="scan",
    )
    result = fallbacks.build_fallbacks(cfg)
    text = json.dumps(result)
    assert "nvidia_nim/deepseek-v4-flash" not in text
    assert "nvidia_nim/deepseek-v4-pro" in text
    assert "ollama/deepseek-v4-flash" in text


def test_dry_run_emits_yaml(tmp_path: Path):
    cfg = _library(tmp_path)
    text = fallbacks.generate_fallbacks_yaml(cfg, dry_run=True)
    doc = yaml.safe_load(text)
    assert "fallbacks" in doc
    subjects = {next(iter(m)) for m in doc["fallbacks"]}
    assert "nvidia_nim/deepseek-v4-flash" in subjects
    assert "ollama/deepseek-v4-flash" in subjects


def test_write_and_backup(tmp_path: Path):
    cfg = _library(tmp_path)
    out = cfg.litellm_fallbacks_path
    out.write_text("old")
    fallbacks.generate_fallbacks_yaml(cfg)
    assert out.exists()
    assert (out.with_suffix(out.suffix + ".bak")).read_text() == "old"
    doc = yaml.safe_load(out.read_text())
    assert "fallbacks" in doc


def test_cli_generate_fallbacks_dry_run(tmp_path: Path):
    cfg = _library(tmp_path)
    config_file = tmp_path / "config.toml"
    providers_toml = "\n".join(
        f'[providers.{name}]\nkeys=["K1"]\nlitellm_prefix="{pc.litellm_prefix}"'
        for name, pc in cfg.providers.items()
    )
    config_file.write_text(
        f'data_dir = "{cfg.data_dir}"\nlitellm_fallbacks_path = "{cfg.litellm_fallbacks_path}"\n{providers_toml}\n'
    )
    result = runner.invoke(
        generate_app,
        ["fallbacks", "--dry-run", "--config", str(config_file)],
    )
    assert result.exit_code == 0
    assert "fallbacks:" in result.output
    assert "nvidia_nim/deepseek-v4-flash" in result.output


def test_generated_fallbacks_are_dag(tmp_path: Path):
    cfg = _library(tmp_path)
    result = fallbacks.build_fallbacks(cfg)
    assert fallbacks.is_dag(result)
    assert fallbacks.find_cycles(result) == []
    # No symmetric pairs: if A lists B, B must not list A.
    by_key = {next(iter(m)): list(m.values())[0] for m in result}
    for subject, targets in by_key.items():
        for target in targets:
            assert subject not in by_key.get(target, [])


def test_strict_single_key_shape(tmp_path: Path):
    cfg = _library(tmp_path)
    result = fallbacks.build_fallbacks(cfg)
    assert result
    for item in result:
        assert isinstance(item, dict) and len(item) == 1
        targets = next(iter(item.values()))
        assert isinstance(targets, list) and targets
        assert all(isinstance(t, str) for t in targets)


def test_find_cycles_direct_and_indirect():
    assert fallbacks.is_dag([{"a": ["b"]}, {"b": ["c"]}])
    direct = [{"a": ["b"]}, {"b": ["a"]}]
    assert not fallbacks.is_dag(direct)
    assert fallbacks.find_cycles(direct)
    indirect = [{"a": ["b"]}, {"b": ["c"]}, {"c": ["a"]}]
    assert not fallbacks.is_dag(indirect)
    assert fallbacks.find_cycles(indirect)


def test_validate_fallbacks_unknown_names():
    doc = [{"a": ["b", "ghost"]}, {"c": ["a"]}]
    report = fallbacks.validate_fallbacks(doc, {"a", "b", "c"})
    assert report["unknown_names"] == ["ghost"]
    assert report["malformed"] == []
    assert report["cycles"] == []
    bad = [{"a": ["a"]}, {"k1": ["v"], "k2": ["v"]}, ["nope"]]
    report = fallbacks.validate_fallbacks(bad, {"a"})
    assert "a" in report["self_edges"]
    assert report["malformed"]


def test_sanitize_drops_unknown_and_breaks_cycles():
    doc = [
        {"a": ["b", "ghost", "a"]},
        {"b": ["a"]},
        {"ghost": ["a"]},
        {"k1": ["v"], "k2": ["v"]},
    ]
    clean = fallbacks.sanitize_fallbacks(doc, {"a", "b"})
    by_key = {next(iter(m)): list(m.values())[0] for m in clean}
    assert by_key == {"a": ["b"]}
    assert fallbacks.is_dag(clean)


def _free_cfg(tmp_path: Path) -> AppConfig:
    cfg = AppConfig(
        data_dir=tmp_path,
        providers={
            "openrouter": _provider("openrouter"),
            "gemini": _provider("gemini"),
        },
        litellm_fallbacks_path=(tmp_path / "out.yaml"),
    )
    _write(tmp_path, {
        "gemma-4-31b-it": {
            "display_name": "Gemma 4 31B", "family": "x", "default_variant": "standard",
            "variants": {
                "standard": _variant({
                    "openrouter": {
                        "google/gemma-4-31b-it:free": {"assessment": "Active", "availability": 1.0},
                        "google/gemma-4-31b-it": {"assessment": "Good", "availability": 0.9},
                    },
                    "gemini": {"gemma-4-31b-it": {"assessment": "Active", "availability": 1.0}},
                }, {"intelligence": 50, "coding": 50}),
            },
        },
    })
    return cfg


def test_quoting_colon_and_slash_and_valid_names(tmp_path: Path):
    cfg = _free_cfg(tmp_path)
    valid = fallbacks.collect_valid_model_names(cfg)
    assert "openrouter/gemma-4-31b-it:free" in valid
    text = fallbacks.generate_fallbacks_yaml(cfg, dry_run=True)
    assert '"openrouter/gemma-4-31b-it:free"' in text
    assert '"gemini/gemma-4-31b-it"' in text
    doc = yaml.safe_load(text)
    report = fallbacks.validate_fallbacks(doc["fallbacks"], valid)
    assert report["unknown_names"] == []
    assert report["cycles"] == []
    assert fallbacks.is_dag(doc["fallbacks"])


def test_include_in_litellm_flag_never_becomes_model_name(tmp_path: Path):
    """Regression: the sentinel key inside provider maps must not leak."""
    from model_manager.domain.yaml_gen import _iter_provider_ids

    pmap = {
        "org/real-model": {"assessment": "Active", "availability": 1.0},
        "include_in_litellm": True,
    }
    assert _iter_provider_ids(pmap) == ["org/real-model"]

    cfg = _cfg(tmp_path)
    _write(tmp_path, {
        "m": {
            "display_name": "M", "family": "x", "default_variant": "standard",
            "variants": {
                "standard": {
                    "aa_slug": None,
                    "provider_ids": {
                        "nvidia": dict(pmap),
                        "ollama": {"m": {"assessment": "Active", "availability": 1.0}},
                    },
                    "include_in_litellm": True,
                    "scores": {"intelligence": 50, "coding": 50},
                    "tags": ["tier-2"],
                },
            },
        },
    })
    result = fallbacks.build_fallbacks(cfg)
    names = {next(iter(m)) for m in result} | {
        t for m in result for t in next(iter(m.values()))
    }
    assert "nvidia_nim/include_in_litellm" not in names
    assert "nvidia_nim/real-model" in names


def test_reported_deepseek_0731_loop_sanitized_to_cascade():
    """Regression for the live DeepSeek Flash 0731 loop."""
    doc = [
        {"nvidia_nim/deepseek-v4-flash-0731": [
            "openrouter/deepseek-v4-flash:free",
            "ollama/deepseek-v4-flash:0731",
        ]},
        {"openrouter/deepseek-v4-flash:free": [
            "huggingface/DeepSeek-V4-Flash-0731",
            "ollama/deepseek-v4-flash:0731",
        ]},
        {"huggingface/DeepSeek-V4-Flash-0731": ["ollama/deepseek-v4-flash:0731"]},
        {"ollama/deepseek-v4-flash:0731": [
            "openrouter/deepseek-v4-flash:free",
            "nvidia_nim/deepseek-v4-flash-0731",
        ]},
    ]
    assert not fallbacks.is_dag(doc)
    clean = fallbacks.sanitize_fallbacks(doc, None)
    assert fallbacks.is_dag(clean)
    by_key = {next(iter(m)): list(m.values())[0] for m in clean}
    # Linear cascade preserved; back-edges to ancestors pruned.
    assert by_key["nvidia_nim/deepseek-v4-flash-0731"][0] == "openrouter/deepseek-v4-flash:free"
    assert "nvidia_nim/deepseek-v4-flash-0731" not in by_key.get(
        "ollama/deepseek-v4-flash:0731", [])
    assert "openrouter/deepseek-v4-flash:free" not in by_key.get(
        "ollama/deepseek-v4-flash:0731", [])


def test_reported_glm_53_mutual_loop_sanitized():
    """Regression for the live GLM 5.3 A->B->A loop."""
    doc = [
        {"nvidia_nim/glm-5.3": ["ollama/glm-5.3"]},
        {"ollama/glm-5.3": ["nvidia_nim/glm-5.3"]},
    ]
    assert fallbacks.find_cycles(doc) == [
        ["nvidia_nim/glm-5.3", "ollama/glm-5.3", "nvidia_nim/glm-5.3"]
    ]
    clean = fallbacks.sanitize_fallbacks(doc, None)
    assert clean == [{"nvidia_nim/glm-5.3": ["ollama/glm-5.3"]}]


def test_validate_reports_duplicate_subjects():
    doc = [{"a": ["b"]}, {"a": ["c"]}]
    report = fallbacks.validate_fallbacks(doc, {"a", "b", "c"})
    assert report["duplicate_subjects"] == ["a"]


def test_assert_valid_fallbacks_gate():
    import pytest

    fallbacks.assert_valid_fallbacks([{"a": ["b"]}], {"a", "b"})
    with pytest.raises(RuntimeError, match="cycles"):
        fallbacks.assert_valid_fallbacks(
            [{"a": ["b"]}, {"b": ["a"]}], {"a", "b"})
    with pytest.raises(RuntimeError, match="unregistered"):
        fallbacks.assert_valid_fallbacks([{"a": ["ghost"]}], {"a"})


def test_user_defined_fallbacks_respected(tmp_path: Path):
    from model_manager.domain import models

    cfg = _library(tmp_path)
    # Set user defined fallbacks for deepseek-v4/flash -> ["glm-5.1/standard", "minimax-m2.7/standard"]
    models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["glm-5.1/standard", "minimax-m2.7/standard"])

    result = fallbacks.build_fallbacks(cfg)
    by_key = {next(iter(m)): list(m.values())[0] for m in result}
    subj = "ollama/deepseek-v4-flash"

    assert subj in by_key
    # A Dead copy of the subject's own variant is never a hop; live user
    # picks lead the chain in user order.
    assert by_key[subj][0] == "ollama/glm-5.1"
    assert "nvidia_nim/deepseek-v4-flash" not in by_key[subj]
    # Respect user-requested order: glm-5.1 before minimax-m2.7
    assert "ollama/glm-5.1" in by_key[subj]
    assert "ollama/minimax-m2.7" in by_key[subj]
    assert by_key[subj].index("ollama/glm-5.1") < by_key[subj].index("ollama/minimax-m2.7")


def test_user_defined_fallbacks_blocked_skipped(tmp_path: Path):
    from model_manager.domain import blocks, models

    cfg = _library(tmp_path)
    models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["minimax-m2.7/standard", "glm-5.1/standard"])

    # Block both provider copies of minimax-m2.7
    blocks.record_observation(
        cfg, [blocks.provider_key("nvidia", "minimaxai/minimax-m2.7"), blocks.provider_key("ollama", "minimax-m2.7")],
        blocked=True, reason="maintenance", source="scan",
    )

    result = fallbacks.build_fallbacks(cfg)
    by_key = {next(iter(m)): list(m.values())[0] for m in result}
    subj = "nvidia_nim/deepseek-v4-flash"

    # minimax-m2.7 is blocked on all providers so it must be skipped
    assert "ollama/minimax-m2.7" not in by_key[subj]
    assert "nvidia_nim/minimax-m2.7" not in by_key[subj]
    # glm-5.1 should be included
    assert "ollama/glm-5.1" in by_key[subj]


def test_user_defined_weak_kept_dead_appended_last(tmp_path: Path):
    """Weak targets survive; a target Dead everywhere is parked at the end."""
    from model_manager.domain import models

    cfg = _cfg(tmp_path)
    _write(tmp_path, {
        "subject": {
            "display_name": "Subject", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"subject-pid": {"assessment": "Active", "availability": 1.0}},
            }, {"intelligence": 60, "coding": 60}, tag="tier-3")},
        },
        "weak-one": {
            "display_name": "Weak One", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"weak-pid": {"assessment": "Weak", "availability": 0.1}},
            }, {"intelligence": 50, "coding": 50}, tag="tier-1")},
        },
        "dead-one": {
            "display_name": "Dead One", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"dead-pid": {"assessment": "Dead", "availability": 0.0}},
            }, {"intelligence": 40, "coding": 40}, tag="tier-1")},
        },
    })
    # Both targets live in tier-1, so they cannot arrive via the same-tier
    # auto tail: only the user expansion can put them in the chain.
    models.set_variant_fallbacks(
        cfg, "subject", "standard", ["weak-one/standard", "dead-one/standard"])

    result = fallbacks.build_fallbacks(cfg)
    by_key = {next(iter(m)): list(m.values())[0] for m in result}

    # Weak leads (user order), the all-Dead target is last.
    assert by_key["nvidia_nim/subject-pid"] == [
        "nvidia_nim/weak-pid",
        "nvidia_nim/dead-pid",
    ]


def test_user_defined_fallbacks_crud_cli(tmp_path: Path):
    from model_manager.cli.models import fallback_app

    cfg = _library(tmp_path)
    config_file = tmp_path / "config.toml"
    providers_toml = "\n".join(
        f'[providers.{name}]\nkeys=["K1"]\nlitellm_prefix="{pc.litellm_prefix}"'
        for name, pc in cfg.providers.items()
    )
    config_file.write_text(
        f'data_dir = "{cfg.data_dir}"\nlitellm_fallbacks_path = "{cfg.litellm_fallbacks_path}"\n{providers_toml}\n'
    )

    # 1. Add
    res = runner.invoke(fallback_app, ["add", "deepseek-v4", "flash", "minimax-m2.7", "-c", str(config_file)])
    assert res.exit_code == 0
    assert "Added fallback" in res.output

    # 2. Add second
    res = runner.invoke(fallback_app, ["add", "deepseek-v4", "flash", "glm-5.1/standard", "-c", str(config_file)])
    assert res.exit_code == 0

    # 3. List
    res = runner.invoke(fallback_app, ["list", "--json", "-c", str(config_file)])
    assert res.exit_code == 0
    assert "minimax-m2.7/standard" in res.output
    assert "glm-5.1/standard" in res.output

    # 4. Remove
    res = runner.invoke(fallback_app, ["remove", "deepseek-v4", "flash", "minimax-m2.7", "-c", str(config_file)])
    assert res.exit_code == 0
    assert "Removed fallback" in res.output

    # 5. Set
    res = runner.invoke(fallback_app, ["set", "deepseek-v4", "flash", "glm-5.1", "minimax-m2.7", "-c", str(config_file)])
    assert res.exit_code == 0
    assert "Set fallbacks" in res.output

    # 6. Clear
    res = runner.invoke(fallback_app, ["clear", "deepseek-v4", "flash", "-c", str(config_file)])
    assert res.exit_code == 0
    assert "Cleared fallbacks" in res.output


def test_user_fallbacks_reject_unknown_targets(tmp_path: Path):
    import pytest

    from model_manager.domain import models

    cfg = _library(tmp_path)
    with pytest.raises(ValueError, match="Unknown fallback target model"):
        models.add_variant_fallback(cfg, "deepseek-v4", "flash", "ghost-model")
    with pytest.raises(ValueError, match="Unknown fallback target model"):
        models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["ghost-model"])
    with pytest.raises(ValueError, match="Unknown fallback target variant"):
        models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["glm-5.1/nonexistent"])
    # Nothing persisted on rejection.
    assert models.get_variant_fallbacks(cfg) == {}


def test_user_fallbacks_set_rejects_self_edge(tmp_path: Path):
    import pytest

    from model_manager.domain import models

    cfg = _library(tmp_path)
    with pytest.raises(ValueError, match="own fallback"):
        models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["deepseek-v4/flash"])
    assert models.get_variant_fallbacks(cfg) == {}


def test_user_fallbacks_reject_cycles_on_save(tmp_path: Path):
    import pytest

    from model_manager.domain import models

    cfg = _library(tmp_path)
    models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["glm-5.1/standard"])
    with pytest.raises(ValueError, match="cycle"):
        models.set_variant_fallbacks(cfg, "glm-5.1", "standard", ["deepseek-v4/flash"])
    # Rejected write leaves the subject untouched.
    assert models.get_variant_fallbacks(cfg, "glm-5.1", "standard") == {}
    with pytest.raises(ValueError, match="cycle"):
        models.add_variant_fallback(cfg, "glm-5.1", "standard", "deepseek-v4/flash")
    assert models.get_variant_fallbacks(cfg, "glm-5.1", "standard") == {}


def test_user_fallbacks_set_empty_removes_key(tmp_path: Path):
    import json

    from model_manager.domain import models

    cfg = _library(tmp_path)
    models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["glm-5.1/standard"])
    models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", [])
    data = json.loads((tmp_path / "models.json").read_text())
    assert "fallbacks" not in data["models"]["deepseek-v4"]["variants"]["flash"]
    assert models.get_variant_fallbacks(cfg) == {}


def test_user_fallbacks_first_then_auto_tail(tmp_path: Path):
    from model_manager.domain import models

    cfg = _library(tmp_path)
    models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["glm-5.1/standard"])

    result = fallbacks.build_fallbacks(cfg)
    by_key = {next(iter(m)): list(m.values())[0] for m in result}
    subj = "ollama/deepseek-v4-flash"

    assert by_key[subj][0] == "ollama/glm-5.1"
    # User target precedes the auto-generated same-tier tail.
    assert "ollama/glm-5.1" in by_key[subj]
    assert "ollama/minimax-m2.7" in by_key[subj]
    assert by_key[subj].index("ollama/glm-5.1") < by_key[subj].index("ollama/minimax-m2.7")


def test_user_fallbacks_never_truncated_by_limit(tmp_path: Path):
    from model_manager.domain import models

    cfg = _library(tmp_path)
    models.set_variant_fallbacks(
        cfg, "deepseek-v4", "flash", ["glm-5.1/standard", "minimax-m2.7/standard"]
    )

    result = fallbacks.build_fallbacks(cfg, limit=1)
    by_key = {next(iter(m)): list(m.values())[0] for m in result}
    subj = "ollama/deepseek-v4-flash"

    assert "ollama/glm-5.1" in by_key[subj]
    assert "ollama/minimax-m2.7" in by_key[subj]


def test_user_fallbacks_skip_dead_copies_keep_healthy(tmp_path: Path):
    from model_manager.domain import models

    cfg = _library(tmp_path)
    # glm-5.1: ollama copy Ratelimited, nvidia copy Dead.
    models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["glm-5.1/standard"])

    result = fallbacks.build_fallbacks(cfg)
    by_key = {next(iter(m)): list(m.values())[0] for m in result}
    subj = "ollama/deepseek-v4-flash"

    assert "ollama/glm-5.1" in by_key[subj]
    assert "nvidia_nim/glm-5.1" not in by_key[subj]


def test_user_fallbacks_all_dead_target_appended_last(tmp_path: Path, caplog):
    import logging

    from model_manager.domain import models

    cfg = _library(tmp_path)
    data = json.loads((tmp_path / "models.json").read_text())
    data["models"]["sickly"] = {
        "display_name": "Sickly", "family": "x", "default_variant": "standard",
        "variants": {
            "standard": _variant({
                "nvidia": {"sick/sickly": {"assessment": "Dead", "availability": 0.0}},
                "ollama": {"sickly": {"assessment": "Dead", "availability": 0.0}},
            }, {"intelligence": 10, "coding": 10}),
        },
    }
    (tmp_path / "models.json").write_text(json.dumps(data, indent=2))
    models.set_variant_fallbacks(cfg, "deepseek-v4", "flash", ["sickly/standard"])

    with caplog.at_level(logging.WARNING):
        result = fallbacks.build_fallbacks(cfg)
    by_key = {next(iter(m)): list(m.values())[0] for m in result}
    subj = "ollama/deepseek-v4-flash"

    # The all-Dead user target is kept, but parked after the auto tail.
    assert by_key[subj][-2:] == ["nvidia_nim/sickly", "ollama/sickly"]
    assert len(by_key[subj]) > 2
    assert "Dead on every provider" in caplog.text


def test_user_fallback_skipped_is_commented(tmp_path: Path):
    """An unservable user target leaves a comment, never a silent removal."""
    from model_manager.domain import blocks, models

    cfg = _cfg(tmp_path)
    _write(tmp_path, {
        "subject": {
            "display_name": "Subject", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"subj-pid": {"assessment": "Active", "availability": 1.0}},
            }, {"intelligence": 60, "coding": 60}, tag="tier-3")},
        },
        "sibling": {
            "display_name": "Sibling", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"sib-pid": {"assessment": "Active", "availability": 1.0}},
            }, {"intelligence": 50, "coding": 50}, tag="tier-3")},
        },
        "blocked": {
            "display_name": "Blocked", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"blocked-pid": {"assessment": "Active", "availability": 1.0}},
            }, {"intelligence": 40, "coding": 40}, tag="tier-3")},
        },
    })
    blocks.record_observation(
        cfg, [blocks.provider_key("nvidia", "blocked-pid")],
        blocked=True, reason="scan assessment: Unauthorized", source="scan",
    )
    models.set_variant_fallbacks(cfg, "subject", "standard", ["blocked/standard"])

    text = fallbacks.generate_fallbacks_yaml(cfg, dry_run=True)

    assert (
        "  # user fallback 'blocked/standard' skipped: no servable providers"
        in text
    )
    doc = yaml.safe_load(text)  # comments stay comments
    by_key = {next(iter(m)): m[next(iter(m))] for m in doc["fallbacks"]}
    assert by_key["nvidia_nim/subj-pid"] == ["nvidia_nim/sib-pid"]

    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if "subj-pid" in ln)
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("- ")),
        len(lines),
    )
    comment_rows = [
        i for i in range(start, end) if "# user fallback" in lines[i]
    ]
    assert comment_rows and comment_rows[0] > start


def test_user_fallback_parked_dead_is_commented(tmp_path: Path):
    from model_manager.domain import models

    cfg = _cfg(tmp_path)
    _write(tmp_path, {
        "subject": {
            "display_name": "Subject", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"subj-pid": {"assessment": "Active", "availability": 1.0}},
            }, {"intelligence": 60, "coding": 60}, tag="tier-3")},
        },
        "deadone": {
            "display_name": "Dead One", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"dead-pid": {"assessment": "Dead", "availability": 0.0}},
            }, {"intelligence": 40, "coding": 40}, tag="tier-1")},
        },
    })
    models.set_variant_fallbacks(cfg, "subject", "standard", ["deadone/standard"])

    text = fallbacks.generate_fallbacks_yaml(cfg, dry_run=True)

    assert (
        "  # user fallback 'deadone/standard' parked at the end: "
        "dead on every provider" in text
    )
    doc = yaml.safe_load(text)
    by_key = {next(iter(m)): m[next(iter(m))] for m in doc["fallbacks"]}
    assert by_key["nvidia_nim/subj-pid"][-1] == "nvidia_nim/dead-pid"


def test_user_fallback_comment_on_empty_chain(tmp_path: Path):
    """A subject with no chain still carries the note, via an empty list."""
    from model_manager.domain import blocks, models

    cfg = _cfg(tmp_path)
    _write(tmp_path, {
        "lonely": {
            "display_name": "Lonely", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"lonely-pid": {"assessment": "Active", "availability": 1.0}},
            }, {"intelligence": 10, "coding": 10}, tag="tier-3")},
        },
        "blocked": {
            "display_name": "Blocked", "family": "x", "default_variant": "standard",
            "variants": {"standard": _variant({
                "nvidia": {"blocked-pid": {"assessment": "Active", "availability": 1.0}},
            }, {"intelligence": 20, "coding": 20}, tag="tier-3")},
        },
    })
    blocks.record_observation(
        cfg, [blocks.provider_key("nvidia", "blocked-pid")],
        blocked=True, reason="scan assessment: Unauthorized", source="scan",
    )
    models.set_variant_fallbacks(cfg, "lonely", "standard", ["blocked/standard"])

    text = fallbacks.generate_fallbacks_yaml(cfg, dry_run=True)

    assert '- "nvidia_nim/lonely-pid": []' in text
    assert "user fallback 'blocked/standard' skipped: no servable providers" in text
    doc = yaml.safe_load(text)
    by_key = {next(iter(m)): m[next(iter(m))] for m in doc["fallbacks"]}
    assert by_key["nvidia_nim/lonely-pid"] == []
    report = fallbacks.validate_fallbacks(
        doc["fallbacks"], {"nvidia_nim/lonely-pid"}
    )
    assert report["malformed"] == []
    assert report["cycles"] == []


def test_user_fallbacks_cli_rejects_bad_targets(tmp_path: Path):
    from model_manager.cli.models import fallback_app

    cfg = _library(tmp_path)
    config_file = tmp_path / "config.toml"
    providers_toml = "\n".join(
        f'[providers.{name}]\nkeys=["K1"]\nlitellm_prefix="{pc.litellm_prefix}"'
        for name, pc in cfg.providers.items()
    )
    config_file.write_text(
        f'data_dir = "{cfg.data_dir}"\nlitellm_fallbacks_path = "{cfg.litellm_fallbacks_path}"\n{providers_toml}\n'
    )

    res = runner.invoke(fallback_app, ["add", "deepseek-v4", "flash", "ghost-model", "-c", str(config_file)])
    assert res.exit_code == 1
    assert "Unknown fallback target" in res.output

    res = runner.invoke(fallback_app, ["set", "deepseek-v4", "flash", "ghost-model", "-c", str(config_file)])
    assert res.exit_code == 1
    assert "Unknown fallback target" in res.output

    res = runner.invoke(
        fallback_app, ["set", "deepseek-v4", "flash", "deepseek-v4/flash", "-c", str(config_file)]
    )
    assert res.exit_code == 1
    assert "own fallback" in res.output
