---
name: model-list-manager
description: >
  Manage the model-manager conceptual library (models.json): add new models
  or versions, pick AA slugs, define variants, map provider IDs, remove
  models, enable/disable variants for LiteLLM, (re)tag tiers, manage
  reference sets, and set per-variant fallbacks. Use this skill whenever the
  user mentions adding a model, new model version, DeepSeek, discover, AA
  slug, variant, provider mapping, removing a model, enabling or disabling a
  variant, retagging, reference set, benchmark set, pinning a set, fallback,
  fallback order, or preferring one model over another, or asks whether the
  model list is missing anything — even if they don't mention model-manager. Runs the
  interactive guided discover workflow and asks before every write.
---

# Model List Manager — Add / Discover / CRUD for models.json

You manage the conceptual model library (`models.json`). The existing
`litellm-free-coverage` skill only *analyzes* coverage — you *change* the
library. Never assume a write; every mutation needs explicit user confirmation.

## Recon order (reads first, cheapest first)

1. `models list` — does the family/conceptual model already exist? What variants?
2. `scores list --filter <name>` — AA/BL source slugs, raw scores, normalized
   composite, and data age. Missing one provider mapping = missing that provider;
   neither AA nor BL = unscored variant. BL suggestions are Supported only.
3. Provider caches (`*_available_models.json`, `free_models.json`,
   `openrouter_free_models.json`) — who offers which provider IDs? Note
   `fetched_at` staleness.
4. `aliases resolve <id>` / `aliases discover <provider> <ids>` — what is
   already mapped vs unmapped.
5. Scan summaries (`model_scan.json` for the routine mapped-only sweep,
   `*_scan.json` for the full-cache sweep) + `model_blocks.json` — health per
   provider ID (cite timestamps; old "Good" is a rumor).

Detail: `references/crud-cheatsheet.md`. State-file layout: see
`../litellm-free-coverage/references/data-map.md`.

## Decision 0 — new conceptual model vs new variant

Dot/minor releases are new models (consistent with all AI providers):
`v4` → `v4.1`, `3.1` → `3.2`, `5.1` → `5.2` each get their own conceptual
model id (e.g. `deepseek-v4-1`). Variants are capability/cost tiers *within*
one version: `standard`/`pro`, `flash`, `flash-lite`, `cheap`, `fast`,
`non-reasoning`, quantized widths, `preview`. Ask when ambiguous; default rules:

- **New conceptual model** (`models add <id> --family --display-name`) when the
  version dot changes, family/architecture is new, or lineage is unrelated.
  DeepSeek V4.1 Flash = new model `deepseek-v4-1` with a `flash` variant
  (AA slug `deepseek-v4-1-flash`), NOT a variant under `deepseek-v4`.
- **New variant under existing model** only for same-version tiers
  (e.g. adding `flash-lite` to an existing `deepseek-v4-1` later).
- **Single-variant models**: when only one variant is known at add time, name it
  for its tier (`flash`, `standard`) AND set it as `--default-variant`
  (e.g. `models add deepseek-v4-1 --default-variant flash`). Confirm with user.
- Variant naming: kebab-case, tier-named (`flash`, `non-reasoning`,
  `flash-preview`), never version-qualified inside the variant key (version
  lives in the model id). Confirm the name with the user before writing.

## Workflow A — add + discover (the 3 phases `models discover` uses)

Walk the same three phases, confirming each before writing anything:

1. **AA slug identification** — `scores list --filter <name>`, pick exact slug
   per variant (e.g. `deepseek-v4-1-flash` AA:39.5). Reasoning only by default;
   skip `non-reasoning` slugs unless the user asks. When AA offers the same
   model at multiple reasoning efforts (High / XHigh / Max), prefer High/XHigh
   (what we run) over Max — but Max is fine when it is the only reasoning
   effort in the dataset; confirm with the user. No slug =
   unscored variant; say so plainly, never invent scores, never tier it.
2. **Variant definition** — new model entry vs variant of existing identity
   (Decision 0 above decides; when unsure, ask). Create skeleton
   via `aliases add <model> --variant <v> --aa-slug <slug>`; add `--bl-slug`
   only after explicitly identifying the Supported BenchLM record. Always run
   `scores sync` afterward to merge provider snapshots from `model_scores.json`.
3. **Score-provider mapping** — offer normalized name/creator BL suggestions but
   require selection; never auto-accept an ambiguous BL identity. `--yolo` skips BL.
4. **Provider mapping** — map ALL providers offering the model, always
   (`aliases discover <provider> <ids>` suggests; `models discover --provider`
   scopes). Exact form per provider ID:
   `aliases add <model> --variant <v> --provider <p> --provider-id <pid>`.
   Strong (AA) matches first, then fuzzy string suggestions — user
   confirms each mapping or skips only with explicit reason. Never subset
   providers silently; never `--yolo` without explicit approval.

Then verify: `models list`, `aliases resolve <new-id>`, `models tag tier --dry-run`
to preview tier effect.

## Workflow B — full CRUD

- **Remove**: `models remove <model>` — confirm model id, warn it drops all
  variants/mappings. Offer `variant update --litellm-disable` instead when the
  user just wants it out of generation.
- **Remove variant**: `models variant remove <model> <variant>` — deletes one
  variant and its provider mappings; the model's other variants survive. Refuses
  to remove the last variant (use `models remove` for that). If the removed
  variant was `default_variant`, the first remaining variant inherits it. Not
  reversible; confirm model/variant first and offer `variant update
  --litellm-disable` instead when the user only wants it out of generation.
- **Variant enable/disable**: `models variant update <model> <variant>
  --litellm-disable | --litellm-enable [--litellm-disable-provider <prov> |
  --litellm-enable-provider <prov>]` — per-variant or per-provider exclusion
  from LiteLLM generation. Never auto-modified; only at user request.
- **Variant inventory**: when the user asks what variants a model has or
  whether they are included/excluded, render one row per variant from
  `models list --json` with exactly these columns: variant | AA slug + scores
  | included/excluded (`include_in_litellm`) | tags | provider models
  (every `<provider>: <provider-id>`, or "(none mapped)"). Source of truth is
  `models list --json`, never the summary table.
- **(Re)tag**: `models tag tier [--dry-run]` previews tier-1/2/3 vs current
  leader; `tag set/remove <model> <variant> <tag>` for manual tags.
  Tiers shift as scores change — always report composite-vs-leader ratio.
- **Block-ledger triage (`model_blocks.json`)**: For mapped entries blocked
  `> 30` days, propose `--litellm-disable` when all providers on the variant
  are blocked/dead, or `--litellm-disable-provider <p>` when other providers
  remain viable. Unmapped entries (written by `record_assessment_observations`
  from provider scans) can be safely purged along with their `litellm:` mirror
  keys via `domain.blocks` (`load_ledger`/`save_ledger`): re-adding to
  `models.json` or re-scanning a still-listed catalog model re-records them.

## Workflow B2 — reference sets

Reference sets are named benchmark groups (e.g. `anthropic`, `frontier`) stored
as `reference_sets` in `models.json`. Each item points at a conceptual
model/variant plus its AA slug; scores shown come from `model_scores.json`.
Sets surface in `dashboard.html` and as pinnable groups (`refset/<id>`) in the
radar pin dropdown, where they draw grouped color-coded benchmark lines.

- **Read**: `reference-sets list [--json]` — sets, items, per-slug scores.
- **Create**: `reference-sets create <name> [--display-name <D>]` — confirm
  name + display name first. Idempotent (re-creating an existing set is a no-op).
- **Add item**: `reference-sets add-item <name> <model> <variant> <aa-slug>` —
  confirm the model/variant exists in `models list` and the slug resolves in
  `scores list --filter` first. Re-adding an existing model/variant upserts the
  slug. Prefer items whose variants are already mapped + scored; say plainly
  when a slug is unscored.
- **Remove item / set**: `reference-sets remove-item <name> <model> <variant>` /
  `reference-sets remove <name>` — confirm twice; removal is not reversible via
  CLI history (re-create re-adds an empty set).
- **Verify**: `reference-sets list`, then regenerate `dashboard` / `radar` so the
  set appears in the HTML outputs.

## Workflow B3 — user-defined variant fallbacks

Fallbacks pin the head of a variant's generated LiteLLM chain. They are
stored as `fallbacks` (ordered `model/variant` strings) on the variant in
`models.json`; the generator expands them first, in user order, with no
tier/rank filtering, then appends the auto tail ordered by composite score.
User entries are never truncated; unservable or blocked targets are skipped
with a warning and leave a `# user fallback ...` comment at the end of that
chain in the generated YAML, so nothing is removed silently; targets Dead on
every provider are parked at the end of the chain (Weak and unscanned copies
are kept). Reachable as `models fallback ...` (alias: `models variant
fallback ...`).

- **Read**: `models fallback list [--model <m>] [--variant <v>] [--json]` —
  current per-variant fallback targets.
- **Add**: `models fallback add <model> <variant> <target>` — appends one
  target. Short-form targets (`minimax-m2.7`) resolve via the target model's
  `default_variant`; confirm the resolved `model/variant` with the user.
- **Set**: `models fallback set <model> <variant> <targets...>` — replaces
  the full ordered list. An empty result removes the key (same as `clear`).
- **Remove / clear**: `models fallback remove <model> <variant> <target>` /
  `models fallback clear <model> <variant>` — `remove` also accepts legacy
  entries, so it cleans up anything `list` shows.
- **Write rules**: unknown model/variant targets are rejected — confirm each
  target exists in `models list` first. Self-edges are rejected. Writes that
  would close a variant-level cycle are rejected (the error names the cycle);
  propose an order without the back-edge instead. Confirm twice when `set`
  shortens or reorders an existing list.
- **Verify**: `models fallback list`, then regenerate the fallbacks YAML /
  `dashboard` and confirm the "User-Defined Variant Fallbacks" table renders.
- **Stub and generated aliases**: `litellm generate router_settings` appends a
  mirrored fallback entry per alias — hand-written stub aliases and the
  generated `tier1/2/3` aliases (`alias` gets its target's full chain
  verbatim; hand-written alias entries win; aliases pointing at chainless
  targets are skipped with a warning). Verify by grepping the generated router
  YAML for the alias key (e.g. `gemini-flash` matches `gemini-3.8-flash`'s
  chain, `tier1` matches `gemini-4-carbon`'s).

## Workflow B4 — health scan (`models scan`)

`models scan` probes only the provider IDs mapped in `models.json` that the
provider still lists (mapped ∩ fetched) — the routine sweep; `providers ...
scan` remains the full-cache deep sweep. It writes `data_dir/model_scan.json`,
folds assessments into the block ledger, and writes scan status
(`availability`, `avg_latency`, `assessment`, `scan_timestamp`) back into
`models.json`. Excluded mappings (variant- or provider-level
`include_in_litellm: false`) are skipped unless `--include-excluded`.

- **Scope**: `-p/--provider <p>` (repeatable or comma-separated) narrows it;
  `--filter/-f <substr>` narrows by provider-ID substring; `--max-scans`
  cycles per model (default: config `scan_count`); `--dry-run` lists targets
  only.
- **Approval**: it spends API calls and can flip ledger blocks (a healthy
  assessment releases, a hard-fail assessment blocks). Propose the scope and
  expected target count before running; never run it as a "read".
- **Verify**: `models list` for refreshed scan status, `doctor` blocked-models
  section, and `model_scan.json` `metadata.scanned` vs `up`.

## Workflow C — change packet

ALWAYS use this exact structure before any write:

```
## Proposed change: <model / variant / reference set / fallback>
- Type: <new conceptual model | new variant | remove | enable/disable | retag | reference set create/add-item/remove | fallback set/add/remove/clear>
- AA slug: <slug + scores + data age, or "unscored — no tier claim">
- Providers: <each provider ID + cache staleness + scan health>
- Exact commands:
    model-manager models add ... / aliases add ... / models discover ... / reference-sets ... / models fallback ...
- Expected effect: <tier placement, alias changes, LiteLLM inclusion, dashboard/radar visibility, fallback chain order>
- Needs approval: <what you must confirm before writing>
```

## Guardrails (why each exists)

- Confirm before every write to `models.json` (including `reference-sets`
  create/add-item/remove and `models fallback` add/set/remove/clear). Reads and `--dry-run` previews
  are always safe; writes change tiering, aliases, and downstream YAMLs.
- No `--yolo`, no `providers fetch-all`, no live scans (`models scan`,
  `providers ... scan`), no `scores fetch`, no `litellm generate` (even
  `--dry-run` is a separate skill's job), no `schedule install/remove` without
  explicit approval — they spend money, move files, or auto-accept mappings the
  user hasn't seen.
- Never touch hand-managed files: router stub, `keys.env`, paid YAMLs, keyring
  (read-only via `auth list`). `models.json` writes go through CLI commands,
  never hand-edited JSON.
- Every health claim carries its staleness: cite scan/cache timestamps.
