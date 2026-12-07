"""Load settings.json / keywords.json and resolve paths."""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Project root: $ETIMAD_HOME if set (Docker sets /app), else the folder containing this package.
PROJECT_ROOT = Path(os.environ.get("ETIMAD_HOME") or Path(__file__).resolve().parent.parent)
DEFAULT_SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.json"
DEFAULT_KEYWORDS_PATH = PROJECT_ROOT / "config" / "keywords.json"


def deep_merge(base: dict, override: dict) -> dict:
    """Return a copy of ``base`` with ``override`` merged in recursively."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


@dataclass
class Settings:
    data: dict[str, Any]
    root: Path = field(default=PROJECT_ROOT)

    # -- generic access -------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def section(self, name: str) -> dict[str, Any]:
        value = self.data.get(name) or {}
        return value if isinstance(value, dict) else {}

    def path(self, key: str) -> Path:
        raw = self.get(f"paths.{key}")
        if raw is None:
            raise KeyError(f"paths.{key} is not configured")
        p = Path(raw)
        return p if p.is_absolute() else (self.root / p)

    # -- convenience ----------------------------------------------------
    @property
    def base_url(self) -> str:
        return str(self.get("endpoints.base_url")).rstrip("/")

    @property
    def auth_mode(self) -> str:
        """visitor (public endpoints, no login) or session (saved supplier login)."""
        return "session" if str(self.get("auth_mode", "visitor")).lower() == "session" else "visitor"

    def component_names(self, enabled_only: bool = True) -> list[str]:
        """Detail components that belong to the current auth_mode."""
        comps = self.get("details.components", {}) or {}
        return [
            name for name, cfg in comps.items()
            if isinstance(cfg, dict)
            and cfg.get("mode", "session") == self.auth_mode
            and (cfg.get("enabled") or not enabled_only)
        ]

    @property
    def login_host(self) -> str:
        return str(self.get("endpoints.login_host", "login.etimad.sa"))

    @property
    def allowed_host_suffix(self) -> str:
        return str(self.get("endpoints.allowed_host_suffix", "etimad.sa"))

    def request_headers(self) -> dict[str, str]:
        return {
            k: str(v)
            for k, v in self.section("headers").items()
            if not k.startswith("_") and v is not None
        }

    def limit(self, name: str, default: Any = None) -> Any:
        return self.get(f"limits.{name}", default)

    def unverified_sections(self) -> list[str]:
        names = []
        for key, value in self.data.items():
            if isinstance(value, dict) and (
                value.get("verified") is False or value.get("_verified") is False
            ):
                names.append(key)
        return names


def load_json(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load_settings(path: Path | str | None = None, overrides: dict | None = None) -> Settings:
    """Load settings.json, then settings.local.json next to it (if present), then overrides."""
    settings_path = Path(path) if path else DEFAULT_SETTINGS_PATH
    data = load_json(settings_path)
    local = settings_path.with_name("settings.local.json")
    if local.exists():
        data = deep_merge(data, load_json(local))
    if overrides:
        data = deep_merge(data, overrides)
    root = settings_path.resolve().parent.parent
    return Settings(data=data, root=root)


def load_keywords(path: Path | str | None = None) -> dict[str, Any]:
    return load_json(Path(path) if path else DEFAULT_KEYWORDS_PATH)
