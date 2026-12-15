"""``ncpt volumes``: writable volumes, in your home or in a provider's storage (``--on``)."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from neocompute import admin
from neocompute.api.volume import Volume
from neocompute.cli.ui import _ago, _print_json, console

app = typer.Typer(help="Writable volumes, in your home or in a provider's storage (--on).", no_args_is_help=True)

ON = typer.Option(
    None, "--on", help="Where the volume lives: a provider (modal, huggingface), a storage URL, or 'home'. "
    "Default: Config.volumes_on, else the home."
)


@app.command("list")
def list_(on: str = ON, as_json: bool = typer.Option(False, "--json")) -> None:
    """List writable volumes."""
    rows = admin.volumes_overview(on)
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
def ls(name: str, path: str = typer.Argument(""), on: str = ON) -> None:
    """List the files in a volume."""
    for item in Volume(name, on=on).ls(path):
        console.print(item)


@app.command("upload")
def upload(name: str, source: Path = typer.Argument(..., exists=True), path: str = typer.Argument(""), on: str = ON) -> None:
    """Add a local file or directory to a volume (at PATH), replacing files with the same names."""
    console.print(f"{name}: uploaded {Volume(name, on=on).upload(source, path)} files")


@app.command("download")
def download(name: str, dest: Path, path: str = typer.Argument(""), on: str = ON) -> None:
    """Copy a volume (or PATH in it) into a local directory."""
    console.print(f"{name}: wrote {Volume(name, on=on).download(dest, path)} files to {dest}")


@app.command("rm")
def rm(name: str, paths: list[str], on: str = ON) -> None:
    """Delete files from a volume."""
    Volume(name, on=on).remove(*paths)


@app.command("delete")
def delete(name: str, yes: bool = typer.Option(False, "--yes", "-y"), on: str = ON) -> None:
    """Delete a whole volume and its history."""
    if not yes and not typer.confirm(f"Delete volume {name!r} and all its history?"):
        raise typer.Exit(1)
    Volume(name, on=on).delete()
    console.print(f"Deleted {name}.")
