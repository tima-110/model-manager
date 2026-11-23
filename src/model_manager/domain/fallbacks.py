"""Generate LiteLLM fallbacks YAML from models.json, tier tags, and provider scans."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from model_manager.config import AppConfig
from model_manager.domain import blocks, storage, tags
from model_manager.domain.yaml_gen import (
    _derive_model_name,
    _iter_provider_ids,
    dump_litellm_yaml,
)

log = logging.getLogger(__name__)

# Assessment priority, lowest = best. Unauthorized entries are excluded entirely.
STATUS_RANK = {
    "active": 0,
    "good": 1,
    "ratelimited": 2,
    "slow": 3,
    "weak": 4,
    "dead": 5,
}
UNKNOWN_RANK = 6

# User-defined fallback targets are dropped only when every provider copy is
# assessed Dead: nothing answers there, so the hop is pure latency. Weak and
# Slow copies are kept — they still respond, and the user asked for them by
# name. Unscanned copies (UNKNOWN_RANK) are kept too: no signal, no exclusion.
DEAD_RANKS = frozenset({STATUS_RANK["dead"]})


def status_rank(assessment: str | None) -> int:
    """Map an assessment string to its ordering rank (lower is preferred)."""
    if not assessment:
        return UNKNOWN_RANK
    return STATUS_RANK.get(assessment.strip().lower(), UNKNOWN_RANK)


def _tier_of(variant_info: dict) -> str | None:
    for tag in variant_info.get("tags", []):
        if tag.startswith(tags.TIER_TAG_PREFIX):
            return tag
    return None


def _collect_variants(config: AppConfig) -> dict[str, dict]:
    """Return {variant_key: group} for every LiteLLM-included scored variant.

    Each group holds the variant's tier and composite plus its fully-qualified
    model_names (one per configured provider entry), sorted by status rank then
    availability, and cross-checked against provider scan files for exclusions.
    ``details`` maps each model_name to its provider/status/availability so
    callers can rank models globally. Provider-map metadata flags (e.g.
    ``include_in_litellm``) are never treated as model IDs.
    """
    data = storage.load_models_data(config)
    providers = {
        name: pc
        for name, pc in config.providers.items()
        if pc.keys and pc.litellm_prefix
    }
    groups: dict[str, dict] = {}
    blocked = blocks.blocked_set(config)
    # Same live-only banding as the alias collector so fallback grouping
    # agrees with alias grouping even when a stored tag lags behind.
    tier_map = tags.compute_tiers(
        data,
        t1_ratio=config.tags.tier1_min_ratio,
        t2_ratio=config.tags.tier2_min_ratio,
        only=tags.live_variant_keys(data, config, blocked),
    )
    for key, v in tags.variant_scores(data).items():
        info = v["info"]
        if info.get("include_in_litellm") is False:
            continue

        comp = v["composite"]
        if comp is None:
            continue

        prov_map = info.get("provider_ids", {})
        model_names: list[tuple[int, float, str, str]] = []

        for pname, pc in providers.items():
            pmap = prov_map.get(pname) or prov_map.get(pname.capitalize())
            if not isinstance(pmap, dict):
                continue
            if pmap.get("include_in_litellm") is False:
                continue

            for pid in _iter_provider_ids(pmap):
                entry = pmap[pid]
                assessment = entry.get("assessment") if isinstance(entry, dict) else None
                model_name = _derive_model_name(pc.litellm_prefix, pid)
                if blocks.provider_key(pname, pid) in blocked:
                    continue
                if f"litellm:{model_name}" in blocked:
                    continue

                availability = entry.get("availability") if isinstance(entry, dict) else None
                if not isinstance(availability, (int, float)):
                    availability = 0.0

                model_names.append((
                    status_rank(assessment),
                    float(availability),
                    pname,
                    model_name,
                ))

        if not model_names:
            continue

        model_names.sort(key=lambda e: (e[0], -e[1]))
        tier = _tier_of(info) or tier_map.get(key)
        groups[key] = {
            "tier": tier,
            "composite": comp,
            "model_names": [mn for _, _, _, mn in model_names],
            "user_fallbacks": info.get("fallbacks", []),
            # Per-model metadata used for global DAG ranking. Same
            # derivation loop as generate_provider_yaml, so these names
            # are exactly what lands in the per-provider model_list files.
            "details": {
                mn: {
                    "provider": pname,
                    "status_rank": srank,
                    "availability": avail,
                    "composite": comp,
                    "tier": tier,
                }
                for srank, avail, pname, mn in model_names
            },
        }

    return groups


# Tier weight for global ranking (lower = better). Unknown tiers sort last.
_TIER_WEIGHT = {"tier-1": 0, "tier-2": 1, "tier-3": 2}


def _tier_alias_attr(tier: str | None) -> str:
    """Map a ``tier-N`` tag to the ``[tier_providers.<tier>]`` attribute."""
    from model_manager.domain.model_group_aliases import TIER_ALIAS_KEYS

    if tier in TIER_ALIAS_KEYS:
        return TIER_ALIAS_KEYS[tier]
    return "tier2"


def _global_rank_table(
    config: AppConfig, groups: dict[str, dict]
) -> dict[str, tuple]:
    """Rank every model_name so fallback edges only point 'downhill'.

    Score leads, provider preference only breaks near-ties:

        (tier_weight, -composite, provider_index, status_rank,
         -availability, model_name)

    The earlier provider-first ordering kept a whole provider out of another
    provider's tail regardless of score, which starved chains of the closest
    scoring model. Tier weight still dominates so an in-tier target always
    beats a weaker-tier one.
    """
    from model_manager.domain.model_group_aliases import _provider_order

    orders = {
        attr: _provider_order(config, attr)
        for attr in ("tier1", "tier2", "tier3")
    }
    ranks: dict[str, tuple] = {}
    for group in groups.values():
        for mn, det in group["details"].items():
            tier = det["tier"]
            order = orders[_tier_alias_attr(tier)]
            try:
                pidx = order.index(det["provider"])
            except ValueError:
                pidx = len(order)
            ranks[mn] = (
                _TIER_WEIGHT.get(tier, 3),
                -det["composite"],
                pidx,
                det["status_rank"],
                -det["availability"],
                mn,
            )
    return ranks


def collect_valid_model_names(config: AppConfig) -> set[str]:
    """Return every model_name the generated YAML may legally reference.

    Union of all ``model_list`` model_names (same derivation loop as
    ``generate_provider_yaml``) plus the ``model_group_alias`` keys and
    the concrete model_names they point at.
    """
    groups = _collect_variants(config)
    valid = {mn for g in groups.values() for mn in g["model_names"]}
    try:
        from model_manager.domain.model_group_aliases import build_alias_map

        aliases = build_alias_map(config)
    except RuntimeError:
        aliases = {}
    valid.update(aliases.keys())
    valid.update(aliases.values())
    return valid


def _as_adjacency(
    fallback_list: list[dict[str, list[str]]],
) -> tuple[dict[str, list[str]], list[int], list[str]]:
    """Split a fallbacks list into adjacency + malformed indices + dup subjects."""
    adj: dict[str, list[str]] = {}
    malformed: list[int] = []
    duplicates: list[str] = []
    for i, item in enumerate(fallback_list):
        if not isinstance(item, dict) or len(item) != 1:
            malformed.append(i)
            continue
        subject = next(iter(item))
        targets = item[subject]
        if not isinstance(targets, list) or not all(
            isinstance(t, str) for t in targets
        ):
            malformed.append(i)
            continue
        if subject in adj:
            if subject not in duplicates:
                duplicates.append(subject)
            adj[subject] = adj[subject] + list(targets)
        else:
            adj[subject] = list(targets)
    return adj, malformed, duplicates


def validate_fallbacks(
    fallback_list: list[dict[str, list[str]]],
    valid_names: set[str] | None = None,
) -> dict[str, Any]:
    """Scan a fallback map for structural and reference problems.

    Returns ``{"unknown_names": [...], "malformed": [...], "self_edges":
    [...], "duplicate_subjects": [...], "cycles": [...]}`` where
    ``malformed`` holds the list indices of entries that are not
    single-key ``{str: [str, ...]}`` dicts.
    """
    adj, malformed, duplicates = _as_adjacency(fallback_list)
    unknown: set[str] = set()
    if valid_names is not None:
        for subject, targets in adj.items():
            if subject not in valid_names:
                unknown.add(subject)
            unknown.update(t for t in targets if t not in valid_names)
    self_edges = sorted(
        s for s, targets in adj.items() if s in targets
    )
    return {
        "unknown_names": sorted(unknown),
        "malformed": malformed,
        "self_edges": self_edges,
        "duplicate_subjects": duplicates,
        "cycles": find_cycles(fallback_list),
    }


def find_cycles(
    fallback_list: list[dict[str, list[str]]],
) -> list[list[str]]:
    """Return cycles (direct and indirect) in a fallback map.

    Each cycle is reported as ``[n1, n2, ..., n1]``. Empty list means the
    map is a DAG. Malformed entries are ignored.
    """
    adj, _, _ = _as_adjacency(fallback_list)
    cycles: list[list[str]] = []
    visited: dict[str, int] = {}  # 0=unseen 1=in-stack 2=done
    stack: list[str] = []

    def dfs(node: str) -> None:
        visited[node] = 1
        stack.append(node)
        for nxt in adj.get(node, []):
            if nxt == node:
                cycles.append([node, node])
                continue
            state = visited.get(nxt, 0)
            if state == 1:
                cycles.append(stack[stack.index(nxt):] + [nxt])
            elif state == 0 and nxt in adj:
                dfs(nxt)
        stack.pop()
        visited[node] = 2

    for subject in adj:
        if visited.get(subject, 0) == 0:
            dfs(subject)
    return cycles


def is_dag(fallback_list: list[dict[str, list[str]]]) -> bool:
    """Return True when a fallback map has no circular dependencies."""
    return not find_cycles(fallback_list)


def assert_valid_fallbacks(
    fallback_list: list[dict[str, list[str]]],
    valid_names: set[str] | None = None,
) -> None:
    """Fail loudly if a fallback map is not safe for LiteLLM.

    Raises RuntimeError listing unknown names, malformed entries,
    self-edges, or cycles. Call on the final list just before
    serializing so a sanitizer bug can never ship bad YAML silently.
    """
    report = validate_fallbacks(fallback_list, valid_names)
    problems = []
    if report["unknown_names"]:
        problems.append(f"unregistered names: {report['unknown_names']}")
    if report["malformed"]:
        problems.append(f"malformed entries at indices: {report['malformed']}")
    if report["self_edges"]:
        problems.append(f"self-edges: {report['self_edges']}")
    if report["cycles"]:
        problems.append(f"cycles: {report['cycles']}")
    if problems:
        raise RuntimeError("Invalid fallbacks map: " + "; ".join(problems))


def sanitize_fallbacks(
    fallback_list: list[dict[str, list[str]]],
    valid_names: set[str] | None = None,
) -> list[dict[str, list[str]]]:
    """Return a clean ``List[Dict[str, List[str]]]`` fallback map.

    Drops malformed entries, self-edges, and references to names outside
    *valid_names*; removes empty lists; then deletes back-edges that would
    close a cycle (order-preserving, so earlier entries win). The result
    is always a DAG of single-key dicts.
    """
    adj, _, _ = _as_adjacency(fallback_list)
    # Filter + drop self-edges and empties.
    clean: dict[str, list[str]] = {}
    order: list[str] = []
    for item in fallback_list:
        if not isinstance(item, dict) or len(item) != 1:
            log.warning("Dropping malformed fallbacks entry: %r", item)
            continue
        subject = next(iter(item))
        targets = item[subject]
        if not isinstance(targets, list):
            log.warning("Dropping malformed fallbacks entry for %r", subject)
            continue
        kept = [t for t in targets if isinstance(t, str) and t != subject]
        if valid_names is not None:
            if subject not in valid_names:
                log.warning("Dropping fallbacks subject %r: not in model_list", subject)
                continue
            before = len(kept)
            kept = [t for t in kept if t in valid_names]
            if len(kept) != before:
                log.warning(
                    "Dropping %d unregistered fallback target(s) for %r",
                    before - len(kept), subject,
                )
        # De-dupe, preserving order.
        deduped = list(dict.fromkeys(kept))
        if not deduped:
            continue
        if subject in clean:
            merged = list(dict.fromkeys(clean[subject] + deduped))
            clean[subject] = merged
        else:
            clean[subject] = deduped
            order.append(subject)

    # Break cycles: keep edge subject->target only if target cannot already
    # reach subject through kept edges (order-preserving DFS per subject).
    kept_adj: dict[str, list[str]] = {}

    def reaches(src: str, dst: str) -> bool:
        seen = {src}
        work = [src]
        while work:
            node = work.pop()
            for nxt in kept_adj.get(node, []):
                if nxt == dst:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    work.append(nxt)
        return False

    for subject in order:
        kept_targets = []
        for target in clean[subject]:
            if target in kept_adj and reaches(target, subject):
                log.warning(
                    "Dropping fallback edge %r -> %r: would create a cycle",
                    subject, target,
                )
                continue
            kept_targets.append(target)
        if kept_targets:
            kept_adj[subject] = kept_targets

    return [{s: kept_adj[s]} for s in order if s in kept_adj]


def build_fallbacks(config: AppConfig, limit: int = 5) -> list[dict[str, list[str]]]:
    """Build DAG fallback assignments keyed on each provider's model_name.

    Thin wrapper over :func:`build_fallbacks_with_notes`; see that function
    for the selection rules.
    """
    built, _notes = build_fallbacks_with_notes(config, limit=limit)
    return built


def build_fallbacks_with_notes(
    config: AppConfig, limit: int = 5
) -> tuple[list[dict[str, list[str]]], dict[str, list[str]]]:
    """Build fallbacks plus per-subject notes about user-defined picks.

    Returns ``(fallbacks, notes)`` where *notes* maps a subject model_name to
    human-readable explanations for every user-defined fallback that did not
    make the chain as written. Nothing the user configured is removed
    silently: unservable or cycle-dropped targets are reported here and
    :func:`dump_fallbacks_with_notes` writes them into the YAML as comments.

    For each LiteLLM-included variant, every provider-backed model_name maps
    to a prioritized list of fallbacks: first the same variant served by
    other live providers (status-ordered), then same-tier variants ordered by
    composite score (``[tier_providers.<tier>]`` provider order breaking
    near-ties), capped at *limit* entries. Dead copies are never used as
    targets in either phase — a hop to a model the last scan found down only
    buys a timeout. Weak, Slow, Ratelimited, and unscanned copies stay
    eligible.

    User-defined variant fallbacks (``fallbacks`` in models.json) are
    expanded first, in user order: live targets lead the chain in the order
    the user gave, and targets that are Dead on every provider are kept but
    parked after the auto tail, still in user order. Only unservable targets
    (unknown variant, excluded from LiteLLM, or fully blocked) are dropped,
    and each drop is noted. The auto-generated downhill tail fills up to
    *limit* after the live user entries; user entries are never truncated,
    and Dead user entries sit after the capped tail, so the list may exceed
    *limit*. Targets outside the generated ``model_list``/aliases are
    omitted, as are subjects left with no valid target.

    The result passes through :func:`sanitize_fallbacks`, which drops any
    residual cycle-closing back-edge (order-preserving, so earlier — i.e.
    user — entries win); any user target lost that way is noted too, and
    :func:`generate_fallbacks_yaml` re-validates with
    :func:`assert_valid_fallbacks` before serializing.
    """
    groups = _collect_variants(config)
    ranks = _global_rank_table(config, groups)
    valid = collect_valid_model_names(config)
    status_of = {
        mn: det["status_rank"]
        for group in groups.values()
        for mn, det in group["details"].items()
    }

    # Best copy of every other variant in the same tier, in rank order
    # (score first, provider preference as the tiebreak).
    same_tier_names: dict[str, list[str]] = {}
    for subject_key, subject in groups.items():
        tier = subject["tier"]
        best_copies = [
            other["model_names"][0]
            for other_key, other in groups.items()
            if other_key != subject_key and tier and other["tier"] == tier
        ]
        same_tier_names[subject_key] = sorted(
            best_copies, key=lambda mn: ranks[mn]
        )

    models_data = storage.load_models_data(config)
    from model_manager.domain.models import normalize_variant_key

    raw: list[dict[str, list[str]]] = []
    notes: dict[str, list[str]] = {}
    # model_name -> user target string, so a post-sanitize drop can be named.
    user_origin: dict[str, dict[str, str]] = {}

    def note(subject: str, message: str) -> None:
        bucket = notes.setdefault(subject, [])
        if message not in bucket:
            bucket.append(message)

    for subject_key, subject in groups.items():
        tier_names = same_tier_names[subject_key]
        user_fbs = subject.get("user_fallbacks") or []

        for subject_name in subject["model_names"]:
            # Same variant on another provider is the cheapest hop, but a
            # Dead sibling is a guaranteed timeout.
            other_same = [
                mn for mn in subject["model_names"]
                if mn != subject_name and status_of.get(mn) not in DEAD_RANKS
            ]

            if user_fbs:
                # Healthy user picks lead in user order. Dead picks the user
                # named are kept but parked after the auto tail, in user order.
                user_part: list[str] = list(other_same)
                dead_part: list[str] = []
                origin = user_origin.setdefault(subject_name, {})
                for fb_target in user_fbs:
                    norm_target = normalize_variant_key(fb_target, models_data)
                    target_group = groups.get(norm_target)
                    if target_group is None:
                        log.warning(
                            "User fallback target %r for %r has no servable "
                            "providers; skipping",
                            fb_target, subject_key,
                        )
                        note(
                            subject_name,
                            f"user fallback {fb_target!r} skipped: no servable "
                            "providers (unknown variant, excluded from "
                            "LiteLLM, or blocked)",
                        )
                        continue
                    details = target_group.get("details", {})
                    live_copies: list[str] = []
                    dead_copies: list[str] = []
                    for mn in target_group["model_names"]:
                        if mn == subject_name or mn not in valid:
                            continue
                        if mn in user_part or mn in dead_part:
                            continue
                        if details.get(mn, {}).get("status_rank") in DEAD_RANKS:
                            dead_copies.append(mn)
                        else:
                            live_copies.append(mn)
                    # A target with any live copy is live; only targets that
                    # are Dead everywhere get parked at the end of the chain.
                    if live_copies:
                        user_part.extend(live_copies)
                        for mn in live_copies:
                            origin[mn] = fb_target
                    elif dead_copies:
                        dead_part.extend(dead_copies)
                        log.warning(
                            "User fallback target %r for %r is Dead on every "
                            "provider; appending at the end of the chain",
                            fb_target, subject_key,
                        )
                        note(
                            subject_name,
                            f"user fallback {fb_target!r} parked at the end: "
                            "dead on every provider",
                        )
                    else:
                        log.warning(
                            "User fallback target %r for %r has no unserved "
                            "provider copies; skipping",
                            fb_target, subject_key,
                        )
                srank = ranks[subject_name]
                auto_tail = [
                    n for n in tier_names
                    if n != subject_name and n in valid
                    and status_of.get(n) not in DEAD_RANKS
                    and ranks[n] > srank and n not in user_part
                ]
                # User entries are never truncated; auto fills the remainder.
                room = max(0, limit - len(user_part))
                fallback_list = user_part + auto_tail[:room] + dead_part
            else:
                ordered = other_same + list(tier_names)
                srank = ranks[subject_name]
                candidates = [
                    n for n in ordered
                    if n != subject_name and n in valid
                    and status_of.get(n) not in DEAD_RANKS
                    and ranks[n] > srank
                ]
                fallback_list = candidates[:limit]
            if fallback_list:
                raw.append({subject_name: fallback_list})

    built = sanitize_fallbacks(raw, valid)

    # Sanitizing can still drop a user target (cycle back-edge, unregistered
    # name). Never let that happen silently: name it in the chain comment.
    kept = {next(iter(m)): list(m.values())[0] for m in built}
    for subject_name, origins in user_origin.items():
        kept_names = set(kept.get(subject_name, []))
        for mn, fb_target in origins.items():
            if mn not in kept_names:
                note(
                    subject_name,
                    f"user fallback {fb_target!r} dropped {mn!r}: would close "
                    "a cycle or is not in the generated model_list",
                )

    return built, {s: msgs for s, msgs in notes.items() if msgs}


def dump_fallbacks_with_notes(
    built: list[dict[str, list[str]]],
    notes: dict[str, list[str]],
) -> str:
    """Serialize ``fallbacks`` with end-of-chain comments for user picks.

    Notes are appended as YAML comments after the subject's last target, so
    nothing the user configured disappears without an explanation. Subjects
    left with no chain at all get an empty list entry carrying the comment.
    Comments are ignored by every YAML parser, LiteLLM included.
    """
    entries = [dict(m) for m in built]
    present = {next(iter(entry)) for entry in entries}
    for subject, messages in notes.items():
        if messages and subject not in present:
            entries.append({subject: []})

    text = dump_litellm_yaml({"fallbacks": entries})
    if not notes:
        return text

    lines = text.splitlines()
    header_rows = [i for i, line in enumerate(lines) if line.startswith("- ")]
    if len(header_rows) != len(entries):
        # Unexpected layout: ship valid YAML rather than risk a corrupt file.
        return text

    inserts: dict[int, list[str]] = {}
    for pos, entry in enumerate(entries):
        messages = notes.get(next(iter(entry))) or []
        if not messages:
            continue
        end = (
            header_rows[pos + 1] - 1
            if pos + 1 < len(header_rows)
            else len(lines) - 1
        )
        inserts.setdefault(end, []).extend(f"  # {msg}" for msg in messages)

    out: list[str] = []
    for i, line in enumerate(lines):
        out.append(line)
        if i in inserts:
            out.extend(inserts[i])
    return "\n".join(out) + "\n"


def generate_fallbacks_yaml(
    config: AppConfig,
    *,
    dry_run: bool = False,
    output_path: Path | None = None,
    limit: int = 5,
) -> str | None:
    """Serialize fallbacks to YAML. Returns the string on dry_run, else writes a file.

    The map is validated just before serializing; any residual cycle,
    unregistered name, or malformed entry raises RuntimeError instead of
    shipping YAML LiteLLM would drop.
    """
    built, notes = build_fallbacks_with_notes(config, limit=limit)
    assert_valid_fallbacks(built, collect_valid_model_names(config))

    yaml_doc = (
        dump_fallbacks_with_notes(built, notes)
        if notes
        else dump_litellm_yaml({"fallbacks": built})
    )

    if dry_run:
        return yaml_doc

    out_path = output_path or config.litellm_fallbacks_path
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if out_path.exists():
        bak_path = out_path.with_suffix(out_path.suffix + ".bak")
        out_path.rename(bak_path)

    out_path.write_text(yaml_doc)
    return None
