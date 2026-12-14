"""``ncpt volumes``: the writable volumes in your home."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from neocompute import admin
from neocompute.api.volume import Volume
from neocompute.cli.ui import _ago, _print_json, console

app = typer.Typer(help="Writable volumes in your home.", no_args_is_help=True)


@app.command("list")
def list_(as_json: bool = typer.Option(False, "--json")) -> None:
    """List writable volumes."""
    rows = admin.volumes_overview()
    if as_json:
        _print_json(rows)
        return
    if not rows:
        console.print("[dim]No volumes yet.[/]")
        return
    table = Table(box=None, header_style="bold dim")
    for column in ("VOLUME", "FILES", "SIZE", "UPDATED"):
        table.add_column(column)
    for v in rows:
        table.add_row(v["name"], str(v["files"]), f"{v['bytes'] / 1e6:.1f} MB", _ago(v["updated_at"]))
    console.print(table)


@app.command("ls")
def ls(name: str, path: str = typer.Argument("")) -> None:
    """List the files in a volume."""
    for item in Volume(name).ls(path):
        console.print(item)


@app.command("upload")
def upload(name: str, source: Path = typer.Argument(..., exists=True), path: str = typer.Argument("")) -> None:
    """Add a local file or directory to a volume (at PATH), replacing files with the same names."""
    console.print(f"{name}: uploaded {Volume(name).upload(source, path)} files")


@app.command("download")
def download(name: str, dest: Path, path: str = typer.Argument("")) -> None:
    """Copy a volume (or PATH in it) into a local directory."""
    console.print(f"{name}: wrote {Volume(name).download(dest, path)} files to {dest}")


@app.command("rm")
def rm(name: str, paths: list[str]) -> None:
    """Delete files from a volume."""
    Volume(name).remove(*paths)


@app.command("delete")
def delete(name: str, yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Delete a whole volume and its history."""
    if not yes and not typer.confirm(f"Delete volume {name!r} and all its history?"):
        raise typer.Exit(1)
    Volume(name).delete()
    console.print(f"Deleted {name}.")
