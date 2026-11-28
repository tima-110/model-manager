"""CLI commands for high-level model selection and comparison."""
from __future__ import annotations

from enum import Enum
from pathlib import Path

import typer
from rich.table import Table

from model_manager.config import load_config
from model_manager.domain import advisor
from .common import console

advisor_app = typer.Typer(help="High-level model selection and comparison.")


class AdvisorMetric(str, Enum):
    aa = "aa"
    bl = "bl"
    composite = "composite"


@advisor_app.command("compare")
def advisor_compare(
    ids: str,
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Compare multiple models side-by-side."""
    cfg = load_config(config)
    results = advisor.compare_models(cfg, ids.split(","))
    table = Table(title="Model Comparison")
    table.add_column("Provider ID", style="cyan")
    table.add_column("Model", style="magenta")
    table.add_column("Variant", style="yellow")
    table.add_column("AA", style="green")
    table.add_column("BL", style="green")
    table.add_column("Composite", style="yellow")
    for result in results:
        if "error" in result:
            table.add_row(result["provider_id"], "[red]Error[/red]", "-", "-", "-", "-")
            continue
        raw = result["scores"]
        composite = result["composite"]
        table.add_row(
            result["provider_id"], result["model"], result["variant"],
            str(raw.get("AA", "N/A")), str(raw.get("BL", "N/A")),
            f"{composite:.3f}" if composite is not None else "N/A",
        )
    console.print(table)


@advisor_app.command("best")
def advisor_best(
    metric: AdvisorMetric = typer.Option(
        AdvisorMetric.composite, case_sensitive=False,
        help="Metric to optimize: aa, bl, or normalized composite.",
    ),
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Find the best mapped default variant for a provider metric."""
    cfg = load_config(config)
    best = advisor.find_best_model(cfg, metric.value)
    if not best:
        console.print("[red]No models with scores found.[/red]")
        raise typer.Exit(1)
    console.print(f"  Model:   [green]{best['model']}[/green] ({best['variant']})")
    console.print(f"  Slug:    {best['slug']}")
    console.print(f"  Metric:  {best['metric']}")
    console.print(f"  Score:   [bold]{best['score']}[/bold]")


@advisor_app.command("gaps")
def advisor_gaps(
    ids: str,
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Report unmapped provider IDs."""
    cfg = load_config(config)
    missing = advisor.get_mapping_gaps(cfg, ids.split(","))
    if not missing:
        console.print("[green]No mapping gaps found![/green]")
    else:
        console.print(f"Found {len(missing)} missing mappings:")
        for model_id in missing:
            console.print(f" - {model_id}")
