"""Configuration loading: pipeline.yaml (+ the film's tool set, + per-project override) and navarasa.yaml."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_DIR = REPO_ROOT / "config"
QUALITY_FILE = "quality.yaml"


class UnknownQuality(ValueError):
    """A film names a tool set config/quality.yaml does not have."""


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_yaml(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache(maxsize=4)
def _quality_sets(config_dir: str) -> dict:
    path = Path(config_dir) / QUALITY_FILE
    return load_yaml(path) if path.exists() else {}


def quality_sets(config_dir: Path = DEFAULT_CONFIG_DIR) -> dict:
    """The named tool sets of config/quality.yaml: {key: {label, about, about_usd_per_minute, settings}}."""
    return _quality_sets(str(config_dir))


def quality_names(config_dir: Path = DEFAULT_CONFIG_DIR) -> list[str]:
    return list(quality_sets(config_dir))


# A film's `gates` setting (the queue sheet's column, policy.gates in its pipeline.yaml):
#   ask        every step waits for the owner
#   auto       the reviews approve themselves; the cost check and the YouTube upload still wait
#   auto_cost  as auto, and the cost check approves itself while the estimate fits under the cap; the YouTube
#              upload still waits. The cap is never raised, and a film over it stops as under any setting.
AUTO_COST = "auto_cost"
GATE_POLICIES = ("ask", "auto", AUTO_COST)


def approves_itself(gates) -> bool:
    """Whether a film's gates setting lets its reviews approve themselves (auto or auto_cost)."""
    return gates in ("auto", AUTO_COST)


def approves_gate(gates, gate: str) -> bool:
    """Whether this setting approves this very gate without the owner: never the YouTube upload; the cost check
    only under auto_cost (and then only within the cap, which the cost step itself holds to)."""
    if gate == "publish":
        return False
    if gate == "cost":
        return gates == AUTO_COST
    return approves_itself(gates)


def quality_key(value) -> str | None:
    """A tool set's key as written in a sheet or a form (HD, " sd "), None for nothing."""
    name = str(value or "").strip().lower()
    return name or None


def with_quality(base: dict, own: dict, config_dir: Path = DEFAULT_CONFIG_DIR) -> dict:
    """`base`, then the settings of the tool set `own["quality"]` names, then `own`: the set fills in the tools a
    film does not name itself, and anything the film's own file says wins over the set. No quality: base then own,
    as before. A quality that is not a set stops here, by name, rather than running on the wrong tools."""
    key = quality_key(own.get("quality"))
    if key is None:
        return deep_merge(base, own)
    sets = quality_sets(config_dir)
    if key not in sets:
        raise UnknownQuality(f"quality '{own.get('quality')}' is not a tool set; pick one of "
                             f"{', '.join(sets) or 'none (config/quality.yaml is missing)'}")
    cfg = deep_merge(deep_merge(base, (sets[key] or {}).get("settings") or {}), own)
    cfg["quality"] = key
    return cfg


def is_short(cfg: dict | None) -> bool:
    """A vertical short (film.format: short, written by the control room's New Shorts tab) rather than a film: its own
    structure template, upright shots, no trailer, one upload as a YouTube Short. A config that names no format is a
    film, as every film made before the tab was."""
    return str(((cfg or {}).get("film") or {}).get("format") or "film") == "short"


def load_pipeline_config(project_dir: Path | None = None, config_dir: Path = DEFAULT_CONFIG_DIR) -> dict:
    cfg = load_yaml(config_dir / "pipeline.yaml")
    own = load_yaml(project_dir / "pipeline.yaml") if project_dir is not None \
        and (project_dir / "pipeline.yaml").exists() else {}
    return with_quality(cfg, own, config_dir)


def load_navarasa(config_dir: Path = DEFAULT_CONFIG_DIR) -> dict:
    return load_yaml(config_dir / "navarasa.yaml")
