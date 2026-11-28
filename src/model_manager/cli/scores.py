"""CLI commands for multi-provider benchmark score ingestion."""
from __future__ import annotations

import json
from enum import Enum
from pathlib import Path

import typer
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from model_manager.config import load_config
from model_manager.domain import models, scores, scoring
from .common import console

scores_app = typer.Typer(help="Manage Artificial Analysis and BenchLM score ingestion.")


class ScoreProviderOption(str, Enum):
    aa = "aa"
    bl = "bl"
    all = "all"


def _report_results(results: dict, warning_only: bool = False) -> None:
    for provider, result in results.items():
        if result.get("success"):
            message = f"[green]{provider}: synced {result['count']} models.[/green]"
            skipped = result.get("meta", {}).get("skipped_estimated")
            if skipped:
                message += f" [dim]({skipped} Estimated rows skipped)[/dim]"
            console.print(message)
        else:
            color = "yellow" if warning_only else "red"
            label = "Warning" if warning_only else "Error"
            console.print(f"[{color}]{label}: {provider}: {result.get('error', 'fetch failed')}[/{color}]")


@scores_app.command("fetch")
def scores_fetch(
    provider: ScoreProviderOption = typer.Option(
        ScoreProviderOption.all, "--provider", "-p", case_sensitive=False,
        help="Score provider to fetch (default: both).",
    ),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Fetch latest scores from AA, BenchLM, or both."""
    cfg = load_config(config)
    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
        progress.add_task(description=f"Fetching {provider.value.upper()} scores...", total=None)
        results = scores.fetch_selected_scores(cfg, provider.value)
    _report_results(results)
    if any(not result.get("success") for result in results.values()):
        raise typer.Exit(1)


@scores_app.command("sync")
def scores_sync(
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Update model variants with all provider scores from the local cache."""
    cfg = load_config(config)
    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
        progress.add_task(description="Syncing scores to models library...", total=None)
        try:
            updated_count = scores.sync_scores_to_models(cfg)
        except RuntimeError as exc:
            console.print(f"[red]Error: {exc}[/red]")
            raise typer.Exit(1)
    console.print(f"[green]Successfully updated scores for {updated_count} model variants.[/green]")


def _selected_rows(cfg, selected: tuple[str, ...]) -> list[dict]:
    rows = []
    models_data = models.storage.load_models_data(cfg)
    for model_id, model_info in models_data.get("models", {}).items():
        for variant_id, variant_info in model_info.get("variants", {}).items():
            snapshot = scores.get_scores_for_variant(cfg, variant_info) or {"scores": {}, "performance": {}}
            provider_scores = {
                key: value for key, value in snapshot["scores"].items() if key in selected
            }
            if not provider_scores:
                continue
            rows.append({
                "key": f"{model_id}/{variant_id}",
                "id1": model_id,
                "id2": variant_id,
                "provider": "+".join(selected),
                "scores": provider_scores,
                "performance": snapshot["performance"],
            })
    return rows


def _catalog_rows(cfg, selected: tuple[str, ...]) -> list[dict]:
    rows = []
    for provider in selected:
        for slug, entry in scores.list_provider_scores(cfg, provider).items():
            raw = scoring.numeric_score(entry.get("score"))
            provider_scores = {provider: raw} if raw is not None else {}
            rows.append({
                "key": f"{provider}:{slug}",
                "id1": entry.get("name") or slug,
                "id2": slug,
                "provider": provider,
                "scores": provider_scores,
                "performance": entry.get("performance") or {},
                "source": entry,
            })
    return rows


@scores_app.command("list")
def scores_list(
    filter: str | None = typer.Option(None, "--filter", "-f"),
    refresh: bool = typer.Option(False, "--refresh"),
    selected_models: bool = typer.Option(False, "--selected-models"),
    provider: ScoreProviderOption = typer.Option(
        ScoreProviderOption.all, "--provider", "-p", case_sensitive=False,
    ),
    config: Path | None = typer.Option(None, "--config", "-c"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """List raw provider scores and normalized composites."""
    cfg = load_config(config)
    selected = scores.selected_providers(provider.value)
    if refresh:
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
            progress.add_task(description=f"Refreshing {provider.value.upper()} scores...", total=None)
            results = scores.fetch_selected_scores(cfg, provider.value)
        _report_results(results, warning_only=True)

    try:
        if json_output and not filter and not selected_models:
            data = scores.load_scores_data(cfg)
            output = {
                "schema_version": data["schema_version"],
                "providers": {key: data["providers"][key] for key in selected if key in data["providers"]},
            }
            console.print(json.dumps(output, indent=2))
            return
        rows = _selected_rows(cfg, selected) if selected_models else _catalog_rows(cfg, selected)
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1)

    if not rows:
        console.print("[yellow]No processed scores found. Run 'scores fetch' first.[/yellow]")
        return
    if filter:
        lowered = filter.lower()
        rows = [row for row in rows if lowered in row["id1"].lower() or lowered in row["id2"].lower()]
    if not rows:
        console.print("[yellow]No models found matching the criteria.[/yellow]")
        return

    normalized, anchors = scoring.normalize_cohort({row["key"]: row["scores"] for row in rows})
    for row in rows:
        row.update(normalized[row["key"]])

    if json_output:
        output_rows = {
            row["key"]: {
                "name": row["id1"],
                "slug": row["id2"],
                "provider": row["provider"],
                "scores": row["raw_scores"],
                "normalized_scores": row["normalized_scores"],
                "composite": row["composite"],
                "performance": row["performance"],
            }
            for row in rows
        }
        console.print(json.dumps({"models": output_rows, "normalization": anchors}, indent=2))
        return

    title = "Selected Model Scores" if selected_models else "All Model Scores"
    table = Table(title=title)
    table.add_column("Model/Name", style="cyan")
    table.add_column("Variant/Slug", style="magenta")
    table.add_column("Source", style="dim")
    table.add_column("AA", justify="right", style="green")
    table.add_column("BL", justify="right", style="green")
    table.add_column("Composite", justify="right", style="yellow")
    table.add_column("TTFT (s)", justify="right", style="dim")
    table.add_column("TPS", justify="right", style="dim")
    for row in rows:
        raw = row["raw_scores"]
        performance = row["performance"]
        composite = row["composite"]
        table.add_row(
            row["id1"], row["id2"], row["provider"],
            str(raw.get("AA", "N/A")), str(raw.get("BL", "N/A")),
            f"{composite:.3f}" if composite is not None else "N/A",
            str(performance.get("ttft", "N/A")), str(performance.get("tps", "N/A")),
        )
    console.print(table)
