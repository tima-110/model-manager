# Evidence rules — what proves what

A claim without cited evidence is a guess. Cite file + timestamp for every claim.

## "Free on provider X"
Requires **all three**: (1) present in the provider's fetched list (cache file,
check `fetched_at`), (2) clean probe or Active/Good scan summary, (3) no
`model_blocks.json` entry. A catalog listing alone proves nothing (it may be
paid, gated, or stale).

## "Healthy / ready to serve"
`litellm_scan.json` `up` status with a fresh timestamp beats any upstream scan
(proxy-level proof > upstream ping). Between upstream sources, prefer the most
recent: `models scan` (`model_scan.json`) is the routine mapped-only sweep,
`<provider>_scan.json` the full-cache deep sweep; both write the same summary
shape and fold into `models.json`. State which one you're citing.
Single samples are noisy — say so when the record is thin.

## "New version of Y"
Naming-pattern match **plus** same family/creator check from the fetched
metadata. kimi-k2 → kimi-k3 counts; similar slugs from different creators do
not. Recommend map-to-variant only when the `aa_slug` lineage matches.

## "Tier N needs attention"
Resolve the alias to its target first (`aliases resolve tierN`), then evaluate
the *target*. A tier alias is never evidence of health by itself.

## "Should be removed / EOL"
Requires a retirement marker (410, retired/removed/EOL message, catalog
absence across two fetches) — never a single 500/503/429, which are transient
by policy. Check `model_blocks.json` reason before asserting.

## "Belongs in tier N" (estimated, for unmapped models)
Use `models tag tier --dry-run --json` after proposing explicit `aa_slug` /
`bl_slug` mappings. Each provider is min-max normalized independently over the
live eligible cohort (top 1, bottom 0, zero span 0.5); composite = mean of
available normalized providers, never counting missing providers as zero. Apply
`tags.tier1_min_ratio` / `tier2_min_ratio` to the live leader. Do not average raw
AA and BL values or use legacy intelligence/coding/agentic dimensions. Label the
result **estimated** until mappings are confirmed and `models tag tier` runs.
BL contributes only when its mapped record is ranking-eligible Supported.

## "No score data"
State `unscored — needs discovery`. Never tier, rank, or recommend inclusion
of an unscored model beyond suggesting discovery.

## "Community standing" (model assessments only)
Always use web search — never declare it unanswerable from local data alone.
Report reception signals: launch coverage, benchmark commentary, community
pickup (HuggingFace likes/downloads, OpenRouter usage rank if findable),
known issues. Two to three dated findings with sources; state plainly what you
could not find.

## Staleness rule
Every health claim states its data age (`scan_timestamp`, file mtimes). Older
than the last scheduled run = say so explicitly.
