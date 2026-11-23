# Plan: scoped model-list scan (`models scan`)

Status: implemented 2026-11-21; finished (ledger cleanup + live check) 2026-11-23.
Date: 2026-11-15 (plan), 2026-11-21 (implementation), 2026-11-23 (verification)

## Implementation summary

| Step | Where | State |
| :--- | :--- | :--- |
| Provider-level exclusion guard | `yaml_gen.py` + 2 tests | done (2026-11-15) |
| `MappedTarget` / `iter_mapped_targets` / `iter_provider_ids` / `update_scan_status` | `domain/models.py`; `yaml_gen` and `blocks._mapped_pids` rewired | done |
| `resolve_scan_params` / `summarize_history` extraction | `domain/providers.py` | done |
| Scoped scan module | `domain/model_scan.py` (`resolve_targets`, `run_model_scan`, `save_model_scan`, `load_model_scan`) | done |
| `models scan` CLI | `cli/models.py` | done |
| Schedule swap + `schedule.full_provider_scan` | `domain/schedule.py`, `config.py`, `cli/schedule.py` status | done |
| Dashboard source, dead `_load_scan_results` removal | `dashboard.py`, `yaml_gen.py` | done |
| Docs | `README.md`, `docs/config-guide.md` | done |
| Tests | `tests/test_model_scan.py` (14), `tests/test_schedule.py`, `tests/test_blocks.py`, `tests/test_cli.py`, `tests/test_yaml_gen.py` | done, 368 passing |
| Ledger cleanup (`limits` keys) | live `model_blocks.json`, backup `model_blocks.json.bak-20261123T195554Z` | done 2026-11-23: 427 → 425 entries |
| Live end-to-end check | temp data dir, `models scan --provider openrouter --max-scans 1` | done 2026-11-23: HTTP 200, TTFT 1463 ms, doc + `models.json` updated, healthy → ledger empty |

## Problem

`execute_schedule_pipeline` step 4 (`domain/schedule.py:431-449`) calls
`providers.scan_provider_models` for every provider, which probes **every model in
the provider's fetch cache**, not the models the library actually ships.

Measured on the current data dir:

| Provider | cache probes | mapped ∩ cache | unmapped probed | conc / delay | est. per cycle |
| :--- | ---: | ---: | ---: | :--- | ---: |
| HuggingFace | 1000 | 5 | 995 | 1 / 600 ms | 11.8 min |
| Gemini | 49 | 13 | 36 | 1 / 600 ms | 1.7 min |
| NVIDIA | 83 | 9 | 74 | 10 / 0 | 0.1 min |
| Ollama | 24 | 17 | 7 | 10 / 0 | ~0 |
| OpenRouter | 17 | 3 | 14 | 10 / 0 | ~0 |
| **Total** | **1173** | **47** | **1126** | | **~13.6 min** |

`schedule.max_scans` defaults to 2, so **~27 min per weekly run is spent probing
models that never appear in a generated config**. Scoped to mapped targets it is
~30 s per cycle.

Unmapped results are also useless downstream:

- Generation gates on the blocks ledger, not scan files (`yaml_gen.py:272-300`).
  `yaml_gen._load_scan_results` is defined at `yaml_gen.py:60` and never called.
- `model_blocks.json` holds 385 entries, 346 of them scan-sourced, against only 47
  mapped targets — roughly 300 entries describe models nothing reads.

## Decisions taken

1. Write a **new** file `data_dir/model_scan.json`; leave `<provider>_scan.json`
   untouched. `providers scan` / `scan-all` keep their full-cache semantics.
2. Ledger stays **global, last-write-wins**. No schema change: `provider:<provider>/<pid>`
   plus derived `litellm:<model_name>` keys are already source-agnostic
   (`blocks.py:93-114`).
3. The weekly run uses the scoped scan **instead of** the full provider scan.
4. Target set is **mapped ∩ fetched** — never probe IDs the provider no longer lists,
   so fetch-absence ledger semantics are preserved.
5. Exclusions are respected **by default** at both levels
   (variant `include_in_litellm: false`, provider entry `include_in_litellm: false`);
   `--include-excluded` opts back in for pre-flight testing.

## Design

### 1. Shared mapping helper — `domain/models.py`

One place that knows how `models.json` encodes mappings, so the scan cannot drift
from the generators (and the `limits` bug below cannot recur).

```python
PROVIDER_MAP_META_KEYS = frozenset({"include_in_litellm", "limits"})

@dataclass(frozen=True)
class MappedTarget:
    provider: str   # lowercase key under provider_ids, e.g. "nvidia"
    pid: str
    include: bool   # False iff variant- or provider-level exclusion applies


def iter_mapped_targets(models_data: dict) -> Iterator[MappedTarget]:
    """Yield every (provider, pid) mapping with its effective inclusion flag."""
```

- `yaml_gen._PROVIDER_MAP_META_KEYS` and `yaml_gen._iter_provider_ids` move here;
  `yaml_gen` imports them (no cycle: `models.py` imports only `config` + `storage`).
- `blocks._mapped_pids` is reimplemented on top of this helper.
- Legacy list-valued `provider_ids` entries stay supported (`include=True`).

### 2. Target resolution — new module `domain/model_scan.py`

```python
def resolve_targets(
    config: AppConfig,
    *,
    providers: list[str] | None = None,
    include_excluded: bool = False,
    filter_str: str | None = None,
) -> tuple[dict[str, list[str]], list[str]]:
    """Return ({provider: [pid, ...]}, warnings)."""
```

Rules, in order:

1. `iter_mapped_targets` over `models.json`.
2. Drop `include=False` unless `include_excluded`.
3. Restrict to `providers` when given (case-insensitive against `Provider.name`
   and the `models.json` key).
4. Intersect with the fetch cache `provider.path_fn(config)` (shape:
   `{"models": [{"id": ...}]}`). Missing/unreadable cache → provider skipped and a
   warning appended (`"nvidia: no cache, run fetch first"`), never an exception.
5. `filter_str` substring match on `pid`.
6. Preserve `models.json` insertion order for stable output and diffs.

Read-only: no ledger writes, no probing. Used by `--dry-run` too.

### 3. Execution — `domain/model_scan.py`

Per-provider scan params: extract the existing `_tunable` block from
`providers.scan_provider_models` (`providers.py:207-223`) into

```python
def resolve_scan_params(config: AppConfig, provider: Provider) -> tuple[int, int, int]:
    """(concurrency, delay_between_models_ms, cycle_delay_sec) with config overrides."""
```

Summary math (`availability`, `avg_latency`, `assess_scan_results`) is currently
inline at `providers.py:266-277`; extract

```python
def summarize_history(history: dict[str, list[PingResult]]) -> dict[str, dict[str, Any]]
```

and use it from both call sites so the two scans cannot diverge.

```python
def run_model_scan(
    config: AppConfig,
    targets: dict[str, list[str]],
    *,
    max_scans: int | None = None,      # defaults to config.scan_count
    debug: bool = False,
    on_provider_start: Callable[[str, int], None] | None = None,
    on_cycle: Callable[[str, int, dict[str, PingResult]], None] | None = None,
    on_result: Callable[[dict[str, Any]], None] | None = None,   # per-pid summary
) -> dict[str, Any]:
```

Per provider: `discovery.scan_models(provider.probe_id, api_key, pids, concurrency=..., delay_between_models_ms=..., debug=debug)`
repeated up to `max_scans` cycles, `time.sleep(cycle_delay)` between cycles.

After each provider finishes (not at the very end, so an interrupt keeps finished work):

1. fold assessments: `blocks.record_assessment_observations(config, provider_key, assessments)`
2. write back `models.json` scan status via extracted
   `models.update_scan_status(config, provider_key, summaries) -> bool`
   (moved from `providers.py:290-307`, identical fields: `availability`,
   `avg_latency`, `assessment`, `scan_timestamp`)
3. `save_model_scan(config, doc)` rewrite

### 4. File shape — `data_dir/model_scan.json`

```json
{
  "metadata": {
    "timestamp": "2026-11-15T09:00:00Z",
    "cycles": 2,
    "scanned": 47,
    "up": 44,
    "empty": 0,
    "providers": ["gemini", "nvidia", "ollama"]
  },
  "providers": {
    "nvidia": {
      "models": {
        "<pid>": {
          "history": [ { "...": "PingResult fields" } ],
          "summary": { "availability": 1.0, "avg_latency": 812.4, "assessment": "Good" }
        }
      }
    }
  }
}
```

`metadata.scanned/up/empty` aggregate across providers. No TTFT/TPS fields: the
provider probe is TTFB-only, so those belong to `litellm_scan.json` alone.

### 5. CLI — `models scan`

Registered on `models_app` in `cli/models.py`.

| Flag | Default | Meaning |
| :--- | :--- | :--- |
| `--provider`, `-p` | all providers in `models.json` | repeatable or comma-separated; case-insensitive |
| `--include-excluded` | off | also scan models excluded from LiteLLM config (variant or provider level) |
| `--filter`, `-f` | none | substring match on provider id |
| `--max-scans` | `config.scan_count` | cycles per model (schedule passes `schedule.max_scans`) |
| `--dry-run` | off | print resolved targets and counts, probe nothing |
| `--json` | off | emit `model_scan.json` document instead of tables |
| `--debug` | off | write `debug_scan_<provider>_<ts>.json` like `providers scan` |

Behavior:

- live per-provider header (`▶ nvidia: 9 targets`), then per-target lines in the
  `litellm scan` style (`✓ nvidia_nim/minimax-m3: up` / `! ...: unauthorized`)
- one final table per provider: id, status, availability, avg latency, assessment
  (reuse `_assessment_color` from `cli/common.py`)
- no targets after resolution → `"Nothing to scan: no mapped models present in the
  provider caches."` + `typer.Exit(1)`
- exit 0 when every provider completed, even if individual probes failed
  (matching `providers scan`); exit 1 only on config/cache errors

### 6. Schedule

- `config.ScheduleConfig` gains `full_provider_scan: bool = False`.
- `execute_schedule_pipeline` step 4 becomes the scoped scan:

  ```python
  targets, warnings = model_scan.resolve_targets(config)
  summary = model_scan.run_model_scan(config, targets, max_scans=config.schedule.max_scans)
  results["steps"].append(f"models scan: {summary['scanned']} models, {summary['cycles']} cycles")
  ```

  `run_model_scan` folds ledger + writes `models.json`, so the existing
  `blocks.record_assessment_observations` call in the loop is dropped.
- When `schedule.full_provider_scan` is true, the old per-provider loop still runs
  afterwards and logs `providers scan-all: completed for N/M providers`
  (deep sweep, opt-in).
- Docstring phase list updated: step 4 is now "model-list scan (mapped ∩ fetched;
  full provider scan only when `schedule.full_provider_scan`)".
- `get_schedule_status` reports the new flag.

### 7. Dashboard

`dashboard._collect_transient_signals` (`dashboard.py:46-76`) gains
`model_scan.json` as a source, reading
`providers.<prov>.models.<pid>.summary.assessment` through the same
`dead`/`ratelimited`/`weak` filter. No generation impact.

### 8. Bug fixes bundled in

**a. `blocks._mapped_pids` treats the `limits` metadata key as a model id.**
`blocks.py:160-174` skips keys starting with `include_` only, so a provider entry
carrying `limits` (11 variants do; e.g. `gemini-3.1 / flash-lite / gemini`) yields a
phantom model named `limits`. This is **already in production**: the ledger holds

```
provider:gemini/limits -> {"blocked_since": "2026-10-17T06:00:19Z",
                           "reason": "absent from provider fetch", "source": "fetch"}
litellm:gemini/limits  -> (same)
```

and `record_fetch_observations` re-creates them on every run because no provider
ever lists a model called `limits`. Reimplementing `_mapped_pids` on
`iter_mapped_targets` fixes the cause; the two existing keys need a **one-off manual
delete** after deploy (`model_blocks.json`, or `doctor` output confirms they are gone).
Regression test: `tests/test_blocks.py::test_mapped_pids_skips_limits_metadata`.

**b. Dead code:** remove `yaml_gen._load_scan_results` (no callers) to stop
suggesting that scan files drive generation.

**c. `yaml_gen` ignored provider-level exclusions — implemented.** The generator
skipped variant-level `include_in_litellm: false` but never checked
`provider_ids[provider]["include_in_litellm"] is False`, unlike `fallbacks.py:92`,
`model_group_aliases.py:108`, `tags.py:96`, `dashboard.py:123`, `radar.py:176`.

Fixed in `yaml_gen.generate_provider_yaml` (`yaml_gen.py`, after the provider-map
lookup and before `_iter_provider_ids`):

```python
if (
    isinstance(provider_ids_map, dict)
    and provider_ids_map.get("include_in_litellm") is False
):
    continue
```

Exclusion is provider-scoped: the same variant's other provider mappings are still
emitted. Regression tests added in `tests/test_yaml_gen.py`:
`test_provider_level_exclusion_not_emitted`,
`test_provider_exclusion_is_provider_scoped`.

Observed effect on the current library (`--dry-run`, before vs after):
`gemini/gemini-3.1-pro-preview` (5 key replicas) is no longer emitted for Gemini.
`minimax-m3` on NVIDIA was already suppressed by a ledger block, so its deployed
entry is stale for a different reason — it disappears from `litellm-nvidia.yaml` on
the next real generate either way.

This makes the code match what `docs/config-guide.md:173` already promises: "a
per-provider `include_in_litellm: false` key inside a provider's dictionary excludes
that provider for the variant". No doc change needed for the guard itself.

Edge case inherited from the variant-level rule: if *every* mapped target of a
provider is excluded, generation still raises "No entries generated" (not the
empty-`model_list` path used for fully-blocked providers). No provider in the current
library hits this; leave the behavior consistent with variant exclusions.

## Out of scope (needs a separate decision)

1. **Probe timeout** stays the hardcoded 10 s in `discovery.probe_model`
   (`discovery.py:491`). Threading `probe_timeout_sec` through
   `ProviderScanConfig` and both scans is a small change; say the word and it folds
   into this plan.
2. **Ledger pruning.** ~300 unmapped scan-sourced entries remain after this change.
   Deleting them is safe (nothing reads them) but destructive; recommend a
   `doctor`/`models prune-blocks` command rather than implicit cleanup.
3. Provider scan files keep full-cache contents, so nothing changes for the dashboard
   coverage view.

## Tests

New `tests/test_model_scan.py`:

- target resolution: mapped ∩ cache; pids absent from cache dropped; provider with no
  cache → warning, no exception
- exclusions: variant-level and provider-level skipped by default; `--include-excluded`
  includes both; `limits`/`include_in_litellm` never become targets
- `--provider` filter: case-insensitive, repeatable, comma-separated
- doc shape: `metadata` aggregates, nested `providers.<p>.models`, atomic-ish write
- ledger folding: `up` releases, `unauthorized` blocks with `source="scan"`, transient
  labels neither block nor release
- `models.json` writeback: same fields as `providers scan`, untouched for unscanned pids

Updated:

- `tests/test_schedule.py`: step 4 replaced (mock `model_scan.run_model_scan`), assert
  `"models scan: N models, 2 cycles"`, `max_scans` forwarded, `full_provider_scan=true`
  still calls `scan_provider_models`
- `tests/test_blocks.py`: `_mapped_pids`/`record_fetch_observations` no longer produce a
  `limits` key
- `tests/test_cli.py`: `models scan --dry-run` output, empty-target exit 1
- `tests/test_yaml_gen.py`: helper move stays behavior-neutral **except** the new
  provider-level exclusion tests listed in 8c (already added and green)

## Docs

- `README.md`: `models scan` row in the models table; `providers scan*` rows gain a
  note that they probe every cached model (ad-hoc deep sweep); `schedule run`
  description updated to "model-list scan".
- `docs/config-guide.md`: `schedule.full_provider_scan` row; new "Model-list scan
  (`model_scan.json`)" subsection; Availability Blocks section notes the second source
  and last-write-wins.

## Implementation order (all done)

0. ~~`yaml_gen` provider-level exclusion guard + two regression tests~~ — done 2026-11-15.
1. ~~`domain/models.py`: `MappedTarget`, `iter_mapped_targets`, `update_scan_status`;
   rewire `yaml_gen` + `blocks._mapped_pids`~~ — done.
2. ~~`providers.py`: extract `resolve_scan_params` + `summarize_history`, use them in
   `scan_provider_models`~~ — done.
3. ~~`domain/model_scan.py`: `resolve_targets`, `run_model_scan`, `save_model_scan`,
   `load_model_scan`~~ — done.
4. ~~`cli/models.py`: `models scan` command + dry-run~~ — done.
5. ~~`schedule.py` + `ScheduleConfig.full_provider_scan`; update docstring/status~~ — done.
6. ~~Dashboard source; remove dead `_load_scan_results`~~ — done.
7. ~~Docs; then the one-off ledger cleanup of the two `limits` keys~~ — done
   2026-11-23 (backup `model_blocks.json.bak-20261123T*`).

## Verification

```bash
uv run model-manager models scan --dry-run           # 36 targets, per-provider counts (2026-11-23)
uv run model-manager models scan --provider nvidia --json | head -40
uv run model-manager models list | grep -c "Unknown"  # scan status populated
uv run model-manager doctor                           # no limits key, blocks sane
uv run model-manager litellm generate config gemini --dry-run | grep -c gemini-3.1-pro-preview  # 0
uv run model-manager schedule run --help              # pipeline steps documented
uv run python -m pytest -q                            # 368 passing; `uv run pytest` breaks the
                                                      # tests.* import in test_blocked_provider.py (pre-existing)
```

Expected: `schedule run` scan phase drops from ~27 min to ~1 min. Generated configs
change only where the exclusion guard now applies (currently
`gemini/gemini-3.1-pro-preview`; `minimax-m3` on NVIDIA was already ledger-blocked).
