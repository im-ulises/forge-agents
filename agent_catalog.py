"""Catalog of the models each provider CLI can be asked to use.

The data in ``config/agent_catalog.json`` is generated from the real CLIs by
``scripts/refresh_agent_catalog.py`` (never typed by hand), together with the CLI versions it came from
and, where the owner authorised a canary run, the model the provider actually reported. Nothing outside
the catalog can be selected, and nothing here ever downgrades a request: an unknown model is an error.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

CATALOG_PATH = Path(__file__).resolve().parent / "config" / "agent_catalog.json"
PROVIDERS = ("claude", "codex", "grok")
MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
EFFORT = re.compile(r"^[a-z]{3,10}$")


def load(path: Path = CATALOG_PATH) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data.get("providers"), dict):
        raise ValueError("agent catalog has no providers")
    return data


def entry(catalog: dict, provider: str, model: str) -> dict | None:
    models = (catalog["providers"].get(provider) or {}).get("models", [])
    return next((m for m in models if m["id"] == model), None)


def validate(catalog: dict, provider: str, model: str | None, effort: str | None) -> tuple[str | None, str | None]:
    """Return a clean (model, effort) or raise ValueError. ``None`` means "let the CLI choose"."""
    if provider not in PROVIDERS or provider not in catalog["providers"]:
        raise ValueError("unknown provider")
    if model is not None:
        found = entry(catalog, provider, model) if isinstance(model, str) and MODEL_ID.fullmatch(model) else None
        if found is None:
            raise ValueError("model is not in the verified catalog for this provider")
        if (found.get("canary") or {}).get("unavailable"):
            raise ValueError("model is not available with this subscription: " + found["canary"]["unavailable"])
    if effort is not None:
        efforts = entry(catalog, provider, model)["efforts"] if model else catalog["providers"][provider].get("efforts", [])
        if not isinstance(effort, str) or not EFFORT.fullmatch(effort) or effort not in efforts:
            raise ValueError("this model does not support that reasoning effort")
    return model, effort
