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

__version__ = "0.14.0"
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
    ACOULOGICAL_FAMILIES,
    AKOUO_AUDITUM_PROFILE_ID,
    AUDITUM_ACOULOGY_PROFILE_ID,
    AUDITUM_ACOULOGY_SCHEMA,
    AUDITUM_LAYER_SCHEMA,
    AUDITUM_POLICY_SCHEMA,
    CANONICAL_TIER_CATEGORIES,
    MODE_TO_ACOULOGICAL_FAMILY,
    agent_report_to_observation_layer,
    ensemble_to_acoulogy_extension,
    list_listening_modes,
    listening_mode_to_mode_frame,
    listening_profile_orientation,
    listening_profile_to_auditum_policy,
    observation_layer_to_akouo_summary,
    route_decision_to_governance_layer,
)

__all__ = [
    "ACOULOGICAL_FAMILIES",
    "AKOUO_AUDITUM_PROFILE_ID",
    "AUDITUM_ACOULOGY_PROFILE_ID",
    "AUDITUM_ACOULOGY_SCHEMA",
    "AUDITUM_LAYER_SCHEMA",
    "AUDITUM_POLICY_SCHEMA",
    "CANONICAL_TIER_CATEGORIES",
    "CONTRACT",
    "CONTRACT_VERSION",
    "MODE_TO_ACOULOGICAL_FAMILY",
    "__version__",
    "agent_report_to_observation_layer",
    "ensemble_to_acoulogy_extension",
    "list_listening_modes",
    "listening_mode_to_mode_frame",
    "listening_profile_orientation",
    "listening_profile_to_auditum_policy",
    "load_manifest",
    "load_presets",
    "manifest_path",
    "observation_layer_to_akouo_summary",
    "presets_path",
    "root",
    "route_decision_to_governance_layer",
    "schema_path",
    "skill_path",
]
