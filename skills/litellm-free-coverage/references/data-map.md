# Data map — model-manager state files

All paths relative to `data_dir` (`~/.local/share/model-manager`) unless noted.
Config: `~/.config/model-manager/config.toml`.

## Library & scores
- `models.json` — curated library. `models.<id>.variants.<v>`: independent
  `aa_slug` / `bl_slug` score lookup keys, `scores: {AA, BL}` snapshot,
  `performance: {ttft, tps}`, `tags` (`tier-1/2/3` managed, others manual),
  `include_in_litellm` (user exclusion, never auto-modified),
  `provider_ids.<provider>.<pid>` → scan metadata (`availability`, `assessment`).
  `reference_sets.<id>`: named benchmark groups (`display_name`, `items[]` of
  `{model, variant, aa_slug}`) rendered in `dashboard.html` and pinnable as
  `refset/<id>` groups in `radar.html`. Variant-level `fallbacks[]`: ordered
  user-defined `model/variant` targets, expanded first (in user order) when
  the fallbacks YAML is generated, then the auto tail ordered by composite
  score. Targets Dead on every provider are parked at the end of the chain;
  Weak and unscanned copies are kept. Unservable user targets are never
  dropped silently: they leave a `# user fallback ...` comment at the end of
  the chain in the generated YAML.
- `model_scores.json` — v2 `providers.AA.models` and `providers.BL.models`, each
  keyed in its own source slug namespace with a scalar `score`. AA performance
  is separate. BL is published overall, ranking-eligible Supported evidence only;
  Estimated rows never enter processed scores. Metadata includes BL dataset and
  ranking versions. Legacy coding/agentic dimensions are retired.
- `aa_raw_response.json`, `bl_raw_response.json`, `bl_manifest.json` — raw
  source/provenance files. BL downloads are manifest-SHA-256 validated.

## Health & availability
- `model_scan.json` — routine health scan written by `models scan`: only the
  provider IDs mapped in `models.json` that the provider still lists (mapped ∩
  fetched), grouped per provider, same summary shape. Results are folded into
  `models.json` scan status and the block ledger. The weekly pipeline uses
  this; `<provider>_scan.json` below stays the ad-hoc full-cache sweep.
- `<provider>_scan.json` — per-model ping history + summary (`availability`,
  `avg_latency`, `assessment`: Good/Slow/Weak/Dead/Unsupported/Unknown/
  Ratelimited/Unauthorized/Not Found). Missing file = unscanned, not unhealthy.
- `litellm_scan.json` — proxy probe records (`status`, `ttft_ms`, `tps`,
  `reasoning_*`, `finish_reason`); `empty` = HTTP 200 with no usable chunks.
- `model_blocks.json` — availability ledger: targets excluded from generation
  with `{blocked_since, reason, code, source}`. Governed by `[blocking]`
  config; first clean observation releases. Never hand-edit the shape.

## Provider fetch caches (newcomer source for watch lists)
- `*_available_models.json`, `free_models.json`, `openrouter_free_models.json` —
  last fetched provider catalogs with `fetched_at`. Diff IDs against mapped
  `provider_ids` to find unmapped models; scores resolve via AA slug match.

## Generated outputs (`/etc/litellm/`)
- Per-provider `model_list` YAMLs (`*-test.yaml` = staging).
- `litellm-fallbacks.yaml`, `litellm-aliases.yaml` (tier1/2/3 only),
  `litellm-router_settings.yaml` (merged: stub hand aliases + generated tiers —
  the complete alias set lives here, and every alias inherits its target's
  fallback chain).
- `litellm-router_settings-stub.yaml` — hand-managed, never overwritten,
  never touched by automation. May reference paid models added outside the tool.
- `restart_requests.jsonl` — restart orders for the external watcher.
  Append-only; never write foreign record types here.
- `schedule_runs.jsonl`, `dashboard.html` (in `data_dir`) — run history, status page.
- `model_prices.json`, `radar.html` (in `data_dir`) — blended $/1M price
  library (overrides > OpenRouter > upstream) and the interactive radar
  snapshot; refreshed by every `schedule run` after the dashboard.
