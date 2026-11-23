"""Tests for LiteLLM YAML generation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from model_manager.config import AppConfig, ProviderConfig
from model_manager.domain import yaml_gen


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def models_with_variants(tmp_path: Path) -> Path:
    """Sample models.json with multiple models, variants, and providers."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    models = {
        "meta": {"last_updated": "2026-08-03T00:00:00Z"},
        "models": {
            "gemma-4-31b-it": {
                "display_name": "Gemma 4 31B It",
                "family": "gemini",
                "default_variant": "standard",
                "variants": {
                    "standard": {
                        "aa_slug": "gemma-4-31b",
                        "provider_ids": {
                            "nvidia": ["google/gemma-4-31b-it"],
                            "gemini": ["gemma-4-31b-it"],
                        },
                    },
                },
            },
            "nemotron-3-ultra": {
                "display_name": "Nvidia Nemotron Ultra",
                "family": "nvidia",
                "default_variant": "standard",
                "variants": {
                    "standard": {
                        "aa_slug": "nvidia-nemotron-3-ultra-550b-a55b",
                        "provider_ids": {
                            "nvidia": ["nvidia/nemotron-3-ultra-550b-a55b"],
                        },
                    },
                },
            },
            "deepseek-v4": {
                "display_name": "Deepseek V4",
                "family": "unknown",
                "default_variant": "standard",
                "variants": {
                    "standard": {
                        "aa_slug": "deepseek-v4-pro-high",
                        "provider_ids": {
                            "nvidia": ["deepseek-ai/deepseek-v4-pro"],
                        },
                    },
                    "flash": {
                        "aa_slug": "deepseek-v4-flash-high",
                        "provider_ids": {
                            "nvidia": ["deepseek-ai/deepseek-v4-flash"],
                            "openrouter": ["deepseek/deepseek-v4-flash"],
                        },
                    },
                },
            },
        },
    }
    (data_dir / "models.json").write_text(json.dumps(models))
    return data_dir


@pytest.fixture
def nvidia_scan_all_ok(tmp_path: Path, models_with_variants: Path) -> Path:
    """Scan results where every model is 'up'."""
    scan = {
        "metadata": {"provider": "nvidia"},
        "models": {
            "google/gemma-4-31b-it": {
                "summary": {"assessment": "Up"},
            },
            "nvidia/nemotron-3-ultra-550b-a55b": {
                "summary": {"assessment": "Up"},
            },
            "deepseek-ai/deepseek-v4-pro": {
                "summary": {"assessment": "Up"},
            },
            "deepseek-ai/deepseek-v4-flash": {
                "summary": {"assessment": "Up"},
            },
        },
    }
    (models_with_variants / "nvidia_scan.json").write_text(json.dumps(scan))
    return models_with_variants


@pytest.fixture
def nvidia_scan_mixed(tmp_path: Path, models_with_variants: Path) -> Path:
    """Scan with one model unauthorized, others in various states."""
    scan = {
        "metadata": {"provider": "nvidia"},
        "models": {
            "google/gemma-4-31b-it": {
                "summary": {"assessment": "Up"},
            },
            "nvidia/nemotron-3-ultra-550b-a55b": {
                "summary": {"assessment": "Up"},
            },
            "deepseek-ai/deepseek-v4-pro": {
                "summary": {"assessment": "unauthorized"},
            },
            "deepseek-ai/deepseek-v4-flash": {
                "summary": {"assessment": "down"},
            },
        },
    }
    (models_with_variants / "nvidia_scan.json").write_text(json.dumps(scan))
    return models_with_variants


@pytest.fixture
def nvidia_output_config() -> ProviderConfig:
    return ProviderConfig(
        keys=["NVIDIA_KEY_TIMALOSI", "NVIDIA_KEY_CASTOR", "NVIDIA_KEY_POLLUX"],
        output_path=Path("/tmp/litellm-nvidia.yaml"),
        litellm_prefix="nvidia_nim",
        rpm=40,
    )


@pytest.fixture
def gemini_output_config() -> ProviderConfig:
    return ProviderConfig(
        keys=["GEMINI_KEY_TIMALOSI", "GEMINI_KEY_TIM", "GEMINI_KEY_CASTOR", "GEMINI_KEY_A", "GEMINI_KEY_POLLUX"],
        output_path=Path("/tmp/litellm-gemini.yaml"),
        litellm_prefix="gemini",
        rpm=15,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestGenerateProviderYaml:
    def test_basic_generation(self, models_with_variants: Path, nvidia_output_config: ProviderConfig):
        """Happy path: generates YAML with all models replicated for each key."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        assert result is not None

        parsed = yaml.safe_load(result)
        model_list = parsed["model_list"]
        assert len(model_list) == 4 * 3  # 4 provider_ids × 3 keys

    def test_no_scan_file_includes_all(self, models_with_variants: Path, nvidia_output_config: ProviderConfig):
        """When no scan file exists, all models are included."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)
        model_names = {e["model_name"] for e in parsed["model_list"]}
        assert "nvidia_nim/gemma-4-31b-it" in model_names
        assert "nvidia_nim/nemotron-3-ultra-550b-a55b" in model_names
        assert "nvidia_nim/deepseek-v4-pro" in model_names
        assert "nvidia_nim/deepseek-v4-flash" in model_names

    def test_excludes_ledger_blocked(self, nvidia_scan_mixed: Path, nvidia_output_config: ProviderConfig):
        """Ledger-blocked targets are excluded; scan files alone no longer gate."""
        from model_manager.domain import blocks

        config = AppConfig(
            data_dir=nvidia_scan_mixed,
            providers={"nvidia": nvidia_output_config},
        )
        blocks.record_observation(
            config, [blocks.provider_key("nvidia", "deepseek-ai/deepseek-v4-pro")],
            blocked=True, reason="scan assessment: unauthorized", source="scan",
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)

        # blocked provider_id is gone...
        model_names = {e["model_name"] for e in parsed["model_list"]}
        assert "nvidia_nim/deepseek-v4-pro" not in model_names
        # ...but unblocked entries are included regardless of scan files
        assert "nvidia_nim/deepseek-v4-flash" in model_names

    def test_includes_dead_models(self, nvidia_scan_mixed: Path, nvidia_output_config: ProviderConfig):
        """Models with 'down' status should still be included."""
        config = AppConfig(
            data_dir=nvidia_scan_mixed,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)
        model_names = {e["model_name"] for e in parsed["model_list"]}
        assert "nvidia_nim/deepseek-v4-flash" in model_names

    def test_key_replication(self, models_with_variants: Path, nvidia_output_config: ProviderConfig):
        """Each model should appear once per configured API key."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)

        # Count entries for a single model
        gemma_entries = [e for e in parsed["model_list"] if e["model_name"] == "nvidia_nim/gemma-4-31b-it"]
        assert len(gemma_entries) == 3  # 3 keys

        keys_used = {e["litellm_params"]["api_key"] for e in gemma_entries}
        assert keys_used == {
            "os.environ/NVIDIA_KEY_TIMALOSI",
            "os.environ/NVIDIA_KEY_CASTOR",
            "os.environ/NVIDIA_KEY_POLLUX",
        }

    def test_rpm_in_params(self, models_with_variants: Path, nvidia_output_config: ProviderConfig):
        """RPM should be included in litellm_params."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)
        entry = parsed["model_list"][0]
        assert entry["litellm_params"]["rpm"] == 40

    def test_model_name_uses_last_segment(self, models_with_variants: Path, nvidia_output_config: ProviderConfig):
        """Model name should derive from the last / segment of provider_id."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)
        model_names = {e["model_name"] for e in parsed["model_list"]}

        assert "nvidia_nim/gemma-4-31b-it" in model_names
        assert "nvidia_nim/nemotron-3-ultra-550b-a55b" in model_names  # full last segment, no stripping
        assert "nvidia_nim/deepseek-v4-flash" in model_names

    def test_no_provider_config_raises(self, models_with_variants: Path):
        """Missing provider output config should raise RuntimeError."""
        config = AppConfig(data_dir=models_with_variants)  # no providers
        with pytest.raises(RuntimeError, match="No output configuration"):
            yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)

    def test_no_keys_raises(self, models_with_variants: Path):
        """Provider config with empty keys should raise RuntimeError."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={
                "nvidia": ProviderConfig(
                    keys=[],
                    output_path=Path("/tmp/out.yaml"),
                    litellm_prefix="nvidia_nim",
                ),
            },
        )
        with pytest.raises(RuntimeError, match="No API keys"):
            yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)

    def test_no_entries_raises(self, models_with_variants: Path):
        """Provider with no matching provider_ids in models.json should raise."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={
                "bogus": ProviderConfig(
                    keys=["KEY"],
                    output_path=Path("/tmp/out.yaml"),
                    litellm_prefix="bogus",
                ),
            },
        )
        with pytest.raises(RuntimeError, match="No entries generated"):
            yaml_gen.generate_provider_yaml(config, "bogus", dry_run=True)

    def test_gemini_generation(self, models_with_variants: Path, gemini_output_config: ProviderConfig):
        """Gemini provider should generate correctly."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={"gemini": gemini_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "gemini", dry_run=True)
        assert result is not None
        parsed = yaml.safe_load(result)
        model_list = parsed["model_list"]
        # gemini has 1 provider_id (gemma-4-31b-it) × 5 keys
        assert len(model_list) == 5
        entry = model_list[0]
        assert entry["model_name"] == "gemini/gemma-4-31b-it"
        assert entry["litellm_params"]["rpm"] == 15
        assert entry["litellm_params"]["model"] == "gemini/gemma-4-31b-it"

    def test_output_writes_file(self, models_with_variants: Path, nvidia_output_config: ProviderConfig, tmp_path: Path):
        """Non-dry-run should write YAML to the output path."""
        output_file = tmp_path / "output.yaml"
        config = AppConfig(
            data_dir=models_with_variants,
            providers={
                "nvidia": ProviderConfig(
                    keys=nvidia_output_config.keys,
                    output_path=output_file,
                    litellm_prefix=nvidia_output_config.litellm_prefix,
                    rpm=nvidia_output_config.rpm,
                ),
            },
        )
        yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=False)
        assert output_file.exists()
        content = output_file.read_text()
        assert "nvidia_nim/gemma-4-31b-it" in content
        assert "os.environ/NVIDIA_KEY_TIMALOSI" in content

    def test_api_base_included(self, models_with_variants: Path):
        """When api_base is configured, it should appear in litellm_params."""
        cfg = ProviderConfig(
            keys=["TEST_KEY"],
            output_path=Path("/tmp/out.yaml"),
            litellm_prefix="ollama",
            api_base="https://ollama.com",
        )
        config = AppConfig(
            data_dir=models_with_variants,
            providers={
                "nvidia": ProviderConfig(
                    keys=["TEST_KEY"],
                    output_path=Path("/tmp/out.yaml"),
                    litellm_prefix="nvidia_nim",
                    rpm=40,
                ),
                # models.json doesn't have ollama provider_ids in test data,
                # but we can test that nvidia entries get api_base if set
            },
        )
        # patch the provider config to include api_base
        config.providers["nvidia"].api_base = "https://custom.api.com"
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)
        entry = parsed["model_list"][0]
        assert entry["litellm_params"]["api_base"] == "https://custom.api.com"

    def test_generate_all_providers(self, models_with_variants: Path, nvidia_output_config: ProviderConfig):
        """Test that the function iterates all provider_ids and generates valid YAML."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)
        for entry in parsed["model_list"]:
            assert "model_name" in entry
            assert "litellm_params" in entry
            assert "model" in entry["litellm_params"]
            assert "api_key" in entry["litellm_params"]

    def test_provider_map_flag_not_emitted_as_model(
        self, tmp_path: Path, nvidia_output_config: ProviderConfig
    ):
        """The include_in_litellm sentinel inside a provider map is not a model."""
        import json as _json

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "models.json").write_text(_json.dumps({
            "meta": {},
            "models": {
                "m": {
                    "display_name": "M", "family": "x", "default_variant": "standard",
                    "variants": {
                        "standard": {
                            "aa_slug": None,
                            "provider_ids": {
                                "nvidia": {
                                    "org/real-model": {},
                                    "include_in_litellm": True,
                                },
                            },
                            "include_in_litellm": True,
                        },
                    },
                },
            },
        }))
        config = AppConfig(
            data_dir=data_dir,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)
        model_names = {e["model_name"] for e in parsed["model_list"]}
        assert "nvidia_nim/real-model" in model_names
        assert "nvidia_nim/include_in_litellm" not in model_names

    def test_provider_level_exclusion_not_emitted(
        self, tmp_path: Path, nvidia_output_config: ProviderConfig
    ):
        """A provider map marked include_in_litellm=False is never emitted."""
        import json as _json

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "models.json").write_text(_json.dumps({
            "meta": {},
            "models": {
                "m": {
                    "display_name": "M", "family": "x", "default_variant": "standard",
                    "variants": {
                        "standard": {
                            "aa_slug": None,
                            "provider_ids": {
                                "nvidia": {
                                    "org/excluded": {},
                                    "include_in_litellm": False,
                                },
                            },
                        },
                        "included": {
                            "aa_slug": None,
                            "provider_ids": {"nvidia": {"org/kept": {}}},
                        },
                    },
                },
            },
        }))
        config = AppConfig(
            data_dir=data_dir,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        parsed = yaml.safe_load(result)
        model_names = {e["model_name"] for e in parsed["model_list"]}
        assert "nvidia_nim/kept" in model_names
        assert "nvidia_nim/excluded" not in model_names

    def test_provider_exclusion_is_provider_scoped(
        self,
        tmp_path: Path,
        nvidia_output_config: ProviderConfig,
        gemini_output_config: ProviderConfig,
    ):
        """Excluding a provider keeps the variant's other provider mappings."""
        import json as _json

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "models.json").write_text(_json.dumps({
            "meta": {},
            "models": {
                "m": {
                    "display_name": "M", "family": "x", "default_variant": "standard",
                    "variants": {
                        "standard": {
                            "aa_slug": None,
                            "provider_ids": {
                                "nvidia": {
                                    "org/shared": {},
                                    "include_in_litellm": False,
                                },
                                "gemini": {"g-flash": {}},
                            },
                        },
                        "nvidia-only": {
                            "aa_slug": None,
                            "provider_ids": {"nvidia": {"org/nv-only": {}}},
                        },
                    },
                },
            },
        }))
        config = AppConfig(
            data_dir=data_dir,
            providers={"nvidia": nvidia_output_config, "gemini": gemini_output_config},
        )

        nvidia_names = {
            e["model_name"]
            for e in yaml.safe_load(
                yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
            )["model_list"]
        }
        assert "nvidia_nim/nv-only" in nvidia_names
        assert "nvidia_nim/shared" not in nvidia_names

        gemini_names = {
            e["model_name"]
            for e in yaml.safe_load(
                yaml_gen.generate_provider_yaml(config, "gemini", dry_run=True)
            )["model_list"]
        }
        assert "gemini/g-flash" in gemini_names


def _write_models(data_dir: Path, variants: dict) -> None:
    data_dir.mkdir(exist_ok=True)
    (data_dir / "models.json").write_text(json.dumps({
        "meta": {},
        "models": {
            "m": {
                "display_name": "M", "family": "x", "default_variant": "standard",
                "variants": variants,
            },
        },
    }))


def _gen(data_dir: Path, provider_cfg: ProviderConfig, provider: str = "gemini") -> list[dict]:
    config = AppConfig(data_dir=data_dir, providers={provider: provider_cfg})
    result = yaml_gen.generate_provider_yaml(config, provider, dry_run=True)
    assert result is not None
    return yaml.safe_load(result)["model_list"]


def _gemini_cfg(**kwargs) -> ProviderConfig:
    base: dict = {
        "keys": ["GEMINI_KEY_A"],
        "output_path": Path("/tmp/litellm-gemini.yaml"),
        "litellm_prefix": "gemini",
    }
    base.update(kwargs)
    return ProviderConfig(**base)


class TestEntryLimits:
    def test_config_fallback_full_set(self, tmp_path: Path):
        """With nothing in models.json, all config defaults flow through."""
        data_dir = tmp_path / "data"
        _write_models(data_dir, {
            "standard": {"aa_slug": None, "provider_ids": {"gemini": {"gemini/flash": {}}}},
        })
        entries = _gen(data_dir, _gemini_cfg(rpm=15, tpm=1_000_000, rpd=1500,
                                             max_parallel_requests=10, weight=2))
        params = entries[0]["litellm_params"]
        assert params["rpm"] == 15
        assert params["tpm"] == 1_000_000
        assert params["rpd"] == 1500
        assert params["max_parallel_requests"] == 10
        assert params["weight"] == 2

    def test_variant_limits_disable_config_fallback(self, tmp_path: Path):
        """Any variant-wide limit makes models.json authoritative: config ignored."""
        data_dir = tmp_path / "data"
        _write_models(data_dir, {
            "standard": {
                "aa_slug": None,
                "limits": {"rpm": 10},
                "provider_ids": {"gemini": {"gemini/flash": {}}},
            },
        })
        entries = _gen(data_dir, _gemini_cfg(rpm=15, tpm=1_000_000))
        params = entries[0]["litellm_params"]
        assert params["rpm"] == 10
        assert "tpm" not in params  # config tpm must not leak in

    def test_provider_entry_beats_config(self, tmp_path: Path):
        """Explicit provider-entry rpm=5 beats config rpm=15."""
        data_dir = tmp_path / "data"
        _write_models(data_dir, {
            "standard": {
                "aa_slug": None,
                "provider_ids": {"gemini": {"gemini/flash": {}, "limits": {"rpm": 5}}},
            },
        })
        entries = _gen(data_dir, _gemini_cfg(rpm=15))
        assert entries[0]["litellm_params"]["rpm"] == 5

    def test_provider_entry_merges_with_variant(self, tmp_path: Path):
        """Provider-entry overrides per field, variant-wide fills the rest."""
        data_dir = tmp_path / "data"
        _write_models(data_dir, {
            "standard": {
                "aa_slug": None,
                "limits": {"rpm": 10, "tpm": 500_000},
                "provider_ids": {"gemini": {"gemini/flash": {}, "limits": {"rpm": 5}}},
            },
        })
        entries = _gen(data_dir, _gemini_cfg(rpm=15, tpm=1_000_000))
        params = entries[0]["litellm_params"]
        assert params["rpm"] == 5
        assert params["tpm"] == 500_000

    def test_other_provider_limits_do_not_block_config(self, tmp_path: Path):
        """Limits on another provider's entry don't disable config fallback here."""
        data_dir = tmp_path / "data"
        _write_models(data_dir, {
            "standard": {
                "aa_slug": None,
                "provider_ids": {
                    "gemini": {"gemini/flash": {}},
                    "nvidia": {"nvidia/flash": {}, "limits": {"rpm": 40}},
                },
            },
        })
        entries = _gen(data_dir, _gemini_cfg(rpm=15))
        assert entries[0]["litellm_params"]["rpm"] == 15

    def test_limits_sentinel_not_emitted_as_model(self, tmp_path: Path):
        """A provider-entry limits dict is metadata, never a model."""
        data_dir = tmp_path / "data"
        _write_models(data_dir, {
            "standard": {
                "aa_slug": None,
                "provider_ids": {"gemini": {"gemini/flash": {}, "limits": {"rpm": 5}}},
            },
        })
        entries = _gen(data_dir, _gemini_cfg(rpm=15))
        model_names = {e["model_name"] for e in entries}
        assert model_names == {"gemini/flash"}


class TestModelInfoId:
    """Verify deterministic ``model_info.id`` (<sanitized_model>@@<KEY_ENV_VAR>) across providers."""

    @pytest.mark.parametrize(
        ("provider", "prefix", "provider_id", "keys", "expected_ids"),
        [
            (
                "gemini",
                "gemini",
                "gemini-3.5-flash-lite",
                ["GEMINI_KEY_CASTOR", "GEMINI_KEY_POLLUX"],
                [
                    "gemini/gemini-3.5-flash-lite@@GEMINI_KEY_CASTOR",
                    "gemini/gemini-3.5-flash-lite@@GEMINI_KEY_POLLUX",
                ],
            ),
            (
                "nvidia",
                "nvidia_nim",
                "google/gemma-4-31b-it",
                ["NVIDIA_KEY_POLLUX"],
                ["nvidia_nim/google/gemma-4-31b-it@@NVIDIA_KEY_POLLUX"],
            ),
            (
                "ollama",
                "ollama",
                "gemma4:31b",
                ["OLLAMA_KEY_TIMALOSI"],
                ["ollama/gemma4-31b@@OLLAMA_KEY_TIMALOSI"],
            ),
            (
                "openrouter",
                "openrouter",
                "nemotron:free",
                ["OPENROUTER_KEY_TIMALOSI"],
                ["openrouter/nemotron-free@@OPENROUTER_KEY_TIMALOSI"],
            ),
        ],
    )
    def test_model_info_id_per_provider(
        self,
        tmp_path: Path,
        provider: str,
        prefix: str,
        provider_id: str,
        keys: list[str],
        expected_ids: list[str],
    ):
        data_dir = tmp_path / "data"
        _write_models(
            data_dir,
            {
                "standard": {
                    "aa_slug": None,
                    "provider_ids": {provider: [provider_id]},
                },
            },
        )
        cfg = ProviderConfig(
            keys=keys,
            output_path=tmp_path / f"litellm-{provider}.yaml",
            litellm_prefix=prefix,
        )
        entries = _gen(data_dir, cfg, provider=provider)
        actual_ids = [e["model_info"]["id"] for e in entries]
        assert actual_ids == expected_ids
        assert len(actual_ids) == len(set(actual_ids))

    def test_model_info_id_unique_across_model_list(
        self, models_with_variants: Path, nvidia_output_config: ProviderConfig
    ):
        """Every entry in model_list has a unique <sanitized_model>@@<KEY_ENV_VAR> model_info.id."""
        config = AppConfig(
            data_dir=models_with_variants,
            providers={"nvidia": nvidia_output_config},
        )
        result = yaml_gen.generate_provider_yaml(config, "nvidia", dry_run=True)
        assert result is not None
        entries = yaml.safe_load(result)["model_list"]
        ids = [e["model_info"]["id"] for e in entries]
        assert len(ids) == len(entries)
        assert len(ids) == len(set(ids))
        for entry in entries:
            model = entry["litellm_params"]["model"].replace(":", "-")
            key_env = entry["litellm_params"]["api_key"].removeprefix("os.environ/")
            assert entry["model_info"]["id"] == f"{model}@@{key_env}"

    def test_duplicate_keys_deduplicated_for_unique_ids(self, tmp_path: Path):
        """Duplicate keys in config do not produce duplicate model_info.id entries."""
        data_dir = tmp_path / "data"
        _write_models(
            data_dir,
            {
                "standard": {
                    "aa_slug": None,
                    "provider_ids": {"gemini": ["gemini-3.5-flash-lite"]},
                },
            },
        )
        cfg = _gemini_cfg(keys=["GEMINI_KEY_CASTOR", "GEMINI_KEY_CASTOR"])
        entries = _gen(data_dir, cfg, provider="gemini")
        assert len(entries) == 1
        assert entries[0]["model_info"]["id"] == "gemini/gemini-3.5-flash-lite@@GEMINI_KEY_CASTOR"

    def test_derive_model_info_id_keyless_fallback(self):
        """Keyless deployments fall back to a deterministic @@LOCAL suffix."""
        assert yaml_gen._derive_model_info_id("ollama/kimi-k2.6", None) == "ollama/kimi-k2.6@@LOCAL"
        assert yaml_gen._derive_model_info_id("ollama/kimi-k2.6", "") == "ollama/kimi-k2.6@@LOCAL"
        assert (
            yaml_gen._derive_model_info_id("gemini/gemini-3.5-flash-lite", "os.environ/GEMINI_KEY_CASTOR")
            == "gemini/gemini-3.5-flash-lite@@GEMINI_KEY_CASTOR"
        )
        assert (
            yaml_gen._derive_model_info_id("openrouter/google/gemma-4-31b-it:free", "os.environ/OPENROUTER_KEY_TIMALOSI")
            == "openrouter/google/gemma-4-31b-it-free@@OPENROUTER_KEY_TIMALOSI"
        )