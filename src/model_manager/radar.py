"""Benchmark radar: static interactive HTML snapshot of model quality/cost/latency.

Unlike the Stitch tech spec (written as if backed by a live React API), this
page is fully static: all data is embedded as JSON at generation time from
local files (``models.json``, ``model_scores.json``, provider caches, scans,
optional ``model_prices.json``). No network, no polling.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from model_manager.config import AppConfig, get_radar_output_path
from model_manager.domain import blocks, prices as prices_mod, scores, scoring, storage


PROXY_TIER = "IN_LITELLM_PROXY"
CANDIDATE_TIER = "PROVIDER_CANDIDATE"
REFERENCE_TIER = "AA_REFERENCE"
AA_INDEX_TIER = "AA_INDEX"

# Provider cache files that feed unmapped PROVIDER_CANDIDATE rows.
_PROVIDER_CACHES = (
    ("openrouter", "openrouter_free_models.json", "OpenRouter"),
    ("nvidia", "nvidia_available_models.json", "NVIDIA"),
    ("ollama", "ollama_available_models.json", "Ollama"),
    ("gemini", "gemini_available_models.json", "Gemini"),
    ("huggingface", "huggingface_available_models.json", "HuggingFace"),
)

_MAX_CANDIDATES = 200
_MAX_CATALOG = 1000


def generate_radar(cfg: AppConfig, out_path: Path | None = None) -> Path:
    """Collect data, render HTML, write to output path. Returns output path."""
    data = collect_radar_data(cfg)
    content = render_radar_html(data)
    output = get_radar_output_path(cfg, override=out_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(content)
    return output


def _tag_tier(v_info: dict) -> str:
    for t in v_info.get("tags", []) or []:
        if str(t).startswith("tier-"):
            return str(t)
    return ""


def _num(value) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f


def _variant_scores(v_info: dict, all_scores: dict, bl_scores: dict | None = None) -> dict:
    """Read provider snapshots, filling AA/BL gaps from source caches."""
    raw = scoring.provider_scores(v_info)
    performance = scoring.performance_metrics(v_info)
    slug = v_info.get("aa_slug")
    entry = all_scores.get(slug) if slug else None
    if entry:
        if "AA" not in raw:
            score = scoring.numeric_score(entry.get("score"))
            if score is not None:
                raw["AA"] = score
        for key, value in (entry.get("performance") or {}).items():
            if key not in performance and scoring.numeric_score(value) is not None:
                performance[key] = value
    bl_slug = v_info.get("bl_slug")
    if "BL" not in raw and bl_scores and bl_slug in bl_scores:
        bl_score = scoring.numeric_score(bl_scores[bl_slug].get("score"))
        if bl_score is not None:
            raw["BL"] = bl_score
    return {
        "aa": _num(raw.get("AA")),
        "bl": _num(raw.get("BL")),
        "composite": None,
        "ttft_s": _num(performance.get("ttft")),
        "tps": _num(performance.get("tps")),
    }


def _source_scores(entry: dict) -> dict:
    """Read one AA source entry; BL never joins by an implicit slug match."""
    performance = entry.get("performance") or {}
    return {
        "aa": _num(entry.get("score")),
        "bl": None,
        "composite": None,
        "ttft_s": _num(performance.get("ttft")),
        "tps": _num(performance.get("tps")),
    }


def _attach_composites(*groups: dict[str, dict]) -> None:
    """Normalize every group over one shared population and write composites back.

    Each group maps an arbitrary key to a score dict holding ``aa``/``bl``; the
    cohort spans all groups, so catalog entries normalize on the same scale as
    the live rows they sit next to. Missing providers never count as zero.
    """
    raw: dict[str, dict[str, float | int | None]] = {}
    for group in groups:
        for key, scores in group.items():
            raw[key] = {"AA": scores.get("aa"), "BL": scores.get("bl")}
    normalized, _ = scoring.normalize_cohort(raw)
    for group in groups:
        for key, scores in group.items():
            scores["composite"] = normalized[key]["composite"]


def _pid_lookup_keys(
    aa_slug: str | None,
    prov: str,
    pid: str,
    mid: str,
    prefix: str = "",
) -> list[str]:
    keys = []
    candidates = []
    if prefix:
        candidates.append(f"{prefix}/{pid}")
    candidates.extend([aa_slug, pid, f"{prov}/{pid}", mid])
    for k in candidates:
        if k:
            keys.append(str(k))
    # OpenRouter ":free" suffix variant without suffix, for price joins.
    if pid.endswith(":free"):
        keys.append(pid[: -len(":free")])
    return keys


def collect_radar_data(cfg: AppConfig) -> dict:
    """Assemble the radar payload from local JSON files and LiteLLM cost map."""
    models_data = storage.load_models_data(cfg)
    all_scores = scores.list_all_scores(cfg)
    bl_scores = scores.list_provider_scores(cfg, "BL")
    price_lib = prices_mod.load_radar_prices(cfg)
    try:
        blocked_keys = {e["key"] for e in blocks.blocked_summary(cfg)}
    except Exception:
        blocked_keys = set()

    lib_models = models_data.get("models", {})
    rows: list[dict] = []
    mapped_pids: set[str] = set()
    covered_slugs: set[str] = set()

    for mid, m_info in lib_models.items():
        display = m_info.get("display_name", mid)
        family = m_info.get("family", "unknown")
        variants = m_info.get("variants", {})
        for vid, v_info in variants.items():
            v_scores = _variant_scores(v_info, all_scores, bl_scores)
            included = v_info.get("include_in_litellm") is not False
            provider_ids = v_info.get("provider_ids", {}) or {}
            mappings = [
                (prov, pid, meta)
                for prov, pids in provider_ids.items()
                if not str(prov).startswith("include_") and isinstance(pids, dict)
                for pid, meta in pids.items()
                if not str(pid).startswith("include_")
            ]
            if not mappings:
                continue
            if v_info.get("aa_slug"):
                covered_slugs.add(str(v_info["aa_slug"]).lower())

            prov_prices = []
            latencies = []
            prov_names = []
            prov_pids = []
            prov_mappings = []
            litellm_inc = False

            for prov, pid, meta in mappings:
                mapped_pids.add(str(pid).lower())
                mapped_pids.add(f"{prov}/{pid}".lower())
                meta = meta if isinstance(meta, dict) else {}
                lat = _num(meta.get("avg_latency"))
                prov_cfg = cfg.providers.get(prov)
                litellm_prefix = prov_cfg.litellm_prefix if prov_cfg else ""
                if lat:
                    latencies.append(lat)
                price = prices_mod.lookup_price(
                    _pid_lookup_keys(
                        v_info.get("aa_slug"), prov, pid, mid, prefix=litellm_prefix
                    ),
                    price_lib,
                )
                if price is not None:
                    prov_prices.append(price)
                if str(prov) not in prov_names:
                    prov_names.append(str(prov))
                prov_pids.append(str(pid))
                prov_mappings.append({
                    "provider": str(prov),
                    "provider_id": str(pid),
                })

                prov_inc = (
                    (provider_ids.get(prov) or {}).get("include_in_litellm") is not False
                    if isinstance(provider_ids.get(prov), dict) else True
                )
                if included and prov_inc:
                    litellm_inc = True

            min_lat = min(latencies) if latencies else None
            ttft_ms = min_lat if min_lat else (
                v_scores["ttft_s"] * 1000 if v_scores["ttft_s"] else None
            )

            # Highest price among any provider for this variant
            variant_price = max(prov_prices) if prov_prices else None
            primary_meta = mappings[0][2] if isinstance(mappings[0][2], dict) else {}

            rows.append({
                "id": f"{mid}/{vid}",
                "model": mid,
                "display": display,
                "family": family,
                "variant": vid,
                "tier": PROXY_TIER,
                "tag_tier": _tag_tier(v_info),
                "provider": ", ".join(prov_names),
                "provider_id": ", ".join(prov_pids),
                "provider_mappings": prov_mappings,
                "arch": v_info.get("aa_slug") or "",
                "scores": {
                    "aa": v_scores["aa"],
                    "bl": v_scores["bl"],
                    "composite": v_scores["composite"],
                    "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                    "tps": v_scores["tps"],
                },
                "health": {
                    "assessment": primary_meta.get("assessment", "Unknown"),
                    "availability": primary_meta.get("availability"),
                },
                "price_per_1m": variant_price,
                "litellm_included": litellm_inc,
            })

    # Add reference sets
    ref_sets = models_data.get("reference_sets", {})

    # Unmapped provider-cache models become candidates (score-less when unknown).
    slug_index = {s.lower(): s for s in all_scores}
    candidates = 0
    for prov_key, filename, label in _PROVIDER_CACHES:
        path = cfg.data_dir / filename
        if not path.exists():
            continue
        try:
            doc = json.loads(path.read_text())
        except Exception:
            continue
        for m in doc.get("models", []) or []:
            if candidates >= _MAX_CANDIDATES:
                break
            pid = str(m.get("id", ""))
            if not pid or pid.lower() in mapped_pids:
                continue
            mapped_pids.add(pid.lower())
            slug = slug_index.get(pid.lower())
            if slug is None:
                short = pid.split("/")[-1].lower().replace(":free", "")
                slug = slug_index.get(short)
            source_scores = _source_scores(all_scores[slug]) if slug else _source_scores({})
            if slug:
                covered_slugs.add(slug.lower())
            prov_cfg = cfg.providers.get(prov_key)
            prefix = prov_cfg.litellm_prefix if prov_cfg else ""
            lookup_keys = [slug or "", pid, f"{prov_key}/{pid}"]
            if prefix:
                lookup_keys.append(f"{prefix}/{pid}")
            price = prices_mod.lookup_price(lookup_keys, price_lib)
            ttft = source_scores["ttft_s"]
            rows.append({
                "id": f"candidate/{prov_key}/{pid}",
                "model": pid,
                "display": m.get("name") or pid,
                "family": label,
                "variant": "catalog",
                "tier": CANDIDATE_TIER,
                "tag_tier": "",
                "provider": prov_key,
                "provider_id": pid,
                "arch": "",
                "scores": {
                    "aa": source_scores["aa"],
                    "bl": source_scores["bl"],
                    "composite": source_scores["composite"],
                    "ttft_ms": round(ttft * 1000, 1) if ttft else None,
                    "tps": source_scores["tps"],
                },
                "health": {"assessment": "Unscanned", "availability": None},
                "price_per_1m": price,
                "litellm_included": False,
            })
            candidates += 1

    # Full AA catalog: every slug not already represented becomes a
    # table-only AA_INDEX row (excluded from the scatter unless pinned).
    pinned_slugs = {str(s).lower() for s in (cfg.radar.pinned_references or [])}
    for slug, entry in all_scores.items():
        if str(slug).lower() in covered_slugs or str(slug).lower() in pinned_slugs:
            continue
        source_scores = _source_scores(entry)
        ttft = source_scores["ttft_s"]
        rows.append({
            "id": f"aa/{slug}",
            "model": str(slug),
            "display": (entry.get("name") if isinstance(entry, dict) else None) or str(slug),
            "family": "AA",
            "variant": "catalog",
            "tier": AA_INDEX_TIER,
            "tag_tier": "",
            "provider": "aa_index",
            "provider_id": str(slug),
            "arch": "",
            "scores": {
                "aa": source_scores["aa"],
                "bl": source_scores["bl"],
                "composite": source_scores["composite"],
                "ttft_ms": round(ttft * 1000, 1) if ttft else None,
                "tps": source_scores["tps"],
            },
            "health": {"assessment": "Unmapped", "availability": None},
            "price_per_1m": prices_mod.lookup_price([str(slug)], price_lib),
            "litellm_included": False,
        })

    # Config-pinned AA baselines (empty by default).
    pins: list[dict] = []
    missing_pins: list[str] = []
    for slug in cfg.radar.pinned_references or []:
        entry = all_scores.get(slug) or all_scores.get(str(slug).lower())
        if entry is None:
            missing_pins.append(str(slug))
            continue
        source_scores = _source_scores(entry)
        ttft = source_scores["ttft_s"]
        pins.append({
            "id": f"reference/{slug}",
            "model": str(slug),
            "display": entry.get("name") or str(slug),
            "family": "AA",
            "variant": "baseline",
            "tier": REFERENCE_TIER,
            "tag_tier": "",
            "provider": "aa_index",
            "provider_id": str(slug),
            "arch": "",
            "scores": {
                "aa": source_scores["aa"],
                "bl": source_scores["bl"],
                "composite": source_scores["composite"],
                "ttft_ms": round(ttft * 1000, 1) if ttft else None,
                "tps": source_scores["tps"],
            },
            "health": {"assessment": "Reference", "availability": None},
            "price_per_1m": prices_mod.lookup_price([str(slug)], price_lib),
            "litellm_included": False,
        })
    rows.extend(pins)

    # Reference catalog (pin dropdown source). Built before the composite pass
    # so catalog baselines normalize on the same scale as the rows beside them.
    catalog = []
    for slug, info in sorted(all_scores.items(), key=lambda kv: str(kv[1].get("name") or kv[0]).lower()):
        if len(catalog) >= _MAX_CATALOG:
            break
        source_scores = _source_scores(info)
        cttft = source_scores["ttft_s"]
        catalog.append({
            "slug": slug,
            "name": info.get("name") or slug,
            "scores": {
                "aa": source_scores["aa"],
                "bl": source_scores["bl"],
                "composite": source_scores["composite"],
                "ttft_ms": round(cttft * 1000, 1) if cttft else None,
                "tps": source_scores["tps"],
            },
            "price_per_1m": prices_mod.lookup_price([slug], price_lib),
        })

    _attach_composites(
        {row["id"]: row["scores"] for row in rows},
        {f"catalog/{entry['slug']}": entry["scores"] for entry in catalog},
    )

    # Flagship: best normalized composite among included proxy rows.
    flagship = None
    for r in rows:
        if r["tier"] != PROXY_TIER or not r["litellm_included"]:
            continue
        quality = r["scores"]["composite"]
        if quality is None:
            continue
        if flagship is None or quality > flagship["scores"]["composite"]:
            flagship = r

    recommendations = _build_recommendations(rows, flagship, blocked_keys)

    priced = sum(1 for r in rows if r["price_per_1m"] is not None)
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "version": _get_version(),
        "flagship_id": flagship["id"] if flagship else None,
        "models": rows,
        "pins": [p["id"] for p in pins],
        "missing_pins": missing_pins,
        "recommendations": recommendations,
        "reference_catalog": catalog,
        "reference_sets": ref_sets,
        "counts": {
            "proxy": sum(1 for r in rows if r["tier"] == PROXY_TIER),
            "candidates": sum(1 for r in rows if r["tier"] == CANDIDATE_TIER),
            "references": sum(1 for r in rows if r["tier"] == REFERENCE_TIER),
            "aa_index": sum(1 for r in rows if r["tier"] == AA_INDEX_TIER),
            "priced": priced,
            "total": len(rows),
            "aa_scored": sum(1 for r in rows if r["scores"]["aa"] is not None),
            "bl_scored": sum(1 for r in rows if r["scores"]["bl"] is not None),
            "composite_scored": sum(1 for r in rows if r["scores"]["composite"] is not None),
        },
    }


def _build_recommendations(rows: list[dict], flagship: dict | None, blocked: set[str]) -> list[dict]:
    """Derive insight cards using the radar-cohort normalized composite."""
    if flagship is None:
        return []
    f_scores = flagship["scores"]
    f_quality = f_scores["composite"]
    f_ttft = f_scores["ttft_ms"]
    f_name = flagship["display"]
    recs: list[dict] = []

    def _blocked(row: dict) -> bool:
        keys = {f"litellm:{row['display']}", f"alias:{row['display']}",
                f"provider:{row['provider']}/{row['provider_id']}"}
        return bool(keys & blocked)

    best_quality = None
    for row in rows:
        if row["tier"] != CANDIDATE_TIER or _blocked(row):
            continue
        quality = row["scores"]["composite"]
        if quality is None or f_quality is None or quality <= f_quality:
            continue
        if best_quality is None or quality > best_quality["scores"]["composite"]:
            best_quality = row
    if best_quality is not None:
        delta = best_quality["scores"]["composite"] - f_quality
        price_note = ""
        if best_quality["price_per_1m"] is not None and flagship["price_per_1m"]:
            pct = (best_quality["price_per_1m"] - flagship["price_per_1m"]) / flagship["price_per_1m"] * 100
            price_note = f" Priced at ${best_quality['price_per_1m']:.2f}/1M ({pct:+.0f}% vs flagship)."
        recs.append({
            "type": "QUALITY_DELTA",
            "tag": f"+{delta:.3f} Composite",
            "title": f"{best_quality['display']} scores above {f_name}",
            "summary": (f"Composite {best_quality['scores']['composite']:.3f} vs "
                        f"{f_quality:.3f} flagship.{price_note}"),
            "target": best_quality["id"],
        })

    best_latency = None
    for row in rows:
        if row["tier"] != CANDIDATE_TIER or _blocked(row):
            continue
        quality, ttft = row["scores"]["composite"], row["scores"]["ttft_ms"]
        if quality is None or ttft is None or f_ttft is None or f_quality is None:
            continue
        if quality < f_quality - 0.05 or ttft >= f_ttft:
            continue
        if best_latency is None or ttft < best_latency["scores"]["ttft_ms"]:
            best_latency = row
    if best_latency is not None:
        recs.append({
            "type": "LATENCY",
            "tag": f"{best_latency['scores']['ttft_ms']:.0f}ms TTFT",
            "title": f"{best_latency['display']} near-parity quality at lower latency",
            "summary": (f"Composite {best_latency['scores']['composite']:.3f} with TTFT "
                        f"{best_latency['scores']['ttft_ms']:.0f}ms vs {f_ttft:.0f}ms flagship."),
            "target": best_latency["id"],
        })
    return recs[:2]

def _get_version() -> str:
    try:
        from importlib.metadata import version as v
        return v("model-manager")
    except Exception:
        return "unknown"


def render_radar_html(data: dict) -> str:
    """Render the single-file radar page (inline CSS + vanilla JS)."""
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    template = _HTML_TEMPLATE
    return template.replace("__RADAR_PAYLOAD__", payload)


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Benchmark Radar</title>
<style>
:root{
  --base:#0f131d; --card:#171b26; --card2:#1c1f2a; --border:#232734;
  --primary:#6366f1; --emerald:#10b981; --cyan:#06b6d4;
  --text:#f1f5f9; --muted:#94a3b8;
}
*,*::before,*::after{box-sizing:border-box}
body{margin:0;padding:1.5rem 1rem;background:var(--base);color:var(--text);
  font-family:Inter,-apple-system,'Segoe UI',system-ui,sans-serif;line-height:1.5}
.wrap{max-width:1400px;margin:0 auto}
h1{font-size:1.4rem;margin:0}
.sub{color:var(--muted);font-size:.82rem;margin:.25rem 0 1rem}
.pills{display:flex;flex-wrap:wrap;gap:.5rem;margin:.75rem 0}
.pill{display:inline-flex;align-items:center;gap:.4rem;padding:.25rem .7rem;border-radius:999px;
  font-size:.75rem;background:var(--card);border:1px solid var(--border)}
.dot{width:8px;height:8px;border-radius:50%}
.controls{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;background:var(--card);
  border:1px solid var(--border);border-radius:10px;padding:.7rem .9rem;margin-bottom:.9rem}
.controls input[type=text]{flex:1;min-width:220px;background:var(--base);color:var(--text);
  border:1px solid var(--border);border-radius:6px;padding:.45rem .6rem}
.controls select{background:var(--base);color:var(--text);border:1px solid var(--border);
  border-radius:6px;padding:.45rem .6rem}
.btn{background:var(--primary);color:#fff;border:0;border-radius:6px;padding:.45rem .8rem;cursor:pointer}
.btn.ghost{background:var(--card2);color:var(--text);border:1px solid var(--border)}
.btn.active{outline:2px solid var(--cyan)}
.grid2{display:grid;grid-template-columns:2fr 1fr;gap:.9rem}
@media(max-width:1000px){.grid2{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:.9rem}
.card h2{font-size:1rem;margin:0 0 .4rem}
.card h3{font-size:.9rem;margin:.6rem 0 .3rem}
.muted{color:var(--muted);font-size:.82rem}
#chart{position:relative;width:100%;height:480px;background:#0a0e18;border-radius:8px;overflow:hidden}
#chart svg{position:absolute;inset:0;width:100%;height:100%}
#hud{position:absolute;max-width:300px;background:#262a35f2;border:1px solid var(--border);
  border-radius:8px;padding:.6rem .7rem;font-size:.8rem;display:none;z-index:5}
#hud .row{display:flex;gap:.8rem;margin:.3rem 0;font-family:'JetBrains Mono',monospace;font-size:.78rem}
.tabs{display:flex;gap:.35rem;flex-wrap:wrap;margin:.5rem 0}
.tabs button{background:var(--card2);color:var(--muted);border:1px solid var(--border);
  border-radius:6px;padding:.3rem .6rem;cursor:pointer;font-size:.8rem}
.tabs button.active{color:var(--text);border-color:var(--primary)}
table{width:100%;border-collapse:collapse;font-size:.82rem}
th{text-align:left;color:var(--muted);font-weight:600;padding:.4rem .5rem;border-bottom:1px solid var(--border)}
td{padding:.35rem .5rem;border-bottom:1px solid #1a1d29}
tbody tr:hover{background:#20242f}
.mono{font-family:'JetBrains Mono',monospace;font-size:.76rem}
.num{text-align:right;font-family:'JetBrains Mono',monospace}
.badge{display:inline-block;padding:.05rem .5rem;border-radius:10px;font-size:.7rem;font-weight:700}
.b-proxy{background:#6366f133;color:#a5b4fc}.b-cand{background:#10b98122;color:#6ee7b7}
.b-ref{background:#06b6d422;color:#67e8f9}.b-aa{background:#94a3b822;color:#cbd5e1}
.chip{display:inline-flex;align-items:center;gap:.35rem;background:var(--card2);
  border:1px solid var(--border);border-radius:14px;padding:.15rem .3rem .15rem .6rem;font-size:.76rem;margin:.15rem}
.chip button{background:none;border:0;color:var(--muted);cursor:pointer;font-size:.85rem}
#modal{display:none;position:fixed;inset:0;background:#000a;z-index:20;align-items:center;justify-content:center}
#modal .box{background:var(--card);border:1px solid var(--border);border-radius:10px;
  max-width:640px;width:92%;padding:1rem;max-height:80vh;overflow:auto}
#modal pre{background:#0a0e18;padding:.7rem;border-radius:6px;overflow:auto;font-size:.78rem}
.legend{display:flex;flex-wrap:wrap;gap:.9rem;font-size:.78rem;color:var(--muted);margin-top:.4rem}
.attribution{margin-top:1.25rem;padding-top:.75rem;border-top:1px solid var(--border);
  text-align:center;font-size:.75rem;color:var(--muted)}
.attribution a{color:var(--muted);text-decoration:none}
.attribution a:hover{color:var(--text);text-decoration:underline}
</style>
</head>
<body>
<div class="wrap">
  <h1>Benchmark Radar</h1>
  <div class="sub" id="meta"></div>
  <div class="pills" id="counts"></div>
  <div class="controls">
    <input type="text" id="q" placeholder="Filter models, providers, architectures...">
    <select id="dim">
      <option value="aa">AA</option>
      <option value="bl">BL</option>
      <option value="composite">Composite</option>
    </select>
    <button class="btn ghost active" id="scaleLog">Log-10</button>
    <button class="btn ghost" id="scaleLin">Linear</button>
    <button class="btn" id="exportBtn">Export YAML Diff</button>
  </div>
  <div class="grid2">
    <div class="card">
      <h2 id="chartTitle">Trade-Off Frontier: Composite vs. Cost</h2>
      <div class="muted">Price-less models sit on the no-price rail (right edge). Pareto curve needs &ge;2 priced points.</div>
      <div class="muted" id="coverage"></div>
      <div id="chart"><svg id="plot" viewBox="0 0 800 480" preserveAspectRatio="none"></svg><div id="hud"></div></div>
      <div class="legend">
        <span><span class="dot" style="display:inline-block;background:#818cf8"></span> In LiteLLM Proxy</span>
        <span><span class="dot" style="display:inline-block;background:#10b981"></span> Provider Candidate</span>
        <span><span class="dot" style="display:inline-block;background:#06b6d4;border-radius:0;transform:rotate(45deg)"></span> AA Reference</span>
        <span><span class="dot" style="display:inline-block;background:#f97316;border-radius:0;transform:rotate(45deg)"></span> Reference Set</span>
        <span><span style="display:inline-block;width:16px;border-top:2px dashed #4cd7f6"></span> Pareto Frontier</span>
        <span><span style="display:inline-block;width:16px;border-top:2px dashed #06b6d4"></span> Pinned reference level</span>
      </div>
    </div>
    <div>
      <div class="card">
        <h2>Pin AA Reference</h2>
        <div class="muted">Seeded from <span class="mono">radar.pinned_references</span>; your pins persist in this browser only.</div>
        <div style="display:flex;gap:.4rem;margin-top:.5rem">
          <select id="pinSelect" style="flex:1;background:var(--base);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:.45rem"></select>
          <button class="btn" id="pinBtn">Pin</button>
        </div>
        <div style="display:flex;gap:.4rem;margin-top:.5rem">
          <select id="refSetSelect" style="flex:1;background:var(--base);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:.45rem"></select>
          <button class="btn" id="refSetPinBtn">Pin Set</button>
        </div>
        <div id="chips" style="margin-top:.5rem"></div>
      </div>
      <div class="card" style="margin-top:.9rem">
        <h2>Route Optimization Insights</h2>
        <div id="insights"></div>
      </div>
    </div>
  </div>
  <div class="card" style="margin-top:.9rem">
    <h2>Model Evaluation Matrix</h2>
    <div class="tabs" id="tabs">
      <button data-tab="active" class="active">Proxy + Candidates</button>
      <button data-tab="IN_LITELLM_PROXY">In Proxy</button>
      <button data-tab="PROVIDER_CANDIDATE">Candidates</button>
      <button data-tab="AA_REFERENCE">Baselines</button>
      <button data-tab="AA_INDEX">AA Index</button>
      <button data-tab="all">All</button>
    </div>
    <div style="overflow-x:auto"><table id="matrix">
      <thead><tr>
        <th data-sort="model" style="cursor:pointer">Model <span class="sort-icon"></span></th>
        <th data-sort="status" style="cursor:pointer">Status <span class="sort-icon"></span></th>
        <th class="num" data-sort="aa" data-dim="aa" style="cursor:pointer">AA <span class="sort-icon"></span></th>
        <th class="num" data-sort="bl" data-dim="bl" style="cursor:pointer">BL <span class="sort-icon"></span></th>
        <th class="num" data-sort="composite" data-dim="composite" style="cursor:pointer">Composite <span class="sort-icon"></span></th>
        <th class="num">TTFT</th>
        <th class="num">Price /1M</th><th>Action</th>
      </tr></thead>
      <tbody></tbody>
    </table></div>
  </div>
  <div class="attribution">Benchmark data from <a href="https://artificialanalysis.ai" target="_blank" rel="noopener">Artificial Analysis</a> and <a href="https://benchlm.ai" target="_blank" rel="noopener">BenchLM.ai</a></div>
</div>
<div id="modal"><div class="box">
  <h2 style="margin-top:0">LiteLLM YAML Diff (draft)</h2>
  <div class="muted">Generated client-side from staged rows. Review before appending to your LiteLLM config.</div>
  <pre id="yamlOut"></pre>
  <div style="display:flex;gap:.5rem;justify-content:flex-end">
    <button class="btn ghost" id="copyBtn">Copy</button>
    <button class="btn ghost" id="closeBtn">Close</button>
  </div>
</div></div>
<script>
var DATA = __RADAR_PAYLOAD__;
var state = {q:"", dim:"composite", log:true, tab:"active", staged:[], pins:(DATA.pins||[]).slice(), sortCol:null, sortDir:"asc"};
var DIM_NAMES = {aa:"AA", bl:"BL", composite:"Composite"};
function yTitleName(){ return DIM_NAMES[state.dim] || "AA"; }
try {
  var saved = JSON.parse(localStorage.getItem("radar_pins") || "[]");
  if (saved.length) state.pins = saved;
} catch(e) {}
var byId = {};
DATA.models.forEach(function(m){ byId[m.id] = m; });
var catalogBySlug = {};
DATA.reference_catalog.forEach(function(e){ catalogBySlug[e.slug] = e; });
var refSetColors = ["#f97316", "#eab308", "#10b981", "#3b82f6", "#8b5cf6", "#ec4899"];

function getPinnedRefSetColorMap(){
  var map = {};
  var colorIndex = 0;
  (state.pins || []).forEach(function(pinId){
    if (pinId.indexOf("refset/") === 0) {
      var setId = pinId.slice(7);
      var refSet = DATA.reference_sets ? DATA.reference_sets[setId] : null;
      if (!refSet || !refSet.items) return;
      var c = refSetColors[colorIndex % refSetColors.length];
      colorIndex++;
      refSet.items.forEach(function(item){
        if (item.aa_slug) {
          map[item.aa_slug] = c;
        }
      });
    }
  });
  return map;
}

function getRefSetColorForModel(m){
  var colorMap = getPinnedRefSetColorMap();
  if (!m) return null;
  if (m.arch && colorMap[m.arch]) return colorMap[m.arch];
  if (m.provider_id && colorMap[m.provider_id]) return colorMap[m.provider_id];
  var maps = m.provider_mappings || [];
  for (var i = 0; i < maps.length; i++) {
    if (maps[i].provider_id && colorMap[maps[i].provider_id]) return colorMap[maps[i].provider_id];
  }
  if (m.model && colorMap[m.model]) return colorMap[m.model];
  if (m.id && m.id.indexOf("reference/") === 0 && colorMap[m.id.slice(10)]) return colorMap[m.id.slice(10)];
  return null;
}

function isModelPinned(m){
  if (state.pins.indexOf(m.id) >= 0) return true;
  if (getRefSetColorForModel(m) !== null) return true;
  return false;
}

// Remap a pin ID to the live row for the same model when one exists.
// Stale pins (e.g. reference/<slug> saved before the slug gained a
// library row) would otherwise render a duplicate alongside aa/<slug>.
function canonicalPinId(id){
  if (!id) return id;
  if (id.indexOf("refset/") === 0) return id;
  if (byId[id]) return id;
  // Pins saved before variant aggregation carried the provider/pid suffix
  // ("model/variant/provider/provider_id"). Collapse them onto the longest
  // live row ID that prefixes them so they do not become orphans.
  var liveId = null;
  DATA.models.forEach(function(m){
    if (id.indexOf(m.id + "/") === 0 && (!liveId || m.id.length > liveId.length)) {
      liveId = m.id;
    }
  });
  if (liveId) return liveId;
  var slug = id.indexOf("reference/") === 0 ? id.slice(10) : id;
  var hit = DATA.models.filter(function(m){ return m.provider_id === slug || m.model === slug || m.arch === slug; })[0];
  return hit ? hit.id : id;
}
// Normalize pins on load so stale IDs collapse onto live rows.
state.pins = state.pins.map(canonicalPinId);
state.pins = state.pins.filter(function(id, i){ return state.pins.indexOf(id) === i; });
try { localStorage.setItem("radar_pins", JSON.stringify(state.pins)); } catch(e) {}
// Materialize pinned catalog entries that have no library row so they
// render on the chart/table like config-seeded baselines.
function synthRowForPin(id){
  if (byId[id]) return byId[id];
  if (id.indexOf("reference/") !== 0) return null;
  var slug = id.slice(10);
  var e = catalogBySlug[slug];
  if (!e) return null;
  var row = {id:id, model:slug, display:e.name || slug, family:"AA", variant:"baseline",
    tier:"AA_REFERENCE", tag_tier:"", provider:"aa_index", provider_id:slug, arch:"",
    scores:e.scores, health:{assessment:"Reference", availability:null},
    price_per_1m:(e.price_per_1m === undefined ? null : e.price_per_1m),
    litellm_included:false};
  byId[id] = row;
  return row;
}
function allRows(){
  var rows = DATA.models.slice();
  var seen = {};
  rows.forEach(function(m){ seen[m.id] = true; });
  state.pins.forEach(function(id){
    if (id.indexOf("refset/") === 0) {
      var setId = id.slice(7);
      var refSet = DATA.reference_sets ? DATA.reference_sets[setId] : null;
      if (refSet && refSet.items) {
        refSet.items.forEach(function(item){
          var synthId = "reference/" + item.aa_slug;
          if (!seen[synthId]) {
            var r = synthRowForPin(synthId);
            if (r) { rows.push(r); seen[synthId] = true; }
          }
        });
      }
    } else {
      if (seen[id]) return;
      var r = synthRowForPin(id);
      if (r) { rows.push(r); seen[id] = true; }
    }
  });
  return rows;
}

function dimVal(m){
  return m.scores[state.dim];
}
// Composite is a 0-1 normalized mean; raw provider scores are points.
function fmtDim(v){
  if (v === null || v === undefined) return "\\u2014";
  if (typeof v !== "number") return String(v);
  return state.dim === "composite" ? v.toFixed(3) : v.toFixed(1);
}
function dimCoverage(dim){
  var c = DATA.counts || {};
  var key = dim === "aa" ? "aa_scored" : (dim === "bl" ? "bl_scored" : "composite_scored");
  return c[key] == null ? null : c[key];
}
function fmtPrice(p){ return (p === null || p === undefined) ? "\\u2014" : "$" + p.toFixed(2); }
function esc(s){ return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }

function filtered(){
  var q = state.q.toLowerCase();
  var pinned = {};
  allRows().forEach(function(m){
    if (isModelPinned(m)) pinned[m.id] = true;
  });
  return allRows().filter(function(m){
    var tier = m.tier;
    if (pinned[m.id]) tier = "AA_REFERENCE";
    if (state.tab === "active") {
      // Working set: routed models, candidates, and anything you pinned.
      if (tier !== "IN_LITELLM_PROXY" && tier !== "PROVIDER_CANDIDATE" && !pinned[m.id]) return false;
    } else if (state.tab !== "all" && tier !== state.tab) return false;
    // Pins are filter-proof: they stay dotted, leveled, and listed while set.
    if (pinned[m.id]) return true;
    if (!q) return true;
    return (m.display + " " + m.provider + " " + m.provider_id + " " + (m.arch||"")).toLowerCase().indexOf(q) >= 0;
  });
}
function plotPoints(){
  // Points with a score; price optional (null -> no-price rail).
  // AA_INDEX rows are table-only unless pinned as a baseline or part of a pinned ref set.
  return filtered().map(function(m){ return {m:m, y:dimVal(m), c:m.price_per_1m}; })
    .filter(function(p){
      if (p.y === null || p.y === undefined) return false;
      if (p.m.tier === "AA_INDEX" && !isModelPinned(p.m)) return false;
      return true;
    });
}
function xPix(c, cmin, cmax, W, pad){
  if (c === null || c === undefined) return W - pad.r - 14; // no-price rail
  var cc = Math.max(0.10, c);
  if (state.log) {
    var l0 = Math.log10(Math.max(0.10, cmin)), l1 = Math.log10(Math.max(0.11, cmax));
    if (l1 <= l0) return pad.l + (W - pad.l - pad.r) / 2;
    return pad.l + (Math.log10(cc) - l0) / (l1 - l0) * (W - pad.l - pad.r);
  }
  if (cmax <= cmin) return pad.l + (W - pad.l - pad.r) / 2;
  return pad.l + (cc - cmin) / (cmax - cmin) * (W - pad.l - pad.r);
}
function yPix(v, vmin, vmax, H, pad){
  if (vmax <= vmin) return H - pad.b - (H - pad.t - pad.b) / 2;
  return H - pad.b - (v - vmin) / (vmax - vmin) * (H - pad.t - pad.b);
}
function tierColor(tier, pinned){
  if (pinned || tier === "AA_REFERENCE") return "#06b6d4";
  if (tier === "PROVIDER_CANDIDATE") return "#10b981";
  return "#818cf8";
}
function renderMeta(){
  document.getElementById("meta").textContent =
    "v" + DATA.version + " \\u2014 Snapshot " + DATA.generated_at + " \\u2014 static file, no live connection" +
    (DATA.missing_pins && DATA.missing_pins.length ? " \\u2014 unknown pins: " + DATA.missing_pins.join(", ") : "");
  var c = DATA.counts;
  document.getElementById("counts").innerHTML =
    '<span class="pill"><span class="dot" style="background:#818cf8"></span>In Proxy: ' + c.proxy + '</span>' +
    '<span class="pill"><span class="dot" style="background:#10b981"></span>Candidates: ' + c.candidates + '</span>' +
    '<span class="pill"><span class="dot" style="background:#06b6d4"></span>Baselines: ' + c.references + '</span>' +
    '<span class="pill"><span class="dot" style="background:#94a3b8"></span>AA Index: ' + c.aa_index + '</span>' +
    '<span class="pill">Priced: ' + c.priced + '/' + c.total + ' (run <span class="mono">prices fetch</span> to fill gaps)</span>';
  // Show per-provider coverage before a dimension change empties the plot.
  var dimSel = document.getElementById("dim");
  ["aa", "bl", "composite"].forEach(function(k){
    var opt = dimSel.querySelector('option[value="' + k + '"]');
    var n = dimCoverage(k);
    if (opt && n != null) opt.textContent = DIM_NAMES[k] + " (" + n + ")";
  });
  var cov = document.getElementById("coverage");
  if (cov) {
    cov.textContent = "Quality coverage: AA " + c.aa_scored + " \\u00b7 BL " + c.bl_scored +
      " \\u00b7 Composite " + c.composite_scored + " of " + c.total +
      " rows \\u2014 a missing provider is not a zero.";
  }
}
function renderScatter(){
  var svg = document.getElementById("plot");
  var W = 800, H = 480, pad = {l:64, r:44, t:24, b:52};
  var pts = plotPoints();
  var priced = pts.filter(function(p){ return p.c !== null && p.c !== undefined; });
  var costs = priced.map(function(p){ return Math.max(0.10, p.c); });
  var cmin = costs.length ? Math.min.apply(null, costs) : 0.10;
  var cmax = costs.length ? Math.max.apply(null, costs) : 20.0;
  if (cmin >= cmax) cmax = cmin * 2;
  var ys = pts.map(function(p){ return p.y; });
  var vmin = ys.length ? Math.min.apply(null, ys) : 0;
  var vmax = ys.length ? Math.max.apply(null, ys) : 100;
  if (vmax <= vmin) vmax = vmin + 1;
  var AX = "#908fa0"; // Stitch tick-label token
  // Nice-number ticks (1/2/5 steps) for an arbitrary domain.
  function niceNum(x){
    var exp = Math.floor(Math.log10(x));
    var f = x / Math.pow(10, exp);
    var nf = f < 1.5 ? 1 : (f < 3.5 ? 2 : (f < 7.5 ? 5 : 10));
    return nf * Math.pow(10, exp);
  }
  function niceTicks(lo, hi, n){
    if (!(hi > lo)) return [lo];
    var step = niceNum((hi - lo) / (n - 1));
    var ticks = [], t = Math.ceil(lo / step) * step;
    while (t <= hi + step * 1e-9) { ticks.push(+t.toFixed(10)); t += step; }
    return ticks.length ? ticks : [lo, hi];
  }
  function fmtMoney(v){
    if (v >= 100) return "$" + Math.round(v);
    if (v >= 1) return "$" + (Math.round(v * 100) / 100);
    return "$" + (Math.round(v * 100) / 100).toFixed(2);
  }
  function fmtY(v){
    return state.dim === "composite" ? parseFloat(v.toFixed(3)).toString() : parseFloat(v.toFixed(1)).toString();
  }
  var s = "";
  // Y axis: baseline + ticks + gridlines + title.
  var yticks = niceTicks(vmin, vmax, 6);
  yticks.forEach(function(t){
    var gy = yPix(t, vmin, vmax, H, pad);
    s += '<line x1="' + pad.l + '" x2="' + (W - pad.r) + '" y1="' + gy.toFixed(1) + '" y2="' + gy.toFixed(1) + '" stroke="#232734" stroke-dasharray="2 4"/>';
    s += '<line x1="' + (pad.l - 5) + '" x2="' + pad.l + '" y1="' + gy.toFixed(1) + '" y2="' + gy.toFixed(1) + '" stroke="' + AX + '"/>';
    s += '<text x="' + (pad.l - 8) + '" y="' + (gy + 3.5).toFixed(1) + '" fill="' + AX + '" font-size="10" font-family="JetBrains Mono,monospace" text-anchor="end">' + fmtY(t) + '</text>';
  });
  s += '<line x1="' + pad.l + '" x2="' + pad.l + '" y1="' + pad.t + '" y2="' + (H - pad.b) + '" stroke="' + AX + '"/>';
  var yTitle = yTitleName();
  var titleEl = document.getElementById("chartTitle");
  if (titleEl) titleEl.textContent = "Trade-Off Frontier: " + yTitle + " vs. Cost";
  s += '<text x="14" y="' + (H / 2) + '" fill="' + AX + '" font-size="11" text-anchor="middle" transform="rotate(-90 14 ' + (H / 2) + ')">' + yTitle + '</text>';
  // X axis: baseline + ticks + gridlines + title.
  var xticks = [];
  if (priced.length) {
    if (state.log) {
      xticks = niceTicks(Math.log10(Math.max(0.10, cmin)), Math.log10(cmax), 5)
        .map(function(t){ return Math.pow(10, t); });
    } else {
      xticks = niceTicks(Math.max(0.10, cmin), cmax, 5);
    }
  }
  xticks.forEach(function(t){
    var gx = xPix(t, cmin, cmax, W, pad);
    s += '<line x1="' + gx.toFixed(1) + '" x2="' + gx.toFixed(1) + '" y1="' + pad.t + '" y2="' + (H - pad.b) + '" stroke="#232734" stroke-dasharray="2 4"/>';
    s += '<line x1="' + gx.toFixed(1) + '" x2="' + gx.toFixed(1) + '" y1="' + (H - pad.b) + '" y2="' + (H - pad.b + 5) + '" stroke="' + AX + '"/>';
    s += '<text x="' + gx.toFixed(1) + '" y="' + (H - pad.b + 18) + '" fill="' + AX + '" font-size="10" font-family="JetBrains Mono,monospace" text-anchor="middle">' + fmtMoney(t) + '</text>';
  });
  s += '<line x1="' + pad.l + '" x2="' + (W - pad.r) + '" y1="' + (H - pad.b) + '" y2="' + (H - pad.b) + '" stroke="' + AX + '"/>';
  var xTitle = priced.length
    ? "Blended Price ($/1M tokens, " + (state.log ? "log-10" : "linear") + ")"
    : "No price data \\u2014 run prices fetch";
  s += '<text x="' + ((pad.l + W - pad.r) / 2) + '" y="' + (H - 8) + '" fill="' + AX + '" font-size="11" text-anchor="middle">' + xTitle + '</text>';
  // Pareto over priced points (higher y wins left-to-right).
  var sorted = priced.slice().sort(function(a,b){ return a.c - b.c; });
  var frontier = [], best = -Infinity;
  sorted.forEach(function(p){ if (p.y > best) { best = p.y; frontier.push(p); } });
  if (frontier.length >= 2) {
    var d = frontier.map(function(p, i){
      return (i ? "L" : "M") + xPix(p.c, cmin, cmax, W, pad).toFixed(1) + " " + yPix(p.y, vmin, vmax, H, pad).toFixed(1);
    }).join(" ");
    s += '<path d="' + d + '" fill="none" stroke="#4cd7f6" stroke-width="1.75" stroke-dasharray="4 4" opacity="0.8"/>';
  }
  // Horizontal reference levels for pinned models (index scale, not price).
  // One dashed line per pinned row at its current-dimension value; labels
  // de-collided vertically (lines stay exact, only labels nudge).
  var pinLevels = [];
  allRows().forEach(function(m){
    var refSetColor = getRefSetColorForModel(m);
    var isDirectPin = state.pins.indexOf(m.id) >= 0;
    if (!isDirectPin && !refSetColor) return;
    var v = dimVal(m);
    if (v === null || v === undefined) return;
    var lineColor = refSetColor ? refSetColor : "#06b6d4";
    if (pinLevels.filter(function(pl){ return pl.m.id === m.id; }).length > 0) return;
    pinLevels.push({m:m, v:v, y:yPix(v, vmin, vmax, H, pad), c: lineColor});
  });

  pinLevels.sort(function(a,b){ return a.y - b.y; });
  var lastLy = -1e9;
  pinLevels.forEach(function(p){
    var ly = p.y;
    if (ly - lastLy < 14) ly = lastLy + 14;
    lastLy = ly;
    p.ly = ly;
  });
  pinLevels.forEach(function(p){
    var c = p.c;
    s += '<line x1="' + pad.l + '" x2="' + (W - pad.r) + '" y1="' + p.y.toFixed(1) + '" y2="' + p.y.toFixed(1) + '" stroke="' + c + '" stroke-width="1" stroke-dasharray="6 3" opacity="0.55"/>';
    s += '<text x="' + (W - pad.r - 4) + '" y="' + (p.ly - 4).toFixed(1) + '" fill="' + c + '" font-size="10" font-family="JetBrains Mono,monospace" text-anchor="end" opacity="0.9">' + esc(p.m.display) + ' ' + fmtDim(p.v) + '</text>';
  });
  // Rail separator when unpriced points exist.
  if (priced.length !== pts.length) {
    var rx = W - pad.r - 28;
    s += '<line x1="' + rx + '" x2="' + rx + '" y1="' + pad.t + '" y2="' + (H - pad.b) + '" stroke="#565f89" stroke-dasharray="4 4"/>';
    s += '<text x="' + (W - pad.r - 14) + '" y="' + (H - 8) + '" fill="#565f89" font-size="10" text-anchor="middle">no price</text>';
  }
  pts.forEach(function(p, i){
    var cx = xPix(p.c, cmin, cmax, W, pad), cy = yPix(p.y, vmin, vmax, H, pad);
    var refSetColor = getRefSetColorForModel(p.m);
    var directPinned = state.pins.indexOf(p.m.id) >= 0;
    var isPinned = directPinned || (refSetColor !== null);
    var col = refSetColor ? refSetColor : tierColor(p.m.tier, directPinned);
    if (isPinned || p.m.tier === "AA_REFERENCE") {
      s += '<g data-i="' + i + '" style="cursor:pointer"><rect x="' + (cx-5) + '" y="' + (cy-5) +
        '" width="10" height="10" transform="rotate(45 ' + cx + ' ' + cy + ')" fill="' + col + '"/></g>';
    } else {
      s += '<g data-i="' + i + '" style="cursor:pointer"><circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) +
        '" r="' + (p.m.tier === "PROVIDER_CANDIDATE" ? "7" : "6") + '" fill="' + col + '"/></g>';
    }
  });
  svg.innerHTML = s;
  var groups = svg.querySelectorAll("g[data-i]");
  groups.forEach(function(g){
    g.addEventListener("mouseenter", function(){ showHud(pts[+g.getAttribute("data-i")].m, g); });
    g.addEventListener("click", function(){ showHud(pts[+g.getAttribute("data-i")].m, g); });
    g.addEventListener("mouseleave", function(){ document.getElementById("hud").style.display = "none"; });
  });
  svg._pts = pts;
}
function showHud(m, g){
  var hud = document.getElementById("hud");
  var flag = byId[DATA.flagship_id];
  var delta = "";
  var mine = dimVal(m), theirs = flag ? dimVal(flag) : null;
  if (flag && flag.id !== m.id && mine != null && theirs != null) {
    var d = mine - theirs;
    delta = '<div>' + yTitleName() + ' vs ' + esc(flag.display) + ': <b>' +
      (d >= 0 ? "+" : "") + fmtDim(d) + '</b></div>';
  }
  var scoreVal = dimVal(m);
  hud.innerHTML = '<b>' + esc(m.display) + ' (' + esc(m.variant) + ')</b> <span class="mono" style="color:var(--muted)">' + esc(m.provider) + '</span>' +
    '<div class="row"><span>' + yTitleName() + ' ' + fmtDim(scoreVal) + '</span>' +
    '<span>' + fmtPrice(m.price_per_1m) + '</span>' +
    '<span>' + (m.scores.ttft_ms != null ? m.scores.ttft_ms + "ms" : "\\u2014") + '</span></div>' + delta +
    '<button class="btn" style="margin-top:.3rem" data-stage="' + esc(m.id) + '">+ Stage in YAML</button>';
  hud.style.display = "block";
  var chart = document.getElementById("chart").getBoundingClientRect();
  var r = g.getBoundingClientRect();
  var x = r.left - chart.left + 16, y = r.top - chart.top - 30;
  hud.style.left = Math.min(Math.max(x, 4), chart.width - 310) + "px";
  hud.style.top = Math.max(y, 4) + "px";
  hud.querySelector("[data-stage]").addEventListener("click", function(){
    if (state.staged.indexOf(m.id) < 0) state.staged.push(m.id);
    renderStaged();
  });
}
function tierBadge(tier, pinned){
  if (pinned || tier === "AA_REFERENCE") return '<span class="badge b-ref">AA Reference</span>';
  if (tier === "PROVIDER_CANDIDATE") return '<span class="badge b-cand">Candidate</span>';
  if (tier === "AA_INDEX") return '<span class="badge b-aa">AA Index</span>';
  return '<span class="badge b-proxy">In Proxy</span>';
}
function getStatusLabel(m){
  var pinned = isModelPinned(m);
  if (pinned || m.tier === "AA_REFERENCE") return "AA Reference";
  if (m.tier === "PROVIDER_CANDIDATE") return "Candidate";
  if (m.tier === "AA_INDEX") return "AA Index";
  return "In Proxy";
}
function updateSortHeaders(){
  document.querySelectorAll("#matrix th[data-sort]").forEach(function(th){
    var col = th.getAttribute("data-sort");
    var icon = th.querySelector(".sort-icon");
    if (!icon) return;
    if (state.sortCol === col) {
      icon.textContent = state.sortDir === "asc" ? " ▲" : " ▼";
    } else {
      icon.textContent = " ↕";
    }
  });
}
function renderTable(){
  updateSortHeaders();
  var tb = document.querySelector("#matrix tbody");
  var rows = filtered();
  if (state.sortCol) {
    rows.sort(function(a, b){
      var va, vb;
      if (state.sortCol === "model") {
        va = (a.display || a.model || "").toLowerCase();
        vb = (b.display || b.model || "").toLowerCase();
      } else if (state.sortCol === "status") {
        va = getStatusLabel(a).toLowerCase();
        vb = getStatusLabel(b).toLowerCase();
      } else if (state.sortCol === "aa" || state.sortCol === "bl" || state.sortCol === "composite") {
        va = a.scores[state.sortCol];
        vb = b.scores[state.sortCol];
      }
      if (va === vb) {
        var sa = (a.display || a.model || "").toLowerCase();
        var sb = (b.display || b.model || "").toLowerCase();
        return sa < sb ? -1 : (sa > sb ? 1 : 0);
      }
      if (va === null || va === undefined) return 1;
      if (vb === null || vb === undefined) return -1;
      var cmp = (va < vb) ? -1 : (va > vb ? 1 : 0);
      return state.sortDir === "asc" ? cmp : -cmp;
    });
  }
  var renderedRows = rows.map(function(m){
    var pinned = isModelPinned(m);
    var action;
    if (pinned || m.tier === "AA_REFERENCE") {
      action = '<button class="btn ghost" data-unpin="' + esc(m.id) + '">Unpin</button>';
    } else if (m.tier === "AA_INDEX") {
      action = '<button class="btn ghost" data-pin="' + esc(m.id) + '">+ Pin</button>';
    } else if (m.tier === "PROVIDER_CANDIDATE") {
      action = '<button class="btn ghost" data-stage="' + esc(m.id) + '">+ Stage</button>';
    } else {
      action = '<span class="mono" style="color:#a5b4fc">Routing Active</span>';
    }
    function cell(v, dim){
      var hl = (dim === state.dim) ? ' style="background:#6366f122"' : '';
      return '<td class="num"' + hl + '>' + v + '</td>';
    }
    var ttft = m.scores.ttft_ms != null ? m.scores.ttft_ms.toFixed(0) + "ms" : "\\u2014";    return '<tr><td><b>' + esc(m.display) + '</b><div class="mono" style="color:var(--muted)">' +
      esc(m.provider_id) + (m.tag_tier ? ' \\u00b7 ' + esc(m.tag_tier) : '') + '</div></td>' +
      '<td>' + tierBadge(m.tier, pinned) + '</td>' +
      cell(fmtDim(m.scores.aa), "aa") +
      cell(fmtDim(m.scores.bl), "bl") +
      cell(fmtDim(m.scores.composite), "composite") +
      cell(ttft) +
      '<td class="num">' + fmtPrice(m.price_per_1m) + '</td><td>' + action + '</td></tr>';
  });
  tb.innerHTML = renderedRows.length ? renderedRows.join("") :
    '<tr><td colspan="8" class="muted">No rows match. Adjust the filter or tabs.</td></tr>';
  tb.querySelectorAll("[data-stage]").forEach(function(b){
    b.addEventListener("click", function(){
      if (state.staged.indexOf(b.getAttribute("data-stage")) < 0) state.staged.push(b.getAttribute("data-stage"));
      renderStaged();
    });
  });
  tb.querySelectorAll("[data-unpin]").forEach(function(b){
    b.addEventListener("click", function(){ unpin(b.getAttribute("data-unpin")); });
  });
  tb.querySelectorAll("[data-pin]").forEach(function(b){
    b.addEventListener("click", function(){ pin(b.getAttribute("data-pin")); });
  });
}
function renderPins(){
  var sel = document.getElementById("pinSelect");
  sel.innerHTML = DATA.reference_catalog.map(function(e){
    return '<option value="' + esc(e.slug) + '">' + esc(e.name) + '</option>';
  }).join("");

  var refSel = document.getElementById("refSetSelect");
  var refSetKeys = Object.keys(DATA.reference_sets || {});
  if (refSel) {
    if (refSetKeys.length > 0) {
      refSel.innerHTML = refSetKeys.map(function(key) {
        return '<option value="refset/' + esc(key) + '">' + esc(DATA.reference_sets[key].display_name || key) + '</option>';
      }).join("");
      refSel.disabled = false;
      document.getElementById("refSetPinBtn").disabled = false;
    } else {
      refSel.innerHTML = '<option value="">No Reference Sets defined</option>';
      refSel.disabled = true;
      document.getElementById("refSetPinBtn").disabled = true;
    }
  }

  var box = document.getElementById("chips");
  box.innerHTML = state.pins.map(function(id){
    var label = id;
    if (id.indexOf("refset/") === 0) {
        var setId = id.slice(7);
        if (DATA.reference_sets && DATA.reference_sets[setId]) {
            label = "Set: " + (DATA.reference_sets[setId].display_name || setId);
        }
    } else {
        var m = byId[id];
        label = m ? m.display : id;
    }
    return '<span class="chip">\\u25C6 ' + esc(label) +
      ' <button data-unpin="' + esc(id) + '">\\u00d7</button></span>';
  }).join("") || '<span class="muted">Nothing pinned.</span>';
  box.querySelectorAll("[data-unpin]").forEach(function(b){
    b.addEventListener("click", function(){ unpin(b.getAttribute("data-unpin")); });
  });
}
function persistPins(){ try { localStorage.setItem("radar_pins", JSON.stringify(state.pins)); } catch(e) {} }
function pin(id){
  id = canonicalPinId(id);
  if (!id || state.pins.indexOf(id) >= 0) return;
  state.pins.push(id);
  persistPins(); renderAll();
}
function unpin(id){
  state.pins = state.pins.filter(function(p){ return p !== id; });
  persistPins(); renderAll();
}
function renderInsights(){
  var box = document.getElementById("insights");
  if (!DATA.recommendations.length) {
    box.innerHTML = '<div class="muted">No algorithmic insights from current snapshot.</div>';
    return;
  }
  box.innerHTML = DATA.recommendations.map(function(r){
    return '<h3>' + esc(r.tag) + '</h3><div><b>' + esc(r.title) + '</b></div>' +
      '<div class="muted">' + esc(r.summary) + '</div>' +
      '<button class="btn ghost" style="margin-top:.3rem" data-stage="' + esc(r.target) + '">Stage target</button>';
  }).join("");
  box.querySelectorAll("[data-stage]").forEach(function(b){
    b.addEventListener("click", function(){
      if (state.staged.indexOf(b.getAttribute("data-stage")) < 0) state.staged.push(b.getAttribute("data-stage"));
      renderStaged();
    });
  });
}
function renderStaged(){
  var btn = document.getElementById("exportBtn");
  btn.textContent = state.staged.length ? "Export YAML Diff (" + state.staged.length + ")" : "Export YAML Diff";
}
function yamlFor(m){
  var maps = m.provider_mappings || [];
  if (!maps.length && m.provider && m.provider_id) {
    maps = [{provider: m.provider, provider_id: m.provider_id}];
  }
  if (!maps.length) {
    var lone = (m.model || "model").split("/").slice(-1)[0].replace(/[^a-zA-Z0-9-_]/g, "-").toLowerCase();
    return "  - model_name: " + lone + "\\n    litellm_params:\\n      model: " + (m.provider || "openai") + "\\n";
  }
  return maps.map(function(p){
    var pid = String(p.provider_id || "");
    var slug = pid.split("/").slice(-1)[0].replace(/[^a-zA-Z0-9-_]/g, "-").toLowerCase();
    if (!slug) slug = (m.model || "model").replace(/[^a-zA-Z0-9-_]/g, "-").toLowerCase();
    return "  - model_name: " + slug + "\\n    litellm_params:\\n      model: " +
      (p.provider || "openai") + "/" + pid + "\\n";
  }).join("");
}
function renderAll(){ renderScatter(); renderTable(); renderPins(); renderInsights(); renderStaged(); }

document.querySelectorAll("#matrix th[data-sort]").forEach(function(th){
  th.addEventListener("click", function(){
    var col = th.getAttribute("data-sort");
    if (state.sortCol === col) {
      state.sortDir = (state.sortDir === "asc") ? "desc" : "asc";
    } else {
      state.sortCol = col;
      state.sortDir = (col === "model" || col === "status") ? "asc" : "desc";
    }
    renderTable();
  });
});
document.getElementById("q").addEventListener("input", function(e){ state.q = e.target.value; renderScatter(); renderTable(); });
document.getElementById("dim").addEventListener("change", function(e){ state.dim = e.target.value; renderAll(); });
document.getElementById("scaleLog").addEventListener("click", function(){
  state.log = true;
  document.getElementById("scaleLog").classList.add("active");
  document.getElementById("scaleLin").classList.remove("active");
  renderScatter();
});
document.getElementById("scaleLin").addEventListener("click", function(){
  state.log = false;
  document.getElementById("scaleLin").classList.add("active");
  document.getElementById("scaleLog").classList.remove("active");
  renderScatter();
});
document.querySelectorAll("#tabs button").forEach(function(b){
  b.addEventListener("click", function(){
    document.querySelectorAll("#tabs button").forEach(function(x){ x.classList.remove("active"); });
    b.classList.add("active");
    state.tab = b.getAttribute("data-tab");
    renderScatter(); renderTable();
  });
});
document.getElementById("pinBtn").addEventListener("click", function(){
  var slug = document.getElementById("pinSelect").value;
  var ref = DATA.models.filter(function(m){
    if (m.provider_id === slug || m.model === slug || m.arch === slug) return true;
    return (m.provider_mappings || []).some(function(p){ return p.provider_id === slug; });
  })[0];
  pin(ref ? ref.id : "reference/" + slug);
});
document.getElementById("refSetPinBtn").addEventListener("click", function(){
  var setId = document.getElementById("refSetSelect").value;
  if (setId) {
    pin(setId);
  }
});
document.getElementById("exportBtn").addEventListener("click", function(){
  var out = "model_list:\\n" + state.staged.map(function(id){
    var m = byId[id];
    return m ? yamlFor(m) : ("  # unknown staged id: " + id + "\\n");
  }).join("");
  document.getElementById("yamlOut").textContent = state.staged.length ? out : "# Nothing staged. Use + Stage buttons first.";
  document.getElementById("modal").style.display = "flex";
});
document.getElementById("closeBtn").addEventListener("click", function(){
  document.getElementById("modal").style.display = "none";
});
document.getElementById("copyBtn").addEventListener("click", function(){
  var t = document.getElementById("yamlOut").textContent;
  if (navigator.clipboard) navigator.clipboard.writeText(t);
});
document.getElementById("modal").addEventListener("click", function(e){
  if (e.target.id === "modal") document.getElementById("modal").style.display = "none";
});
renderMeta();
renderAll();
</script>
</body>
</html>"""
