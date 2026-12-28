"""Installed access to the canonical AKOÚŌ contract and skill library.

v0.10 adds canonical native evidence and claim-specific aperture admission, reserving heard
claims for attributable human reports.
Contract: ``akouo/v0.10``."""
from __future__ import annotations

import json
# Semgrep's Python 3.7 compatibility rule is inapplicable; this package requires 3.10+.
from importlib.resources import files  # nosemgrep
from pathlib import Path
from typing import Any

__version__ = "0.13.2"
CONTRACT_VERSION = "0.10"
CONTRACT = f"akouo/v{CONTRACT_VERSION}"


def root() -> Path:
    """Return the packaged data root as a filesystem path."""
    return Path(str(files("akouo_contract").joinpath("data")))


def manifest_path() -> Path:
    return root() / "akouo.manifest.json"


def presets_path() -> Path:
    return root() / "presets" / "presets.json"


def schema_path(name: str) -> Path:
    filename = name if name.endswith(".json") else f"{name}.schema.json"
    return root() / "schemas" / filename


def skill_path(skill_id: str) -> Path:
    return root() / "skills" / skill_id / "SKILL.md"


def load_manifest() -> dict[str, Any]:
    return json.loads(manifest_path().read_text(encoding="utf-8"))


def load_presets() -> dict[str, Any]:
    return json.loads(presets_path().read_text(encoding="utf-8"))


from .auditum_bridge import (  # noqa: E402
    AKOUO_AUDITUM_PROFILE_ID,
    agent_report_to_observation_layer,
    list_listening_modes,
    listening_profile_orientation,
    observation_layer_to_akouo_summary,
)

__all__ = [
    "AKOUO_AUDITUM_PROFILE_ID",
    "CONTRACT",
    "CONTRACT_VERSION",
    "__version__",
    "agent_report_to_observation_layer",
    "list_listening_modes",
    "listening_profile_orientation",
    "load_manifest",
    "load_presets",
    "manifest_path",
    "observation_layer_to_akouo_summary",
    "presets_path",
    "root",
    "schema_path",
    "skill_path",
]
