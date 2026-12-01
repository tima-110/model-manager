"""Dashboard generation: collect data and render self-contained HTML."""
from __future__ import annotations

import html
import json
from datetime import datetime
from pathlib import Path

import yaml

from model_manager.config import (
    AppConfig,
    get_dashboard_output_path,
    get_free_models_path,
    get_nvidia_models_path,
    get_ollama_models_path,
    get_gemini_models_path,
    get_huggingface_models_path,
    get_models_path,
    get_scores_path,
    get_raw_scores_path,
    get_litellm_cost_overrides_path,
    get_litellm_cost_map_output_path,
)
from model_manager.domain import blocks, storage, scores, scoring


def generate_dashboard(cfg: AppConfig, out_path: Path | None = None) -> Path:
    """Gather data, render HTML, write to output path. Returns output path."""
    data = _collect_data(cfg)
    html_content = _render_html(data)
    output = get_dashboard_output_path(cfg, override=out_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(html_content)
    return output


def _variant_tier(v_info: dict) -> str:
    """Return the tier-* tag for a variant, or empty string if untagged."""
    for t in v_info.get("tags", []):
        if t.startswith("tier-"):
            return t
    return ""


def _collect_transient_signals(cfg: AppConfig, litellm_rows: list[dict]) -> list[dict]:
    """Collect failing-but-not-blocked observations for display only.

    Sources: provider ``*_scan.json`` summaries with transient assessments,
    and proxy probe rows that failed without tripping the block list.
    Nothing here affects generation.
    """
    rows: list[dict] = []
    try:
        blocked_keys = {e["key"] for e in blocks.blocked_summary(cfg)}
    except Exception:
        blocked_keys = set()
    for prov in ("openrouter", "nvidia", "ollama", "gemini", "huggingface"):
        path = cfg.data_dir / f"{prov}_scan.json"
        if not path.exists():
            continue
        try:
            doc = json.loads(path.read_text())
        except Exception:
            continue
        for pid, info in (doc.get("models") or {}).items():
            label = ((info.get("summary") or {}).get("assessment") or "").strip()
            if label.lower() in ("dead", "ratelimited", "weak"):
                rows.append({"target": f"{prov}/{pid}", "status": label, "source": "scan"})
    from model_manager.domain import model_scan

    model_scan_doc = model_scan.load_model_scan(cfg) or {}
    for prov, block in (model_scan_doc.get("providers") or {}).items():
        for pid, info in ((block or {}).get("models") or {}).items():
            label = ((info.get("summary") or {}).get("assessment") or "").strip()
            if label.lower() in ("dead", "ratelimited", "weak"):
                rows.append({"target": f"{prov}/{pid}", "status": label, "source": "scan"})
    for rec in litellm_rows:
        status = str(rec.get("status", ""))
        name = str(rec.get("model", ""))
        keys = {f"litellm:{name}", f"alias:{name}"}
        if status not in ("up", "empty") and not (keys & blocked_keys):
            rows.append({"target": name, "status": f"{status} ({rec.get('code')})", "source": "proxy"})
    return rows[:50]


def _collect_data(cfg: AppConfig) -> dict:
    """Assemble all dashboard data into a plain dict."""
    version = _get_version()
    models_data = storage.load_models_data(cfg)
    all_scores = scores.list_all_scores(cfg)

    lib_models = models_data.get("models", {})
    meta = models_data.get("meta", {})

    # --- Model counts ---
    total_models = len(lib_models)
    total_variants = 0
    total_mappings = 0
    scored_mappings = 0  # provider IDs where the variant has AA scores
    excluded_variants = 0  # variants opted out of LiteLLM config
    tier_counts = {"tier-1": 0, "tier-2": 0, "tier-3": 0, "untagged": 0}

    # --- Health data per provider mapping ---
    health_rows: list[dict] = []

    for mid, m_info in lib_models.items():
        display_name = m_info.get("display_name", mid)
        family = m_info.get("family", "unknown")
        variants = m_info.get("variants", {})
        total_variants += len(variants)

        for vid, v_info in variants.items():
            included = v_info.get("include_in_litellm") is not False
            if not included:
                excluded_variants += 1

            tier = _variant_tier(v_info)
            tier_counts[tier if tier in tier_counts else "untagged"] += 1

            slug = v_info.get("aa_slug")

            provider_ids = v_info.get("provider_ids", {})
            for prov, pids in provider_ids.items():
                if prov.startswith("include_"):
                    continue
                if not isinstance(pids, dict):
                    continue

                prov_included = pids.get("include_in_litellm") is not False

                for pid, scan_data in pids.items():
                    if pid.startswith("include_"):
                        continue
                    total_mappings += 1
                    has_scores = bool(scoring.provider_scores(v_info))
                    if has_scores:
                        scored_mappings += 1

                    assessment = scan_data.get("assessment", "Unknown")
                    availability = scan_data.get("availability")
                    latency = scan_data.get("avg_latency")
                    scan_ts = scan_data.get("scan_timestamp")

                    health_rows.append({
                        "model": mid,
                        "display_name": display_name,
                        "variant": vid,
                        "tier": tier,
                        "provider": prov,
                        "provider_id": pid,
                        "assessment": assessment,
                        "availability": availability,
                        "latency": latency,
                        "scan_timestamp": scan_ts,
                        "has_scores": has_scores,
                        "litellm_included": included and prov_included,
                    })

    # --- Top scores list ---
    score_rows = _build_score_rows(lib_models, all_scores, scores.list_provider_scores(cfg, "BL"))
    score_coverage = {
        provider: sum(1 for row in score_rows if row[provider] is not None)
        for provider in ("AA", "BL")
    }
    score_coverage["composite"] = sum(
        1 for row in score_rows if row["composite"] is not None
    )

    # --- Reference sets ---
    reference_sets = models_data.get("reference_sets", {})

    # --- Provider snapshots ---
    providers = ["openrouter", "nvidia", "ollama", "gemini", "huggingface"]
    provider_paths = {
        "openrouter": (get_free_models_path(cfg), "OpenRouter"),
        "nvidia": (get_nvidia_models_path(cfg), "NVIDIA"),
        "ollama": (get_ollama_models_path(cfg), "Ollama"),
        "gemini": (get_gemini_models_path(cfg), "Gemini"),
        "huggingface": (get_huggingface_models_path(cfg), "HuggingFace"),
    }
    provider_snapshots = {}
    for key, (path, label) in provider_paths.items():
        snapshot = _parse_provider_cache(path)
        snapshot["label"] = label
        snapshot["mapped"] = _count_mapped_for_provider(lib_models, label)
        provider_snapshots[key] = snapshot

    # --- Cost map ---
    # --- LiteLLM config ---
    litellm_config_path = cfg.litellm_config_path
    litellm_config_valid = False
    litellm_config_error = None
    if litellm_config_path.exists():
        try:
            yaml.safe_load(litellm_config_path.read_text())
            litellm_config_valid = True
        except yaml.YAMLError as e:
            litellm_config_error = str(e)
        except PermissionError:
            litellm_config_error = "Permission denied"
        except OSError as e:
            litellm_config_error = str(e)
    else:
        litellm_config_error = "File not found"

    # --- Fallback chains (litellm-fallbacks.yaml & user-defined) ---
    fallbacks_path = cfg.litellm_fallbacks_path
    fallbacks_exists = False
    fallbacks_valid = False
    fallbacks_error = None
    fallback_chains: list[dict] = []
    if fallbacks_path.exists():
        fallbacks_exists = True
        try:
            doc = yaml.safe_load(fallbacks_path.read_text())
            raw_list = doc.get("fallbacks", []) if isinstance(doc, dict) else []
            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                for subject, names in entry.items():
                    if not isinstance(names, list):
                        continue
                    chain = [n for n in names if isinstance(n, str)]
                    fallback_chains.append({"subject": subject, "fallbacks": chain})
            fallbacks_valid = True
        except yaml.YAMLError as e:
            fallbacks_error = str(e)
        except PermissionError:
            fallbacks_error = "Permission denied"
        except OSError as e:
            fallbacks_error = str(e)
    fallback_chain_count = len(fallback_chains)
    fallback_entry_count = sum(len(c["fallbacks"]) for c in fallback_chains)

    user_variant_fallbacks: dict[str, list[str]] = {}
    for mid, m_info in lib_models.items():
        for vid, v_info in m_info.get("variants", {}).items():
            fbs = v_info.get("fallbacks")
            if fbs:
                user_variant_fallbacks[f"{mid}/{vid}"] = list(fbs)

    # --- LiteLLM proxy scan (litellm_scan.json) ---
    litellm_scan_path = cfg.data_dir / "litellm_scan.json"
    litellm_scan_rows: list[dict] = []
    litellm_scan_meta: dict = {}
    if litellm_scan_path.exists():
        try:
            scan_doc = json.loads(litellm_scan_path.read_text())
            if isinstance(scan_doc, dict):
                litellm_scan_meta = scan_doc.get("metadata", {})
                for rec in scan_doc.get("models", []):
                    if isinstance(rec, dict):
                        litellm_scan_rows.append(rec)
        except Exception:
            pass

    cost_overrides_path = get_litellm_cost_overrides_path(cfg)
    cost_output_path = get_litellm_cost_map_output_path(cfg)
    cost_overrides_count = 0
    if cost_overrides_path.exists():
        try:
            cost_overrides_count = len(json.loads(cost_overrides_path.read_text()))
        except Exception:
            pass

    cost_map_upstream_count = 0
    if cost_output_path.exists():
        try:
            cost_map_upstream_count = len(json.loads(cost_output_path.read_text()))
        except Exception:
            pass

    # --- Model reference table ---
    model_rows: list[dict] = []
    for mid, m_info in lib_models.items():
        display_name = m_info.get("display_name", mid)
        family = m_info.get("family", "unknown")
        variants = m_info.get("variants", {})
        default_variant = m_info.get("default_variant", "standard")

        variant_names = sorted(variants.keys())
        providers = set()
        default_tier = ""
        for vid, v_info in variants.items():
            if vid == default_variant:
                default_tier = _variant_tier(v_info)
            for p in v_info.get("provider_ids", {}):
                providers.add(p)

        model_rows.append({
            "model_id": mid,
            "display_name": display_name,
            "family": family,
            "variants": ", ".join(variant_names),
            "default_variant": default_variant,
            "tier": default_tier,
            "providers": ", ".join(sorted(providers)),
        })

    last_updated = meta.get("last_updated", None)

    return {
        "version": version,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_models": total_models,
        "total_variants": total_variants,
        "total_mappings": total_mappings,
        "scored_mappings": scored_mappings,
        "excluded_variants": excluded_variants,
        "tier_counts": tier_counts,
        "last_updated": last_updated,
        "health_rows": health_rows,
        "score_rows": score_rows,
        "score_coverage": score_coverage,
        "reference_sets": reference_sets,
        "all_scores": all_scores,
        "model_rows": model_rows,
        "provider_snapshots": provider_snapshots,
        "provider_coverage": f"{sum(1 for s in provider_snapshots.values() if s['count'] > 0)}/{len(providers)}",
        "cost_overrides_count": cost_overrides_count,
        "cost_map_entries": cost_map_upstream_count,
        "cost_overrides_path": str(cost_overrides_path),
        "cost_map_output_path": str(cost_output_path),
        "litellm_config": {
            "path": str(litellm_config_path),
            "valid": litellm_config_valid,
            "error": litellm_config_error,
            "exists": litellm_config_path.exists(),
        },
        "fallbacks": {
            "path": str(fallbacks_path),
            "exists": fallbacks_exists,
            "valid": fallbacks_valid,
            "error": fallbacks_error,
            "chains": fallback_chains,
            "chain_count": fallback_chain_count,
            "entry_count": fallback_entry_count,
            "user_variant_fallbacks": user_variant_fallbacks,
        },
        "litellm_scan": {
            "path": str(litellm_scan_path),
            "exists": litellm_scan_path.exists(),
            "meta": litellm_scan_meta,
            "rows": litellm_scan_rows,
        },
        "blocked": blocks.blocked_summary(cfg),
        "transient": _collect_transient_signals(cfg, litellm_scan_rows),
        "config": {
            "data_dir": str(cfg.data_dir),
            "scan_frequency": cfg.scan_frequency,
            "litellm_service_dir": str(cfg.litellm_service_dir),
            "litellm_config_path": str(cfg.litellm_config_path),
            "litellm_fallbacks_path": str(cfg.litellm_fallbacks_path),
            "litellm_cost_map_url": cfg.litellm_cost_map_url,
        },
        "paths": {
            "config_file": _find_config_path(cfg),
            "data_dir": str(cfg.data_dir),
            "models_json": str(get_models_path(cfg)),
            "scores_json": str(get_scores_path(cfg)),
            "raw_scores_json": str(get_raw_scores_path(cfg)),
            "provider_caches": [str(p[0]) for p in provider_paths.values()],
            "cost_map_output": str(cost_output_path),
            "fallbacks_path": str(fallbacks_path),
        },
    }


def _get_version() -> str:
    try:
        from importlib.metadata import version as v
        return v("model-manager")
    except Exception:
        return "unknown"


def _find_config_path(cfg: AppConfig) -> str:
    from model_manager.config import find_config
    path = find_config()
    return str(path) if path else "Not found"


def _parse_provider_cache(path: Path) -> dict:
    """Read a provider cache file and return basic stats."""
    if not path.exists():
        return {"count": 0, "available": False}
    try:
        data = json.loads(path.read_text())
        models_list = data.get("models", [])
        fetched_at = data.get("fetched_at")
        return {
            "count": len(models_list),
            "available": True,
            "fetched_at": fetched_at,
        }
    except Exception:
        return {"count": 0, "available": False}


def _count_mapped_for_provider(lib_models: dict, provider_label: str) -> int:
    """Count how many model variants have a mapping for this provider."""
    count = 0
    for mid, m_info in lib_models.items():
        for vid, v_info in m_info.get("variants", {}).items():
            provider_ids = v_info.get("provider_ids", {})
            for prov in provider_ids:
                if prov.lower() == provider_label.lower():
                    count += 1
    return count


def _build_score_rows(lib_models: dict, all_scores: dict, bl_scores: dict | None = None) -> list[dict]:
    """Build raw AA/BL and normalized composite entries for scored variants."""
    raw_by_key = {}
    variants = {}
    for mid, model_info in lib_models.items():
        for vid, variant_info in model_info.get("variants", {}).items():
            key = f"{mid}/{vid}"
            raw = scoring.provider_scores(variant_info)
            slug = variant_info.get("aa_slug")
            if "AA" not in raw and slug in all_scores:
                score = scoring.numeric_score(all_scores[slug].get("score"))
                if score is not None:
                    raw["AA"] = score
            raw_by_key[key] = raw
            bl_slug = variant_info.get("bl_slug")
            if "BL" not in raw and bl_scores and bl_slug in bl_scores:
                bl_score = scoring.numeric_score(bl_scores[bl_slug].get("score"))
                if bl_score is not None:
                    raw["BL"] = bl_score
            variants[key] = (mid, vid, variant_info)
    normalized, _ = scoring.normalize_cohort(raw_by_key)
    entries = []
    for key, (mid, vid, variant_info) in variants.items():
        view = normalized[key]
        if not view["raw_scores"]:
            continue
        entries.append({
            "model": mid,
            "variant": vid,
            "tier": _variant_tier(variant_info),
            "AA": view["raw_scores"].get("AA"),
            "BL": view["raw_scores"].get("BL"),
            "composite": view["composite"],
        })
    entries.sort(key=lambda row: row["composite"] if row["composite"] is not None else -1, reverse=True)
    return entries


def _render_html(data: dict) -> str:
    """Produce complete HTML string from collected data."""
    r = data  # shorthand
    ver = html.escape(r["version"])
    generated = html.escape(r["generated_at"])
    last_upd = html.escape(r["last_updated"] or "Never")

    # --- Summary cards ---
    excl_color = ' style="color:#f7768e"' if r['excluded_variants'] else ""
    tc = r['tier_counts']
    tier_card_colors = {"tier-1": "color:#9ece6a", "tier-2": "color:#e0af68", "tier-3": "color:#f7768e", "untagged": "color:#565f89"}
    tier_counts_html = " &nbsp;|&nbsp; ".join(
        f'<span style="{tier_card_colors[k]}">{html.escape(k.split("-")[-1] if k.startswith("tier-") else k)}: {tc.get(k, 0)}</span>'
        for k in ("tier-1", "tier-2", "tier-3", "untagged")
        if tc.get(k, 0)
    )
    cards = f"""
    <div class="cards">
      <div class="card"><div class="card-value">{r['total_models']}</div><div class="card-label">Models</div></div>
      <div class="card"><div class="card-value">{r['total_variants']}</div><div class="card-label">Variants</div></div>
      <div class="card"><div class="card-value">{r['total_mappings']}</div><div class="card-label">Provider Mappings</div></div>
      <div class="card"><div class="card-value">{r['scored_mappings']}</div><div class="card-label">Scored</div></div>
      <div class="card"><div class="card-value">{html.escape(r['provider_coverage'])}</div><div class="card-label">Providers Fetched</div></div>
      <div class="card"><div class="card-value"{excl_color}>{r['excluded_variants']}</div><div class="card-label">Excluded from LiteLLM</div></div>
    </div>
    <div class="tier-summary">{tier_counts_html}</div>"""

    # --- Scores table ---
    score_rows = r["score_rows"]
    coverage = r.get("score_coverage", {})
    score_note = (
        f'<div class="score-note">Composite (0&ndash;1) is the equal-weight mean of each '
        f'variant\'s min-max normalized provider scores over {len(score_rows)} scored variants; '
        f'a provider with no score is skipped, never counted as zero. '
        f'Coverage: AA {coverage.get("AA", 0)} &middot; BL {coverage.get("BL", 0)} '
        f'&middot; Composite {coverage.get("composite", 0)}.</div>'
    )
    scores_table = ""
    if score_rows:
        scores_table = '''<table class="data-table sortable" id="scoresTable">
          <thead>
            <tr>
              <th onclick="sortTable(0)" style="cursor:pointer">Model &#x25C5;&#x25BF;</th>
              <th onclick="sortTable(1)" style="cursor:pointer">Variant &#x25C5;&#x25BF;</th>
              <th onclick="sortTable(2)" style="cursor:pointer">Tier &#x25C5;&#x25BF;</th>
              <th onclick="sortTable(3, true)" style="cursor:pointer" style="text-align:right">AA &#x25C5;&#x25BF;</th>
              <th onclick="sortTable(4, true)" style="cursor:pointer" style="text-align:right">BL &#x25C5;&#x25BF;</th>
              <th onclick="sortTable(5, true)" style="cursor:pointer" style="text-align:right">Composite &#x25C5;&#x25BF;</th>
            </tr>
          </thead>
          <tbody>'''
        for row in score_rows:
            mn = html.escape(row["model"])
            vr = html.escape(row["variant"])
            tier = row.get("tier", "")
            tier_cell = f'<span class="tier-badge {_tier_css_class(tier)}">{html.escape(tier)}</span>' if tier else "-"
            aa = row["AA"] if row["AA"] is not None else "-"
            bl = row["BL"] if row["BL"] is not None else "-"
            composite = f"{row['composite']:.3f}" if row["composite"] is not None else "-"
            scores_table += f"<tr><td>{mn}</td><td>{vr}</td><td>{tier_cell}</td><td class='score-cell'>{aa}</td><td class='score-cell'>{bl}</td><td class='score-cell'>{composite}</td></tr>"
        scores_table += "</tbody></table>"
    else:
        scores_table = '<div class="no-data">No score data available</div>'

    # --- Health table ---
    health_rows = r["health_rows"]
    health_table = ""
    if health_rows:
        health_table = '<table class="data-table"><tr><th>Model</th><th>Variant</th><th>Tier</th><th>Provider</th><th>ID</th><th>Status</th><th>Avail</th><th>Latency</th><th>LiteLLM</th><th>Scanned</th></tr>'
        for row in health_rows:
            status = html.escape(row["assessment"])
            color = _status_color(status)
            avail = f"{row['availability']:.0%}" if row["availability"] is not None else "N/A"
            lat = f"{row['latency']:.1f}ms" if row["latency"] is not None else "N/A"
            scanned = row.get("scan_timestamp")
            scanned_fmt = scanned[:10] if scanned else "N/A"
            litellm_icon = '<span style="color:#9ece6a">&#10003;</span>' if row["litellm_included"] else '<span style="color:#f7768e">&#10007;</span>'
            tier = row.get("tier", "") or ""
            tier_cell = f'<span class="tier-badge {_tier_css_class(tier)}">{html.escape(tier)}</span>' if tier else "-"
            health_table += (
                f"<tr>"
                f"<td>{html.escape(row['model'])}</td>"
                f"<td>{html.escape(row['variant'])}</td>"
                f"<td>{tier_cell}</td>"
                f"<td>{html.escape(row['provider'])}</td>"
                f"<td class='mono'>{html.escape(row['provider_id'])}</td>"
                f"<td class='status-dot' style='--status-color:{color}'>{status}</td>"
                f"<td>{avail}</td>"
                f"<td>{lat}</td>"
                f"<td>{litellm_icon}</td>"
                f"<td>{scanned_fmt}</td>"
                f"</tr>"
            )
        health_table += "</table>"
    else:
        health_table = '<div class="no-data">No provider mappings found. Run <code>model-manager models discover</code> to add mappings.</div>'

    # --- Model reference table ---
    model_rows = r["model_rows"]
    model_table = ""
    if model_rows:
        model_table = '<table class="data-table"><tr><th>Model ID</th><th>Display Name</th><th>Tier</th><th>Variants</th><th>Providers</th></tr>'
        for row in model_rows:
            tier = row.get("tier", "") or ""
            tier_cell = f'<span class="tier-badge {_tier_css_class(tier)}">{html.escape(tier)}</span>' if tier else "-"
            model_table += (
                f"<tr>"
                f"<td class='mono'>{html.escape(row['model_id'])}</td>"
                f"<td>{html.escape(row['display_name'])}</td>"
                f"<td>{tier_cell}</td>"
                f"<td>{html.escape(row['variants'])}</td>"
                f"<td>{html.escape(row['providers'])}</td>"
                f"</tr>"
            )
        model_table += "</table>"
    else:
        model_table = '<div class="no-data">No models defined. Add models with <code>model-manager models add</code>.</div>'

    # --- Reference Sets section ---
    ref_sets_table = ""
    if r.get("reference_sets"):
        trs = []
        for set_id, set_data in r["reference_sets"].items():
            display_name = set_data.get("display_name", set_id)
            items = set_data.get("items", [])
            for i, item in enumerate(items):
                model = item.get("model", "")
                variant = item.get("variant", "")
                slug = item.get("aa_slug", "")

                # Reference sets are AA-scoped; performance is not a score dimension.
                aa_str = '<span class="muted">&mdash;</span>'
                ttft_str = '<span class="muted">&mdash;</span>'
                tps_str = '<span class="muted">&mdash;</span>'

                if slug and slug in r.get("all_scores", {}):
                    entry = r["all_scores"][slug]
                    score = scoring.numeric_score(entry.get("score"))
                    performance = entry.get("performance") or {}
                    if score is not None:
                        aa_str = f'{score:.1f}'
                    if scoring.numeric_score(performance.get("ttft")) is not None:
                        ttft_str = f'{performance["ttft"]:.2f}s'
                    if scoring.numeric_score(performance.get("tps")) is not None:
                        tps_str = f'{performance["tps"]:.1f}'

                set_col = f'<td rowspan="{len(items)}" style="vertical-align: top"><b>{html.escape(display_name)}</b><br><span class="muted" style="font-size:0.8rem">({html.escape(set_id)})</span></td>' if i == 0 else ''

                trs.append(f"""
                <tr>
                  {set_col}
                  <td>{html.escape(model)}</td>
                  <td>{html.escape(variant)}</td>
                  <td><span class="mono">{html.escape(slug)}</span></td>
                  <td class="score-cell">{aa_str}</td>
                  <td class="score-cell">{ttft_str}</td>
                  <td class="score-cell">{tps_str}</td>
                </tr>
                """)
        if trs:
            ref_sets_table = f"""
            <table class="data-table">
              <thead><tr><th>Reference Set</th><th>Model</th><th>Variant</th><th>AA Slug</th><th class="num">AA</th><th class="num">TTFT</th><th class="num">TPS</th></tr></thead>
              <tbody>{"".join(trs)}</tbody>
            </table>
            """
    else:
        ref_sets_table = '<div class="muted">No reference sets defined. Run <code>model-manager reference-sets create</code>.</div>'

    # --- Provider snapshots ---
    prov_sections = ""
    for key, snap in r["provider_snapshots"].items():
        label = html.escape(snap["label"])
        count = snap["count"]
        mapped = snap["mapped"]
        available = snap["available"]
        fetched_at = snap.get("fetched_at")
        status_color = "#9ece6a" if available else "#565f89"
        if available and fetched_at:
            status_text = f"Fetched {html.escape(fetched_at[:10])}"
        elif available:
            status_text = "Fetched (date unknown)"
        else:
            status_text = "Not fetched"
        prov_sections += f"""
        <div class="card">
          <div class="provider-name">{label}</div>
          <div class="provider-stats">
            <span class="stat"><span class="stat-val">{count}</span> discovered</span>
            <span class="stat"><span class="stat-val">{mapped}</span> mapped</span>
          </div>
          <div class="provider-status" style="color:{status_color}">{status_text}</div>
        </div>"""

    # --- Cost map ---
    cost_section = f"""
    <table class="data-table">
      <tr><td>Cost map entries</td><td>{r['cost_map_entries']}</td></tr>
      <tr><td>Local overrides</td><td>{r['cost_overrides_count']}</td></tr>
      <tr><td>Output path</td><td class="mono">{html.escape(r['cost_map_output_path'])}</td></tr>
    </table>"""

    # --- LiteLLM config section ---
    lc = r["litellm_config"]
    lc_status = "Valid YAML" if lc["valid"] else html.escape(lc["error"] or "Unknown")
    lc_color = "#9ece6a" if lc["valid"] else ("#e0af68" if not lc["exists"] else "#f7768e")
    lc_section = f"""
    <table class="data-table">
      <tr><td>Config path</td><td class="mono">{html.escape(lc['path'])}</td></tr>
      <tr><td>Status</td><td><span style="color:{lc_color}">&#9679;</span> {lc_status}</td></tr>
    </table>"""

    # --- Fallback chains section ---
    fb = r["fallbacks"]
    if fb["valid"]:
        fb_status = f"Valid &mdash; {fb['chain_count']} chains, {fb['entry_count']} entries"
        fb_color = "#9ece6a"
    elif fb["error"]:
        fb_status = html.escape(fb["error"])
        fb_color = "#e0af68" if not fb["exists"] else "#f7768e"
    else:
        fb_status = "Unknown"
        fb_color = "#565f89"

    fb_table = ""
    if fb["valid"] and fb["chains"]:
        fb_table = '<table class="data-table"><tr><th>Subject</th><th>Fallback chain</th></tr>'
        for chain in fb["chains"]:
            subj = html.escape(chain["subject"])
            names = " &rarr; ".join(html.escape(n) for n in chain["fallbacks"])
            fb_table += f'<tr><td class="mono">{subj}</td><td class="mono">{names}</td></tr>'
        fb_table += "</table>"
    elif fb["valid"]:
        fb_table = '<div class="no-data">Fallbacks file exists but no chains are defined.</div>'
    elif not fb["exists"]:
        fb_table = ('<div class="no-data">No fallbacks file yet. Run '
                    '<code>model-manager litellm generate fallbacks</code> to create one.</div>')

    user_fb_table = ""
    ufb = fb.get("user_variant_fallbacks", {})
    if ufb:
        user_fb_table = '<h3>User-Defined Variant Fallbacks</h3><table class="data-table"><tr><th>Variant</th><th>Configured Fallback Targets</th></tr>'
        for key, targets in sorted(ufb.items()):
            subj = html.escape(key)
            names = " &rarr; ".join(html.escape(t) for t in targets)
            user_fb_table += f'<tr><td class="mono">{subj}</td><td class="mono">{names}</td></tr>'
        user_fb_table += "</table>"

    fb_section = f"""
    <table class="data-table">
      <tr><td>Fallbacks path</td><td class="mono">{html.escape(fb['path'])}</td></tr>
      <tr><td>Status</td><td><span style="color:{fb_color}">&#9679;</span> {fb_status}</td></tr>
    </table>
    {user_fb_table}
    {fb_table}"""

    # --- LiteLLM proxy scan table ---
    ls = r["litellm_scan"]
    ls_rows = ls["rows"]
    ls_meta = ls.get("meta", {})
    scan_colors = {
        "up": "#9ece6a",
        "empty": "#e0af68",
        "timeout": "#e0af68",
        "ratelimit": "#e0af68",
        "unauthorized": "#bb9af7",
    }
    ls_table = ""
    if ls_rows:
        scanned_at = html.escape(str(ls_meta.get("timestamp", "")))
        ls_table = (
            '<table class="data-table"><tr><th>Model / Alias</th><th>Kind</th><th>Status</th>'
            "<th>TTFT</th><th>TPS</th><th>TPM est</th><th>Reasoning</th><th>Finish</th><th>Code</th><th>Scanned</th></tr>"
        )
        for row in ls_rows:
            status = str(row.get("status", "unknown"))
            color = scan_colors.get(status, "#f7768e")
            ttft = f"{row['ttft_ms']:.0f}ms" if row.get("ttft_ms") is not None else "N/A"
            tps = f"{row['tps']:.1f}" if row.get("tps") is not None else "N/A"
            tpm = f"{row['tpm_est']:.0f}" if row.get("tpm_est") is not None else "N/A"
            n_reason = row.get("reasoning_chunks") or 0
            reasoning = f"{n_reason} chunks" if n_reason else "—"
            finish = html.escape(str(row.get("finish_reason") or "—"))
            ts = str(row.get("timestamp", ""))[:16].replace("T", " ")
            ls_table += (
                f"<tr>"
                f"<td class='mono'>{html.escape(str(row.get('model', '')))}</td>"
                f"<td>{html.escape(str(row.get('kind', 'model')))}</td>"
                f"<td class='status-dot' style='--status-color:{color}'>{html.escape(status)}</td>"
                f"<td>{ttft}</td>"
                f"<td>{tps}</td>"
                f"<td>{tpm}</td>"
                f"<td>{reasoning}</td>"
                f"<td class='mono'>{finish}</td>"
                f"<td>{html.escape(str(row.get('code') or '—'))}</td>"
                f"<td>{html.escape(ts)}</td>"
                f"</tr>"
            )
        ls_table += "</table>"
        up_count = ls_meta.get("up", sum(1 for x in ls_rows if x.get("status") == "up"))
        ls_section = f"""
    <table class="data-table">
      <tr><td>Scan file</td><td class="mono">{html.escape(ls['path'])}</td></tr>
      <tr><td>Last scan</td><td>{scanned_at} &mdash; {up_count}/{len(ls_rows)} up</td></tr>
    </table>
    {ls_table}"""
    else:
        ls_section = ('<div class="no-data">No proxy scan yet. Run '
                      '<code>model-manager litellm scan</code> to probe served models.</div>')

    # --- Blocked models + transient signals ---
    blocked_rows = r.get("blocked", [])
    if blocked_rows:
        blk_table = ('<table class="data-table"><tr><th>Target</th><th>Reason</th>'
                     "<th>Since</th><th>Source</th></tr>")
        for entry in blocked_rows:
            blk_table += (
                f"<tr>"
                f"<td class='mono'>{html.escape(str(entry.get('key', '')))}</td>"
                f"<td>{html.escape(str(entry.get('reason', '')))}"
                f" ({html.escape(str(entry.get('code') or '—'))})</td>"
                f"<td>{html.escape(str(entry.get('blocked_since', ''))[:10])}</td>"
                f"<td>{html.escape(str(entry.get('source', '')))}</td>"
                f"</tr>"
            )
        blk_table += "</table>"
    else:
        blk_table = '<div class="no-data">No blocked models. Generation covers all mapped targets.</div>'
    transient_rows = r.get("transient", [])
    if transient_rows:
        tr_table = ('<table class="data-table"><tr><th>Target</th><th>Status</th>'
                    "<th>Source</th></tr>")
        for entry in transient_rows:
            tr_table += (
                f"<tr>"
                f"<td class='mono'>{html.escape(str(entry.get('target', '')))}</td>"
                f"<td>{html.escape(str(entry.get('status', '')))}</td>"
                f"<td>{html.escape(str(entry.get('source', '')))}</td>"
                f"</tr>"
            )
        tr_table += "</table>"
    else:
        tr_table = '<div class="no-data">No transient signals.</div>'
    blk_section = f"""
    <h3>Blocked from generation</h3>
    {blk_table}
    <h3>Transient signals (tracked, not blocking)</h3>
    {tr_table}"""

    # --- Config table ---
    cfg_table = ""
    for key, val in r["config"].items():
        cfg_table += f"<tr><td>{html.escape(key)}</td><td class='mono'>{html.escape(str(val))}</td></tr>"

    # --- Paths table ---
    paths_table = ""
    # Only show non-empty paths that exist
    path_entries = [
        ("Config file", r["paths"]["config_file"]),
        ("Data directory", r["paths"]["data_dir"]),
        ("Models JSON", r["paths"]["models_json"]),
        ("Scores JSON", r["paths"]["scores_json"]),
        ("Cost map output", r["paths"]["cost_map_output"]),
        ("Fallbacks YAML", r["paths"]["fallbacks_path"]),
    ]
    for label_, p in path_entries:
        exists_mark = '<span style="color:#9ece6a">&#9679;</span>' if Path(p).exists() else ""
        paths_table += f"<tr><td>{html.escape(label_)}</td><td class='mono'>{exists_mark} {html.escape(p)}</td></tr>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>model-manager Dashboard</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 2rem 1rem;
    background: #1a1b26; color: #a9b1d6;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif;
    line-height: 1.6;
  }}
  .container {{ max-width: 960px; margin: 0 auto; }}
  h1 {{ font-size: 1.6rem; color: #c0caf5; margin: 0 0 0.25rem; }}
  .subtitle {{ color: #565f89; font-size: 0.85rem; margin-bottom: 1.5rem; }}
  h2 {{ font-size: 1.1rem; color: #c0caf5; border-bottom: 1px solid #24283b; padding-bottom: 0.4rem; margin: 1.5rem 0 0.75rem; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 0.75rem; }}
  .card {{
    background: #24283b; border-radius: 8px; padding: 1rem;
    display: flex; flex-direction: column; align-items: center; text-align: center;
  }}
  .card-value {{ font-size: 1.6rem; font-weight: 700; color: #7aa2f7; }}
  .card-label {{ font-size: 0.78rem; color: #565f89; text-transform: uppercase; letter-spacing: 0.04em; }}
  .provider-name {{ font-weight: 600; color: #c0caf5; margin-bottom: 0.25rem; }}
  .provider-stats {{ font-size: 0.85rem; color: #a9b1d6; }}
  .stat {{ margin: 0 0.3rem; }}
  .stat-val {{ font-weight: 600; color: #7aa2f7; }}
  .provider-status {{ font-size: 0.78rem; margin-top: 0.25rem; }}
  .rankings {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 0.75rem; }}
  .ranking-column h3 {{ font-size: 0.95rem; color: #c0caf5; margin: 0 0 0.4rem; }}
  .data-table, .ranking-table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
  .data-table th, .ranking-table th {{ text-align: left; color: #565f89; font-weight: 600; padding: 0.4rem 0.5rem; border-bottom: 1px solid #24283b; }}
  .data-table td, .ranking-table td {{ padding: 0.35rem 0.5rem; border-bottom: 1px solid #1a1b26; }}
  .data-table tr:nth-child(even), .ranking-table tr:nth-child(even) {{ background: #1d1f2e; }}
  .data-table tr:hover {{ background: #2f3348; }}
  .mono {{ font-family: 'SF Mono', 'Fira Code', 'Cascadia Code', monospace; font-size: 0.8rem; }}
  .score-cell {{ font-weight: 600; color: #9ece6a; text-align: right; }}
  .status-dot {{ position: relative; padding-left: 1.2rem; }}
  .status-dot::before {{
    content: ''; position: absolute; left: 0.3rem; top: 50%; transform: translateY(-50%);
    width: 8px; height: 8px; border-radius: 50%; background: var(--status-color, #565f89);
  }}
  .no-data {{ color: #565f89; font-style: italic; padding: 0.5rem 0; font-size: 0.85rem; }}
  code {{ background: #1d1f2e; padding: 0.1rem 0.3rem; border-radius: 3px; font-size: 0.82rem; }}
  .section-row {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 0.75rem; }}
  .tier-summary {{ margin: 0.5rem 0 1rem; font-size: 0.85rem; color: #565f89; }}
  .score-note {{ margin: 0 0 0.75rem; font-size: 0.8rem; color: #565f89; line-height: 1.5; }}
  .tier-summary span {{ margin-right: 0.75rem; font-weight: 600; }}
  .tier-badge {{ display: inline-block; padding: 0.05rem 0.5rem; border-radius: 10px; font-size: 0.72rem; font-weight: 700; }}
  .tier-badge.tier-1 {{ background: rgba(158,206,106,0.15); color: #9ece6a; }}
  .tier-badge.tier-2 {{ background: rgba(224,175,104,0.15); color: #e0af68; }}
  .tier-badge.tier-3 {{ background: rgba(247,118,142,0.15); color: #f7768e; }}
  .tier-badge.tier-none {{ background: #1d1f2e; color: #565f89; }}
  .attribution {{ margin-top: 2rem; padding-top: 0.75rem; border-top: 1px solid #24283b; text-align: center; font-size: 0.78rem; color: #565f89; }}
  .attribution a {{ color: #7aa2f7; text-decoration: none; }}
  .attribution a:hover {{ text-decoration: underline; }}
  @media (max-width: 600px) {{ .cards {{ grid-template-columns: repeat(2, 1fr); }} }}
</style>
<script>
function sortTable(n, isNumeric) {{
  if (isNumeric === undefined) isNumeric = false;
  var table, rows, switching, i, x, y, shouldSwitch, dir, switchcount = 0;
  table = document.getElementById("scoresTable");
  switching = true;
  dir = "asc";
  while (switching) {{
    switching = false;
    rows = table.rows;
    for (i = 1; i < (rows.length - 1); i++) {{
      shouldSwitch = false;
      x = rows[i].getElementsByTagName("TD")[n];
      y = rows[i + 1].getElementsByTagName("TD")[n];
      var xVal = x.textContent || x.innerText;
      var yVal = y.textContent || y.innerText;
      if (isNumeric) {{
        var xNum = xVal === "-" ? -999 : parseFloat(xVal);
        var yNum = yVal === "-" ? -999 : parseFloat(yVal);
        if (dir == "asc") {{
          if (xNum > yNum) {{ shouldSwitch = true; break; }}
        }} else if (dir == "desc") {{
          if (xNum < yNum) {{ shouldSwitch = true; break; }}
        }}
      }} else {{
        if (dir == "asc") {{
          if (xVal.toLowerCase() > yVal.toLowerCase()) {{ shouldSwitch = true; break; }}
        }} else if (dir == "desc") {{
          if (xVal.toLowerCase() < yVal.toLowerCase()) {{ shouldSwitch = true; break; }}
        }}
      }}
    }}
    if (shouldSwitch) {{
      rows[i].parentNode.insertBefore(rows[i + 1], rows[i]);
      switching = true;
      switchcount ++;
    }} else {{
      if (switchcount == 0 && dir == "asc") {{
        dir = "desc";
        switching = true;
      }}
    }}
  }}
}}
</script>
</head>
<body>
<div class="container">
  <h1>model-manager Dashboard</h1>
  <div class="subtitle">v{ver} &mdash; Generated {generated} &mdash; Last model update: {last_upd}</div>

  <h2>Summary</h2>
  {cards}

  <h2>Scores</h2>
  {score_note}
  {scores_table}

  <h2>Reference Sets</h2>
  {ref_sets_table}

  <h2>Provider Snapshots</h2>
  <div class="section-row">{prov_sections}</div>

  <h2>Model Health</h2>
  {health_table}

  <h2>Model Reference</h2>
  {model_table}

  <h2>LiteLLM Cost Map</h2>
  {cost_section}

  <h2>LiteLLM Config</h2>
  {lc_section}

  <h2>Fallback Chains</h2>
  {fb_section}

  <h2>LiteLLM Proxy Scan</h2>
  {ls_section}

  <h2>Availability Blocks</h2>
  {blk_section}

  <h2>Configuration</h2>
  <table class="data-table">{cfg_table}</table>

  <h2>System Paths</h2>
  <table class="data-table">{paths_table}</table>

  <div class="attribution">Benchmark data from <a href="https://artificialanalysis.ai" target="_blank" rel="noopener">Artificial Analysis</a> and <a href="https://benchlm.ai" target="_blank" rel="noopener">BenchLM.ai</a></div>
</div>
</body>
</html>"""


def _tier_css_class(tier: str) -> str:
    return {
        "tier-1": "tier-1",
        "tier-2": "tier-2",
        "tier-3": "tier-3",
    }.get(tier, "tier-none")


def _status_color(status: str) -> str:
    colors = {
        "Good": "#9ece6a",
        "Slow": "#e0af68",
        "Weak": "#e0af68",
        "Ratelimited": "#e0af68",
        "Unauthorized": "#bb9af7",
        "Not Found": "#f7768e",
        "Dead": "#f7768e",
    }
    return colors.get(status, "#565f89")
