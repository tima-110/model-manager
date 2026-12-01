# Lessons Learned — model-manager

Project-specific insights. If an entry turns out to apply broadly to other
projects using the same tool or pattern, copy it to ~/practices/lessons.md.

### 2026-09-28: Block-Aware Tier Tags With Alias Cascade
**Context:** Tier tags were pure score math over all variants, so dead/blocked high-scorers pinned the scale and aliases could point at unservable targets; `schedule run` never re-tagged.
**Insight:** Band tiers over the live set only (scored + unblocked + LiteLLM-included, leader = best live composite), strip `tier-*` from non-live variants, and cascade alias picks (tier2 falls back to tier1 value, tier3 to tier2) so all three aliases stay defined whenever ≥1 live model exists. Tagging runs post-scan/pre-generate in the schedule pipeline plus a re-tag in the Phase-B repass. `include_in_litellm` keys inside provider_ids maps are by-design exclusion flags, not junk — skip `include_*` keys at each call site.
**Apply when:** Tier/alias health diverges from scores, or a tier alias resolves to a dead target.
**Global?** No — specific to this project's tier/alias/block-ledger design.
### 2026-05-25: Variant-Based Model Mapping
**Context:** Mapping provider-specific model IDs to Artificial Analysis (AA) scores.
**Insight:** A simple key-value alias map is insufficient because different providers may offer different versions (variants) of the same model (e.g., quantized vs. full), each with different performance indices.
**Apply when:** Building a mapping layer where one conceptual entity can have multiple performance profiles across different providers.

### 2026-07-25: NVIDIA API Model Metadata via NVCF Functions
**Context:** Enriching NVIDIA model fetch with deployment status and model details.
**Insight:** The `/v1/models` endpoint at `integrate.api.nvidia.com` is an OpenAI-compatible listing with only 4 fields (id, object, created, owned_by). The per-model `/v1/models/{id}` returns the same 4 fields. Model metadata is available via the separate NVCF functions API at `api.nvcf.nvidia.com/v2/nvcf/functions`, which returns deployment status (ACTIVE/INACTIVE/DEGRADING), health endpoints, and creation timestamps. Matching between the two APIs requires name normalization: strip the owner prefix from v1 IDs and the `ai-` prefix from NVCF function names. About 47% of v1 models can be matched to NVCF functions. There is no public pricing/free-tier API — the only way to determine availability is to probe endpoints directly. The LiteLLM cost map (local file) has context window and pricing for ~18 NVIDIA models and could be cross-referenced as a future enrichment.
**Apply when:** Working with NVIDIA's model catalog API.
**Global?** Yes — NVIDIA's API structure is consistent across projects.`

### 2026-09-26: Sentinel Flags Inside ID Maps Leak Into Generated Model Names
**Context:** Deployed `litellm-gemini-test.yaml` contained 10 phantom `gemini/include_in_litellm` routes that LiteLLM could never serve.
**Insight:** `models.py` stores the `include_in_litellm` flag as a sibling key inside provider_ids maps, and every generator iterated all map keys as model IDs. Any map with the flag set (not exactly `False`) emitted a phantom model into model_list, fallbacks, and aliases. Fixed centrally in `_iter_provider_ids` with a metadata-key denylist so all collectors/generators are covered at once.
**Apply when:** Iterating a JSON map that mixes entity IDs with metadata flags — filter flags at the single iterator, not at each call site.
**Global?** Yes — sentinel-keys-beside-IDs is a recurring JSON-convention hazard in any codegen pipeline.
### 2026-10-07: pipx Name Collision Pulled Wrong PyPI Package
**Context:** `model-manager` command missing / `mm --help` showed a scientific-model-runs tool instead of the LiteLLM CLI. `pipx list` showed model-manager 0.8 (mwort/modelmanager) exposing `mm`/`modelmanager`, while local pyproject is 1.1.3 exposing `model-manager`.
**Insight:** `pipx install model-manager` resolves the name on PyPI, not the local project — a generic name collision silently installs the wrong tool. Fix is `pipx uninstall model-manager` then `pipx install -e .` from the project root, and verify with `pipx list` (version + exposed apps) and `model-manager --version`.
**Apply when:** A pipx-installed CLI shows unexpected commands/version, or `which <cmd>` is empty while `pipx list` claims it is installed — check the exposed app names vs pyproject `[project.scripts]`.
**Global?** No — specific to this project's generic PyPI name, though the check generalizes.

### 2026-11-03: Live State Lives in platformdirs, Not ./data/
**Context:** Looking for freshly fetched provider model JSONs after a fetch; checked `./data/` first (per user's mental model) and found only stale Aug-12 copies.
**Insight:** `config.py` resolves `data_dir` via `platformdirs.user_data_dir("model-manager")` → `~/.local/share/model-manager/`. All fetches (`*_available_models.json`, `models.json`, `model_scores.json`, scans) land there; `./data/` in the repo root is legacy/stale and never written by the CLI. Check mtimes before trusting either location.
**Apply when:** Searching for model/fetch/scan JSON files in this project.
**Global?** No — specific to this project's config layout, though "CLI state goes to platformdirs, not the repo" is a common Python packaging pattern.

### 2026-10-15: VNC D-Bus Session Isolation Breaks GNOME Keyring
**Context:** Accessing GNOME Keyring (`model-manager auth list`) inside a VNC session (Budgie/TigerVNC) timed out after 120s with `org.freedesktop.DBus.Error.TimedOut` on `org.freedesktop.secrets`.
**Insight:** VNC `xstartup` scripts commonly run `unset DBUS_SESSION_BUS_ADDRESS && exec dbus-run-session <desktop>`, which spins up an isolated ephemeral D-Bus session bus. Because `gnome-keyring-daemon` is already running on the systemd user bus (`/run/user/$UID/bus`), requests to `org.freedesktop.secrets` on the isolated bus trigger auto-activation. The activated daemon detects an existing keyring daemon on the machine and exits, causing the isolated D-Bus daemon to hang for 120s. Pointing `DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus"` and publishing `DISPLAY` and `XAUTHORITY` via `dbus-update-activation-environment` / `systemctl --user import-environment` connects the VNC desktop to the existing GNOME Keyring daemon without needing separate wallet software.
**Apply when:** Secret Service / keyring timeouts or auth hangs in VNC, RDP, or non-GNOME graphical sessions.
**Global?** Yes — applies to any Linux VNC/remote desktop setup accessing GNOME Keyring or Secret Service.

### 2026-11-05: AA Retired Legacy /api/v2/data/* Endpoints — 410 With Migration Link
**Context:** `scores fetch` started failing with HTTP 410 after Artificial Analysis shut down `https://artificialanalysis.ai/api/v2/data/llms/models` on 2026-11-04 23:59 GMT.
**Insight:** The 410 JSON body embedded the migration guide URL (`/data-api/migrate-v2-data`) and a `Link: rel="deprecation"` header named the sunset date — read the error response before searching. The documented replacement is not a drop-in: `/api/v2/language/models/free` (free tier; `/language/models` is Pro and 403s our key) paginates at 200/page where the legacy path returned all ~723 in one response, `median_time_to_first_token_seconds`/`median_output_tokens_per_second` moved under a `performance` object, and AA has permanently discontinued `artificial_analysis_coding_index`/`artificial_analysis_agentic_index` (documented "always null"). Fixed `fetch_aa_data` to walk `pagination.has_more` (no raw write on mid-pagination failure, so a partial catalog never replaces the full one) and added `_perf_metric` preferring the nested `performance` value with legacy top-level fallback. Caveat unresolved: 347 models that had TTFT/TPS on Nov 3 now return null performance — pruned measurements vs. free-tier field limits is indistinguishable without a Pro key.
**Apply when:** Any AA endpoint 410s/404s, or `model_scores.json` suddenly shows null ttft/tps — re-diff the response schema, don't just swap the URL.
**Global?** Yes — appended to `~/practices/lessons.md` as the API-retirement pattern.

### 2026-11-28: Provider Normalization Must Share the Live Cohort
**Context:** Adding BenchLM alongside AA and replacing the old dimension average with cross-provider normalized scores.
**Insight:** Min-max normalization is cohort-dependent. Compute each provider's anchors over the same live eligible variants used by tiering, ignore missing providers rather than substituting zero, use 0.5 for zero-span providers, and derive values at read time. Tier aliases and fallback ordering must receive that same live cohort or blocked/dead models can silently pin a scale again.
**Apply when:** Changing score providers, normalization rules, tier bands, alias picks, or fallback ordering.
**Global?** No — the live-cohort rule is tied to this project's block ledger and alias/fallback behavior.

### 2026-11-28: Schema Sync Must Migrate Every Linked State File
**Context:** Real-copy validation of the provider-score v2 migration initially showed variant snapshots migrating while `model_scores.json` stayed legacy until a later fetch.
**Insight:** A synchronization command that reads legacy data and writes only one of its linked files leaves a partially migrated system. Persist both the score cache and model snapshots with separate non-overwriting backups and idempotent second-run behavior. Also validate against real backup values: variants with `intelligence: null` and only retired agentic values correctly become unscored when AA=Intelligence; performance data still survives.
**Apply when:** Changing persisted schemas that are duplicated or joined across JSON files.
**Global?** No — the AA semantics are project-specific, though the full-state validation pattern generalizes.

### 2026-12-01: Generated HTML Pages Need a Browserless Render Check
**Context:** Verifying radar/dashboard output after changing their client-side rendering; the Chrome DevTools MCP refused to launch (`Missing X server to start the headful browser`) and only static HTML/JSON assertions were available.
**Insight:** Single-file generated pages can be validated without a browser in two cheap steps: extract the inline `<script>` and run `node --check` for syntax, then concatenate a minimal DOM shim (element registry keyed by `id`, no-op `classList`/`addEventListener`, returning `[]` from `querySelectorAll`) *before* the extracted script and run it under node — because the script's own `renderMeta(); renderAll();` tail then executes. Fire synthetic `change`/`click` events and inspect the shim's `innerHTML`/`textContent` to assert rendering and formatting. Two shim details that break silently: an element selected via `document.querySelector("#matrix tbody")` must be registered explicitly, and `getElementById` lookups must resolve even when the script runs before the shim reads the source (read the HTML file with `fs` in the prelude rather than passing it in). Using `node --check` plus this shim caught what text grepping cannot: a full-precision composite float in the matrix, and hardcoded title/HUD labels.
**Apply when:** Changing any generated static HTML/dashboard artifact in this project when no display is available.
**Global?** Yes — the "extract, node --check, shim-and-run" pattern applies to any tool that emits single-file HTML with inline JS.
