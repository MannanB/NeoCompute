"""Providers, the home, volumes and the configuration."""

from __future__ import annotations

import asyncio
import re
import secrets
from pathlib import Path
from typing import Any

from neocompute.admin._common import timed
from neocompute.api.volume import list_volumes
from neocompute.config import Config, config_path, get_config
from neocompute.core.resources import GPU, ResourceSpec
from neocompute.engine import jobcontext
from neocompute.engine.scheduler import TIER_NAMES, Scheduler
from neocompute.providers import AUTO, auto_provider_names, available_providers, get_provider, provider_availability
from neocompute.storage import open_storage


async def providers_overview(config: Config | None = None, with_offers: bool = True) -> list[dict[str, Any]]:
    config = config or get_config()
    auto = auto_provider_names(config)

    async def one(name: str) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": name,
            "in_auto": name in auto,
            "default": name == config.provider,
            "available": False,
            "reason": provider_availability(name, config),
            "capabilities": None,
            "offers": [],
        }
        if entry["reason"] is not None:
            return entry
        try:
            provider = get_provider(name, config)
            entry["home_problem"] = jobcontext.storage_reach(provider, jobcontext.home_storage(config))
            if with_offers and (entry["in_auto"] or entry["default"]):  # only providers you use are queried
                offers = await timed(provider.offers(), f"{name} offers")
                entry["offers"] = [o.model_dump(mode="json") for o in offers]
            entry["capabilities"] = provider.capabilities().model_dump(mode="json")
            entry["available"] = True
        except Exception as exc:
            entry["reason"] = f"{type(exc).__name__}: {exc}"
        return entry

    return list(await asyncio.gather(*(one(n) for n in available_providers())))


async def plan_overview(
    *,
    gpu: Any = None,
    cpu: float | None = None,
    memory: float | None = None,
    timeout: int = 3600,
    provider: str | None = None,
    spot: Any = None,
    config: Config | None = None,
) -> dict[str, Any]:

    spec = ResourceSpec(gpu=GPU.coerce(gpu), cpu=cpu, memory_gb=memory, timeout=timeout, spot=spot)
    plan = await Scheduler(config or get_config()).plan(spec, provider or AUTO)
    return {
        "candidates": [
            {
                "provider": c.provider.name,
                "offer": c.offer.name,
                "tier": TIER_NAMES[c.tier],
                "spot": c.offer.spot,
                "preemptions": c.preemptions,
                "hourly_cost": c.hourly_cost,
                "quota": c.quota.name if c.quota else None,
            }
            for c in plan.candidates
        ],
        "rejected": plan.rejected,
        "busy": plan.busy,
    }


def volumes_overview(on: str | None = None) -> list[dict[str, Any]]:
    """Writable volumes where new ones go, or in ``on`` (a provider name, storage URL or "home")."""
    return [v.model_dump(mode="json") for v in list_volumes(on=on)]


def config_dict(config: Config | None = None) -> dict[str, Any]:
    """The effective configuration. Provider options whose names suggest credentials are masked."""
    data = (config or get_config()).model_dump(mode="json")
    for options in data.get("providers", {}).values():
        for key in options:
            if any(word in key.lower() for word in ("token", "secret", "key", "password")):
                options[key] = "***"
    for key in list(data.get("storage_options", {})):
        if any(word in key.lower() for word in ("token", "secret", "key", "password")):
            data["storage_options"][key] = "***"
    return data


def set_home(url: str, path: Any = None) -> Any:
    """Write ``home = "<url>"`` to the config file, replacing any ``home`` or ``storage`` line. Returns the file."""


    if "://" not in url:
        url = str(Path(url).expanduser().absolute())
    open_storage(url)  # fails early on a scheme with no backend installed
    path = Path(path or config_path())
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    line = f"home = {_toml_string(url)}"
    setting = re.compile(r"^\s*(home|storage)\s*=")
    table = re.compile(r"^\s*\[")
    first_table = next((i for i, text in enumerate(lines) if table.match(text)), len(lines))
    found = [i for i, text in enumerate(lines[:first_table]) if setting.match(text)]
    if found:
        lines[found[0]] = line
        for i in reversed(found[1:]):
            del lines[i]
    else:
        lines.insert(first_table, line)
        if first_table < len(lines) - 1:
            lines.insert(first_table + 1, "")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def home_status(config: Config | None = None, probe: bool = True) -> dict[str, Any]:
    """Where the home is, whether this machine can write to it, and which providers' jobs can reach it."""


    config = config or get_config()
    home = jobcontext.home_storage(config)
    result: dict[str, Any] = {
        "url": home.url,
        "configured": bool(config.home),
        "remote": home.remote_accessible,
        "writable": None,
        "error": None,
        "providers": [],
    }
    if probe:
        key = f".neocompute-probe-{secrets.token_hex(4)}"
        try:
            await timed(home.put(key, b"ok"), "home")
            assert await home.get(key) == b"ok"
            await home.delete_prefix(key)
            result["writable"] = True
        except Exception as exc:
            result["writable"] = False
            result["error"] = f"{type(exc).__name__}: {exc}"
    for name in available_providers():
        entry: dict[str, Any] = {"name": name, "reason": provider_availability(name, config)}
        if entry["reason"] is None:
            try:
                provider = get_provider(name, config)
                entry["reason"] = jobcontext.storage_reach(provider, home)
                entry["reaches_home"] = entry["reason"] is None
            except Exception as exc:
                entry["reason"] = f"{type(exc).__name__}: {exc}"
        result["providers"].append(entry)
    return result
