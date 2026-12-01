# model-manager

A professional CLI tool for managing model performance rankings and identifier aliases for LiteLLM installations.

## Prerequisites
- Python $\ge$ 3.12
- `pipx` installed
- An Artificial Analysis API Key for AA scores (BenchLM's public export needs no key)

## Installation
Install the tool in editable mode for development:
```bash
pipx install -e .
```

## Quick Start
1. **Initialize** (writes the default config if absent, checks secrets, shows next steps):
   ```bash
   model-manager init
   ```
2. **Store your API keys** (OpenRouter, Artificial Analysis, NVIDIA, Ollama, Gemini, HuggingFace) — `init` prints the exact commands for any missing keys:
   ```bash
   model-manager auth set ARTIFICIAL_ANALYSIS_API_KEY=your_key_here
   model-manager auth list
   ```
2. **Fetch latest benchmark scores** and sync them into your library:
   ```bash
   model-manager scores fetch
   model-manager scores sync
   ```
3. **Discover provider models**:
   ```bash
   model-manager providers fetch-all
   # or a single provider:
   model-manager providers openrouter fetch
   ```
4. **Map a model to its performance identity** (guided workflow):
   ```bash
   model-manager models discover my-model
   ```
5. **Auto-assign tier tags** relative to the normalized live-composite leader:
   ```bash
   model-manager models tag tier
   ```
6. **Generate LiteLLM configs**:
   ```bash
   model-manager litellm generate all
   ```
7. **Check health and view status**:
   ```bash
   model-manager doctor
   model-manager dashboard --no-open
   ```
8. **Automate it** (optional): install the background schedule to refresh scores, rescan, and regenerate configs on a timer:
   ```bash
   model-manager schedule install
   model-manager schedule status
   ```

## Global Options

These flags work on the root command and most subcommands:

| Flag | Description |
| :--- | :--- |
| `--version`, `-V` | Show version and exit. |
| `--config`, `-c PATH` | Path to a custom `config.toml`. |
| `--verbose` | Enable verbose output (root command). |
| `--help` | Show help for any command or subcommand. |
| `--json` | Where offered, emit machine-readable JSON instead of a Rich table. |

## Command Reference

### `init` — First-run bootstrap

```bash
model-manager init [--config PATH]
```

Writes the default `config.toml` if none exists (never overwrites), verifies the data directory, lists supported providers with Stored/Missing key status, prints exact `auth set` commands for missing keys, and shows next steps.

### `models` — Manage the conceptual model library

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `models list` | List conceptual models with variants, providers, and scan status | `--config`, `--json` |
| `models scan` | Scan only the models mapped in `models.json` (mapped ∩ fetched); writes `model_scan.json`, folds results into the availability ledger, updates scan status | `--provider/-p` (repeatable or comma-separated), `--include-excluded`, `--filter/-f`, `--max-scans`, `--dry-run`, `--json`, `--debug`, `--config` |
| `models add MODEL` | Add or update a conceptual model | `MODEL` (required); `--family/-f`, `--display-name/-d`, `--default-variant/-v`, `--config`, `--json` |
| `models remove MODEL` | Remove a conceptual model from the library | `MODEL` (required); `--config`, `--json` |
| `models discover MODEL_ID` | Guided discovery and mapping of provider IDs to a conceptual model | `MODEL_ID` (required); `--provider/-p`, `--refresh`, `--yolo`, `--config` |
| `models variant remove MODEL VARIANT` | Remove one variant (and its provider mappings) from a model; refuses the last variant | `MODEL`, `VARIANT` (required); `--config`, `--json` |
| `models variant update MODEL VARIANT` | Include/exclude a variant (or one provider of a variant) from LiteLLM generation; set/clear rate limits | `MODEL`, `VARIANT` (required); `--litellm-disable`, `--litellm-enable`, `--litellm-disable-provider TEXT`, `--litellm-enable-provider TEXT`, `--rpm INT`, `--tpm INT`, `--rpd INT`, `--max-parallel INT`, `--weight FLOAT`, `--provider TEXT` (scope limits to one provider; omit for variant-wide), `--clear-limits`, `--config`, `--json` |
| `models tag tier` | Auto-assign `tier-1/2/3` tags to scored variants relative to the normalized live-composite leader | `--dry-run`, `--t1-ratio`, `--t2-ratio`, `--config`, `--json` |
| `models tag list` | List current tags per variant | `--config`, `--json` |
| `models tag set MODEL VARIANT TAG` | Manually add a tag to a variant | `MODEL`, `VARIANT`, `TAG`; `--config`, `--json` |
| `models tag remove MODEL VARIANT TAG` | Remove a tag from a variant | `MODEL`, `VARIANT`, `TAG`; `--config`, `--json` |
| `models fallback list` | List user-defined per-variant fallback targets | `--model/-m`, `--variant/-v`, `--config`, `--json` |
| `models fallback add MODEL VARIANT TARGET` | Append one fallback target to a variant | `MODEL`, `VARIANT`, `TARGET` (required); `--config`, `--json` |
| `models fallback set MODEL VARIANT TARGETS...` | Replace the full ordered fallback list for a variant | `MODEL`, `VARIANT`, `TARGETS` (required); `--config`, `--json` |
| `models fallback remove MODEL VARIANT TARGET` | Remove one fallback target from a variant | `MODEL`, `VARIANT`, `TARGET` (required); `--config`, `--json` |
| `models fallback clear MODEL VARIANT` | Clear all user-defined fallbacks from a variant | `MODEL`, `VARIANT` (required); `--config`, `--json` |

User-defined fallbacks pin the head of a variant's generated chain: `generate fallbacks` expands them first in user order (targets that are Dead on every provider are parked at the end of the chain), then appends the auto-generated tail, ordered by score. Nothing you configure disappears silently: any target that could not be served as written (blocked, excluded, unregistered, cycle-dropping) leaves a `# user fallback '...' ...` comment at the end of that chain in the generated YAML. Targets accept short form (`gemini-3.7` resolves via the target's `default_variant`) or full `model/variant`. Unknown targets, self-edges, and cycle-closing writes are rejected. Also reachable as `models variant fallback ...`.

### `scores` — Manage AA and BenchLM score ingestion

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `scores fetch` | Fetch latest scores from Artificial Analysis (AA) and BenchLM (BL) | `--provider/-p aa\|bl\|all` (default `all`), `--config` |
| `scores sync` | Merge all cached provider scores into variants in `models.json` | `--config` |
| `scores list` | List raw provider scores and normalized composites | `--provider/-p aa\|bl\|all`, `--filter/-f`, `--refresh`, `--selected-models`, `--config`, `--json` |

Bare `scores fetch` attempts **both** providers. AA needs `ARTIFICIAL_ANALYSIS_API_KEY`; BL downloads BenchLM's public `leaderboard.json` and manifest without a key. Each provider is validated and saved independently: a failure leaves the other provider's last-good data intact, but standalone `scores fetch` exits non-zero if any requested provider failed.

BL stores only ranking-eligible **Supported** overall scores from the published leaderboard. Estimated rows remain only in the raw download and are skipped for scoring. BL provenance includes the dataset version, ranking mode, timestamps, checksum-validated raw export, and `Data from BenchLM.ai` attribution. See [BenchLM's data terms](https://benchlm.ai/data) (CC BY-NC 4.0 and separate commercial-use conditions).

`--selected-models` joins variants through both `aa_slug` and `bl_slug`. `--filter` matches name or slug. `--refresh` fetches the selected provider(s) before listing and warns before falling back to cached data. Legacy score files are backed up with a unique `pre-provider-v2` filename before their first v2 write.

### `aliases` — Manage model identifier mappings

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `aliases resolve IDENTIFIER` | Resolve a provider ID or conceptual model ID to details and scores | `IDENTIFIER` (required); `--config` |
| `aliases add MODEL` | Add/update a mapping; omit provider flags to create a skeleton model | `MODEL` (required); `--variant` (default `standard`), `--family`, `--display-name`, `--aa-slug`, `--bl-slug`, `--provider`, `--provider-id`, `--config` |
| `aliases discover PROVIDER IDS` | Suggest mappings for unmapped IDs (comma-separated) | `PROVIDER`, `IDS` (required); `--config` |
| `aliases audit IDS` | Report mapping coverage for a comma-separated ID list | `IDS` (required); `--config` |

### `advisor` — High-level model selection and comparison

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `advisor compare IDS` | Compare multiple models side-by-side (AA/BL/normalized composite) | `IDS` comma-separated (required); `--config` |
| `advisor best` | Find best mapped model for a metric | `--metric aa\|bl\|composite` (default `composite`), `--config` |
| `advisor gaps IDS` | Report mapping gaps for a comma-separated ID list | `IDS` (required); `--config` |

### `providers` — Manage supported model providers

Top-level batch commands plus one `fetch`/`scan` pair per provider (`openrouter`, `nvidia`, `ollama`, `gemini`, `huggingface`).

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `providers fetch-all` | Query all supported providers and save capabilities | `--probe`, `--config`, `--json` |
| `providers scan-all` | Scan health/performance of all supported providers | `--config`, `--filter/-f`, `--only-up`, `--only-down`, `--json`, `--max-scans`, `--debug` |
| `providers openrouter fetch` | Query current free OpenRouter models | `--probe`, `--config`, `--json` |
| `providers openrouter scan` | Scan health of OpenRouter models | `--config`, `--filter/-f`, `--only-up`, `--only-down`, `--json`, `--max-scans`, `--debug` |
| `providers nvidia fetch` | Query available NVIDIA models | `--probe`, `--config`, `--json` |
| `providers nvidia scan` | Scan health of NVIDIA models | `--config`, `--filter/-f`, `--only-up`, `--only-down`, `--json`, `--max-scans`, `--debug` |
| `providers ollama fetch` | Query available Ollama Cloud models | `--probe`, `--config`, `--json` |
| `providers ollama scan` | Scan health of Ollama models | `--config`, `--filter/-f`, `--only-up`, `--only-down`, `--json`, `--max-scans`, `--debug` |
| `providers gemini fetch` | Query available Gemini models | `--probe`, `--config`, `--json` |
| `providers gemini scan` | Scan health of Gemini models | `--config`, `--filter/-f`, `--only-up`, `--only-down`, `--json`, `--max-scans`, `--debug` |
| `providers huggingface fetch` | Query free HuggingFace models | `--probe`, `--config`, `--json` |
| `providers huggingface scan` | Scan health of HuggingFace models | `--config`, `--filter/-f`, `--only-up`, `--only-down`, `--json`, `--max-scans`, `--debug` |

`fetch` requires no key for OpenRouter; other providers need their key in the keychain. `scan` requires a provider cache (run `fetch` first) and probes **every** model in that cache — an ad-hoc deep sweep. For routine health data use `models scan`, which only probes the models your library actually ships. `--probe` verifies availability with a minimal request during fetch. `--debug` writes request/response logs to stdout and a timestamped JSON file.

### `auth` — Manage secure API keys in the system keychain

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `auth set KEY_NAME VALUE` | Store a key; also accepts `KEY=VALUE` as a single argument | `KEY_NAME`, `VALUE` |
| `auth delete KEY_NAME` | Remove a key from the keychain | `KEY_NAME` |
| `auth list` | Show Stored/Missing status for tracked keys | *(none)* |
| `auth update-env` | Export keychain keys to the scheduled service's env file (re-run after key changes) | `--output/-o` |

Tracked keys: `OPENROUTER_API_KEY`, `ARTIFICIAL_ANALYSIS_API_KEY`, `NVIDIA_API_KEY`, `OLLAMA_API_KEY`, `GEMINI_API_KEY`, `HF_TOKEN`.

### `litellm` — Manage LiteLLM service configuration

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `litellm config check` | Validate all LiteLLM configs: existence, parse, include resolution, alias/fallback references, fallback DAG | `--config` |
| `litellm cost-map build` | Merge upstream cost map with local overrides, save to service dir | `--config`, `--source-url` |
| `litellm generate all` | Generate all LiteLLM configuration files (all provider configs, fallbacks, aliases, and router_settings) | `--config`, `--dry-run`, `--build-cost-map`/`--cost-map` |
| `litellm generate config [PROVIDER]` | Generate LiteLLM YAML for one provider, or all with `--all-providers` | `[PROVIDER]` (`nvidia`, `gemini`, `ollama`, `openrouter`, `huggingface`); `--config`, `--output/-o`, `--dry-run`, `--all-providers` |
| `litellm generate fallbacks` | Generate fallbacks YAML from tier tags, provider scans, and user-defined variant fallbacks (user entries lead each chain) | `--config`, `--output/-o`, `--dry-run`, `--limit` (default `5`) |
| `litellm generate aliases` | Generate `model_group_alias` YAML (tier1/2/3) from tier tags and per-tier provider order | `--config`, `--output/-o`, `--dry-run` |
| `litellm generate router_settings` | Merge generated fallbacks + aliases into the stub `router_settings` file (stub never overwritten; stub aliases inherit their target's chain) | `--config`, `--output/-o`, `--dry-run`, `--stub`, `--from-files`, `--limit` (default `5`) |
| `litellm request-restart` | Request a restart of the LiteLLM service by logging a request entry | `--config`, `--reason/-r` |
| `litellm scan` | Probe every model served by the LiteLLM proxy (including aliases) with fixed-size streamed completions; records TTFT/throughput to `litellm_scan.json` | `--config`, `--base-url`, `--timeout` (default `180`), `--max-tokens` (default `256`), `--filter/-f`, `--models`, `--skip-aliases`, `--dry-run`, `--json` |

### `dashboard` — Generate a status dashboard

```bash
model-manager dashboard [--out PATH] [--git-push | --no-git-push] [--no-open] [--config PATH]
```

Generates the HTML status dashboard, including the Scores table (raw AA/BL plus the normalized composite, with a note defining the metric's 0–1 scale and per-provider coverage). Opens it in a browser by default; `--no-open` only prints the output path.
- `--out PATH`: Write the HTML artifact to an explicit path (overrides config).
- `--git-push` / `--no-git-push`: Force commit + push to Git on or off for this run (overrides `git_enabled`).

### `radar` — Generate the interactive benchmark radar

```bash
model-manager radar [--out PATH] [--git-push | --no-git-push] [--no-open] [--config PATH]
```

Generates a static, self-contained radar page (selectable AA/BL/normalized-composite quality versus cost — composite is the default, and each dimension reports its per-provider coverage so a missing provider reads as a gap rather than a zero; AA reference pinning, insight cards, evaluation matrix, YAML draft export) from local JSON files only — no network, no live proxy connection. Same flags as `dashboard`; configure defaults plus pre-pinned AA baselines under `[radar]` (`out_dir`, `out_file`, `git_enabled`, `git_branch`, `pinned_references`).

### `prices` — Manage the local price library

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `prices fetch` | Build `model_prices.json` from cost overrides + OpenRouter catalog + upstream cost map | `--source-url`, `--skip-openrouter`, `--skip-upstream`, `--config`, `--json` |
| `prices list` | List entries in the local price library | `--filter/-f`, `--config`, `--json` |

The radar page reads `model_prices.json` when present; models without a price sit on a labeled no-price rail. Run `prices fetch` to fill gaps.

### `doctor` — Diagnose tool health and environment

```bash
model-manager doctor [--config PATH] [--verbose/-v]
```

Prints a health report covering Python/package versions, config parse, data directory, JSON data files, secrets, provider caches, LiteLLM config, and the restart-request log. `--verbose` adds file sizes. Exits non-zero on failure.

### `reference-sets` — Manage model reference sets

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `reference-sets create NAME` | Create a new reference set | `NAME` (required); `--display-name/-d`, `--config`, `--json` |
| `reference-sets remove NAME` | Remove a reference set | `NAME` (required); `--config`, `--json` |
| `reference-sets add-item NAME MODEL VARIANT SLUG` | Add a model variant (and its AA slug) to a reference set | `NAME`, `MODEL`, `VARIANT`, `SLUG` (required); `--config`, `--json` |
| `reference-sets remove-item NAME MODEL VARIANT` | Remove a model variant from a reference set | `NAME`, `MODEL`, `VARIANT` (required); `--config`, `--json` |
| `reference-sets list` | List all defined reference sets and their items (with scores) | `--config`, `--json` |

### `schedule` — Automated background updates

| Command | Description | Arguments / Flags |
| :--- | :--- | :--- |
| `schedule install` | Install the OS service/timer (systemd user timer on Linux, launchd on macOS) and enable the schedule in config | `--frequency/-f` (`daily`, `hourly`, `weekly`; default `daily`), `--day/-d` (weekly only; default `monday`), `--time/-t` (`HH:MM`; default `02:00`), `--max-scans/-m` (default `2`), `--config` |
| `schedule status` | Show schedule configuration and whether the service file is installed | `--config` |
| `schedule run` | Execute the full pipeline immediately (scores → provider fetch → model-list scan → `generate all` → restart → poll + proxy validation scan → conditional re-generate + second restart → dashboard → prices → radar) | `--config`, `--env-file` |
| `schedule remove` | Stop, delete the service/timer and its secrets file, disable the schedule in config | `--config` |

Each run appends a `{timestamp, steps, errors}` record to `data_dir/schedule_runs.jsonl` and exits non-zero when any step errors, so timer failures show up in `systemctl status`. After each generate, configs are integrity-checked and the restart is skipped on failure — never bounce LiteLLM into invalid configs. The restart-request log (`restart_requests.jsonl`) is left untouched — an external watcher consumes it as restart orders.

Scheduled runs may fire without a login session (locked keychain), so `install` exports keychain keys to a `0600` env file next to the service definition (`~/.config/systemd/user/model-manager-schedule.env` on Linux, `~/Library/LaunchAgents/` on macOS), referenced via `EnvironmentFile=` and `--env-file`. Interactive runs without `--env-file` keep using the keychain. After changing keys, refresh with `auth update-env` (or re-run `schedule install`).

## Guided Discovery Workflow

The `models discover` command maps inference providers and benchmark identities:

1. **AA Identification**: Search the AA dataset and assign the correct `aa_slug` for the default variant.
2. **Variant Definition**: Optionally define additional functional variants (e.g. "fast", "cheap") and associate them with specific AA slugs.
3. **BL Identification**: Review Supported BenchLM suggestions with slug, name, creator, and score, then explicitly pick or skip a `bl_slug` for each unmapped variant. Multiple variants may share a BL identity when BenchLM does not distinguish host or quantization variants. `--yolo` skips BL suggestions rather than guessing an identity.
4. **Provider Mapping**:
   - **Strong Matches**: Automatically identified via AA for variants with slugs.
   - **Suggested Matches**: Fuzzy-matched from local provider caches (OpenRouter, NVIDIA, Ollama, Gemini, HuggingFace). Users can assign these to variants or skip them.

Variant snapshots contain `scores: {"AA": ..., "BL": ...}` plus separate `performance: {"ttft": ..., "tps": ...}` metadata. Useful flags: `--provider` to limit inference-provider search, `--refresh` to refresh provider caches and both score providers, and `--yolo` to accept non-BL matches non-interactively. `aliases add --bl-slug SLUG` is also available for explicit manual mappings.

## Model Mapping Architecture

The tool uses a hierarchical mapping system to group different provider IDs under a single performance identity:

```text
ROOT (JSON Object)
└── "conceptual-model-id" (e.g., "gemma-4-31b-it")
    ├── display_name: "Gemma 4 31B IT"
    ├── family: "google"
    ├── default_variant: "standard"
    └── variants (Object)
        └── "variant-name" (e.g., "standard", "quantized-low")
            ├── aa_slug: "gemma-4-31b-it"  <--- [ AA LINK IN model_scores.json ]
            ├── bl_slug: "gemma-4-31b"     <--- [ OPTIONAL BL LINK, separate namespace ]
            ├── scores: { "AA": 4.4, "BL": 45.3 }
            ├── performance: { "ttft": 1.11, "tps": 35.54 }
            ├── notes: "Official FP16 version"
            ├── fallbacks: ["other-model/standard", ...]  <--- [ USER-DEFINED chain head ]
            └── provider_ids (Object)
                ├── "google"
                │   └── [ "google/gemma-4-31b-it" ]
                ├── "openrouter"
                │   └── [ "openrouter/gemma-4-31b-it:free", "openrouter/gemma-4-31b-it" ]
                └── "nvidia"
                    └── [ "nvidia/gemma-4-31b-it" ]
```

This allows the system to perform a **reverse lookup**: it finds a provider ID in the tree and then "climbs up" to resolve the model's AA and BL scores through their respective slugs. Provider slug namespaces are never merged implicitly.

## Artifact Publishing

`model-manager` can automatically publish status artifacts (`dashboard.html`, `radar.html`) to a Git repository (e.g., a shared dashboards repo). Configure `[dashboard]` in `config.toml`:

```toml
[dashboard]
enabled = true
out_dir = "/path/to/dashboards-repo"
out_file = "dashboard.html"
git_enabled = true
git_branch = "main"
```

The `[radar]` table mirrors it (`out_dir`, `out_file = "radar.html"`, `git_enabled`, `git_branch`, plus `pinned_references`).

When `git_enabled = true` (or `--git-push` is passed), `dashboard`, `radar`, and `schedule run` automatically stage, check changes, commit with a timestamped message (`Update dashboard.html (...)` / `Update radar.html (...)`), and push to the remote repository. Git failures emit a stderr warning without causing the command or scheduled job to fail. Each `schedule run` also rebuilds `model_prices.json` (failures recorded, never fatal) before regenerating the radar page so it reads fresh prices.

## Configuration
Detailed configuration options can be found in the [Configuration Guide](docs/config-guide.md).
