"""Conformance and roundtrip tests for the AKOÚŌ <-> Auditum Record v1 bridge."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import struct
import sys
from unittest.mock import Mock, patch
import wave

from jsonschema import Draft202012Validator
import pytest

from akousma.representations import (
    representation_measurement_errors,
    representation_record_errors,
)
import akouo_contract
from akouo_contract import (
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
from akouo_contract.agent_routes import plan_agent_route
from akouo_contract.listening_profiles import compile_profile, create_document
from akouo_contract.representations import plan_representation_route

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS_DIR = REPO_ROOT / "schemas"
REP_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "representations"
T0 = "2026-12-28T19:00:00Z"
T1 = "2026-12-28T19:01:00Z"
T2 = "2026-12-28T19:02:00Z"
GENESIS_ID = "sha256:" + "1" * 64
PRIOR_LAYER_ID = "sha256:" + "2" * 64


def _load_auditum_module():
    """Import ``auditum`` from the active environment or a sibling checkout if present."""
    try:
        return importlib.import_module("auditum")
    except ImportError:
        pass
    candidates: list[Path] = []
    env_src = os.environ.get("AUDITUM_PY_SRC")
    if env_src:
        candidates.append(Path(env_src))
    candidates.append(REPO_ROOT.parent / "auditum-record" / "packages" / "auditum-py" / "src")
    for candidate in candidates:
        if (candidate / "auditum" / "__init__.py").is_file():
            candidate_str = str(candidate)
            if candidate_str not in sys.path:
                sys.path.insert(0, candidate_str)
            return importlib.import_module("auditum")
    if os.environ.get("AKOUO_REQUIRE_AUDITUM") == "1":
        raise AssertionError("auditum-py is required by AKOUO_REQUIRE_AUDITUM=1 but not importable")
    return None


def _load_auditum_schema_validator(name: str) -> Draft202012Validator | None:
    candidates: list[Path] = []
    if name == "layer":
        env_schema = os.environ.get("AUDITUM_LAYER_SCHEMA")
        if env_schema:
            candidates.append(Path(env_schema))
    env_dir = os.environ.get("AUDITUM_SCHEMAS_DIR")
    if env_dir:
        candidates.append(Path(env_dir) / f"{name}.schema.json")
    candidates.append(REPO_ROOT.parent / "auditum-record" / "schemas" / "v1" / f"{name}.schema.json")
    for candidate in candidates:
        if candidate.is_file():
            schema = json.loads(candidate.read_text(encoding="utf-8"))
            return Draft202012Validator(schema)
    auditum_mod = _load_auditum_module()
    if auditum_mod is not None:
        schemas_mod = importlib.import_module("auditum._schemas")
        if name in schemas_mod.SCHEMAS:
            return Draft202012Validator(schemas_mod.SCHEMAS[name])
    return None


def _load_auditum_layer_validator() -> Draft202012Validator | None:
    return _load_auditum_schema_validator("layer")


def _assert_valid_auditum_schema(name: str, obj: dict) -> None:
    validator = _load_auditum_schema_validator(name)
    if validator is not None:
        errors = [
            f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}"
            for err in validator.iter_errors(obj)
        ]
        assert errors == [], f"{name}.schema.json rejected object: {errors}"


def _assert_valid_auditum_layer(layer: dict) -> None:
    _assert_valid_auditum_schema("layer", layer)
    auditum_mod = _load_auditum_module()
    if auditum_mod is not None:
        schema_mod = importlib.import_module("auditum.schema")
        schema_mod.validate(layer, "layer", auditum_mod.AUDITUM_E_INVALID_LAYER)


def _assert_valid_auditum_policy(policy_doc: dict) -> None:
    _assert_valid_auditum_schema("policy", policy_doc)
    auditum_mod = _load_auditum_module()
    if auditum_mod is not None:
        auditum_mod.validate_policy(policy_doc)


def _assert_valid_auditum_acoulogy(acoulogy_doc: dict) -> None:
    _assert_valid_auditum_schema("acoulogy", acoulogy_doc)
    auditum_mod = _load_auditum_module()
    if auditum_mod is not None:
        schema_mod = importlib.import_module("auditum.schema")
        schema_mod.validate(acoulogy_doc, "acoulogy", auditum_mod.AUDITUM_E_INVALID_LAYER)


def _example_report() -> dict:
    return json.loads((REPO_ROOT / "examples" / "agent-report-example.json").read_text(encoding="utf-8"))


def _make_wav(path: Path, freq: float = 440.0, duration_s: float = 0.25, sr: int = 16000) -> Path:
    frame_count = int(sr * duration_s)
    frames = bytearray()
    for index in range(frame_count):
        sample = int(0.4 * math.sin(2.0 * math.pi * freq * (index / sr)) * 32767)
        frames += struct.pack("<h", sample)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sr)
        handle.writeframes(bytes(frames))
    return path


def _second_report_route_and_report() -> tuple[dict, dict]:
    access = json.loads((REPO_ROOT / "tests" / "fixtures" / "spectral-access.json").read_text(encoding="utf-8"))
    request = json.loads(
        (REPO_ROOT / "examples" / "agent-route-request-example.json").read_text(encoding="utf-8")
    )
    request.update(
        profile="second_report",
        relation={"of": "record", "ref": "record:retained"},
        input_refs=["record:retained"],
        report_of_refs=["record:retained"],
        requested_categories=["interpreted", "undetermined"],
    )
    request["resolved_refs"] = list(dict.fromkeys([*request["resolved_refs"], "record:retained"]))
    access["subject_ref"] = "record:retained"
    route = plan_agent_route(
        request,
        access,
        validate_access=Mock(return_value=[]),
        schemas_dir=SCHEMAS_DIR,
        manifest_path=REPO_ROOT / "agent-routes.manifest.json",
    )
    assert route["decision"]["outcome"] == "proceed"

    report = {
        "contract": "akouo/agent-report/v0.1",
        "report_id": request["report_id"],
        "listener_id": request["listener_id"],
        "listening_pass_id": request["listening_pass_id"],
        "subject_ref": "record:retained",
        "input_refs": ["record:retained"],
        "apparatus_ref": request["apparatus_ref"],
        "report_format": "structured",
        "recipients": deepcopy(request["recipients"]),
        "report_of_refs": ["record:retained"],
        "features": [
            {
                "feature_id": "feature:lineage-motif",
                "namespace": "akouo.lineage",
                "name": "recurring-harmonic-motif",
                "category": "interpreted",
                "claim": {
                    "claim_id": "claim:lineage-motif",
                    "statement": "Prior report records a recurring 440 Hz tone; lineage reading stays interpretive.",
                    "confidence": "medium",
                    "source": "memory",
                    "evidence_refs": ["record:retained"],
                    "listening_pass_id": request["listening_pass_id"],
                },
                "value": {
                    "status": "known",
                    "value": "recurring-harmonic-tone",
                    "unit": "label",
                },
            },
            {
                "feature_id": "feature:source-room",
                "namespace": "akouo.lineage",
                "name": "capture-room-acoustics",
                "category": "undetermined",
                "claim": {
                    "claim_id": "claim:source-room",
                    "statement": "Room impulse characteristics are not established in the prior report.",
                    "confidence": "undetermined",
                    "source": "model",
                    "evidence_refs": ["record:retained"],
                    "listening_pass_id": request["listening_pass_id"],
                },
                "value": {
                    "status": "unknown",
                    "reason": "Prior report omitted room acoustic data.",
                },
            },
        ],
        "limitations": [
            "Second-order report over retained record only; no direct acoustic playback occurred."
        ],
    }
    return route, report


def _representation_route_and_report() -> tuple[dict, dict]:
    request = json.loads((REP_FIXTURES / "requests.json").read_text(encoding="utf-8"))["listen"]
    record = json.loads((REP_FIXTURES / "listen.json").read_text(encoding="utf-8"))
    capabilities = json.loads((REP_FIXTURES / "capabilities.json").read_text(encoding="utf-8"))
    record["representations"][0]["form"] = "morse"
    record["representations"][0]["convention"] = {
        "status": "declared",
        "id": "fixture:morse",
        "revision": "1",
    }
    capabilities["input_forms"].append("morse")
    capabilities["conventions"] = [{"id": "fixture:morse", "revision": "1"}]
    route = plan_representation_route(
        request,
        record,
        capabilities,
        validate_record=representation_record_errors,
        validate_measurement=representation_measurement_errors,
    )
    assert route["decision"]["outcome"] == "proceed"

    report = {
        "contract": "akouo/agent-report/v0.1",
        "report_id": "report:rep-morse-01",
        "listener_id": "agent:rep-reader",
        "listening_pass_id": "pass:rep-01",
        "subject_ref": "fixture:source",
        "input_refs": ["fixture:source"],
        "apparatus_ref": "access:fixture-text",
        "report_format": "structured",
        "recipients": [{"id": "human:editor", "type": "human"}],
        "report_of_refs": [],
        "features": [
            {
                "feature_id": "feature:text-cadence",
                "namespace": "akouo.representation",
                "name": "symbol-cadence",
                "category": "interpreted",
                "claim": {
                    "claim_id": "claim:text-cadence",
                    "statement": "Punctuation and line breaks indicate a repeated two-beat refrain.",
                    "confidence": "medium",
                    "source": "description",
                    "evidence_refs": ["fixture:source"],
                    "listening_pass_id": "pass:rep-01",
                },
                "value": {
                    "status": "known",
                    "value": "two-beat-refrain",
                    "unit": "pattern",
                },
            },
            {
                "feature_id": "feature:acoustic-level",
                "namespace": "akouo.representation",
                "name": "acoustic-spl",
                "category": "undetermined",
                "claim": {
                    "claim_id": "claim:acoustic-level",
                    "statement": "No acoustic pressure level exists for a non-acoustic representation.",
                    "confidence": "undetermined",
                    "source": "model",
                    "evidence_refs": ["fixture:source"],
                    "listening_pass_id": "pass:rep-01",
                },
                "value": {
                    "status": "not_applicable",
                    "reason": "Input is a symbolic text representation with no acoustic waveform.",
                },
            },
        ],
        "limitations": ["Representation-only reading; no sound was played or heard."],
    }
    return route, report


def test_exports_and_canonical_listening_modes():
    assert akouo_contract.__version__ == "0.14.0"
    assert AKOUO_AUDITUM_PROFILE_ID == "org.sonicfieldlabs.akouo/1"
    assert AUDITUM_LAYER_SCHEMA == "auditum.layer/1"
    assert AUDITUM_POLICY_SCHEMA == "auditum.policy/1"
    assert AUDITUM_ACOULOGY_SCHEMA == "auditum.acoulogy/1"
    assert AUDITUM_ACOULOGY_PROFILE_ID == "auditum.acoulogy/1"
    assert len(ACOULOGICAL_FAMILIES) == 5
    assert len(CANONICAL_TIER_CATEGORIES) == 16
    for name in (
        "ACOULOGICAL_FAMILIES",
        "AKOUO_AUDITUM_PROFILE_ID",
        "AUDITUM_ACOULOGY_PROFILE_ID",
        "AUDITUM_ACOULOGY_SCHEMA",
        "AUDITUM_LAYER_SCHEMA",
        "AUDITUM_POLICY_SCHEMA",
        "CANONICAL_TIER_CATEGORIES",
        "MODE_TO_ACOULOGICAL_FAMILY",
        "list_listening_modes",
        "listening_mode_to_mode_frame",
        "listening_profile_orientation",
        "listening_profile_to_auditum_policy",
        "agent_report_to_observation_layer",
        "route_decision_to_governance_layer",
        "ensemble_to_acoulogy_extension",
        "observation_layer_to_akouo_summary",
    ):
        assert name in akouo_contract.__all__
        assert hasattr(akouo_contract, name)

    modes = list_listening_modes()
    assert len(modes) == 17
    assert set(MODE_TO_ACOULOGICAL_FAMILY) == set(modes)
    assert set(MODE_TO_ACOULOGICAL_FAMILY.values()) == set(ACOULOGICAL_FAMILIES)
    assert "signal-inspection-listening" in modes
    assert "agent-native-listening" in modes
    assert "memory-lineage-listening" in modes
    assert "sovereign-listening" in modes
    assert "akouo-router" not in modes
    assert "reference-layer" not in modes
    assert modes == list_listening_modes(manifest_path=REPO_ROOT / "akouo.manifest.json")


def test_standalone_without_auditum_installed():
    report = _example_report()
    before = deepcopy(report)
    profile = json.loads(
        (REPO_ROOT / "presets" / "listening-md" / "minimal" / "profile.json").read_text(encoding="utf-8")
    )
    with patch.dict(
        sys.modules,
        {
            "auditum": None,
            "auditum.schema": None,
            "auditum.errors": None,
            "auditum.manifest": None,
        },
    ):
        orient = listening_profile_orientation(profile)
        layer = agent_report_to_observation_layer(
            report,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            listening_mode="signal-inspection-listening",
            orientation_sha256=orient["orientation_sha256"],
            listening_profile=profile,
        )
        summary = observation_layer_to_akouo_summary(layer)

    assert report == before
    assert layer["schema"] == "auditum.layer/1"
    assert layer["kind"] == "observation"
    assert layer["claim_permissions"] == {"heard_allowed": False}
    assert summary["listening_mode"] == "signal-inspection-listening"
    assert summary["orientation_sha256"] == profile["document_sha256"]
    assert summary["feature_status_counts"] == {"known": 1}


def test_first_order_agent_report_media_anchored_and_metadata():
    report = _example_report()
    report["features"][0]["claim"]["time_range"] = {"start_s": 0.05, "end_s": 0.2}
    report["features"].append(
        {
            "feature_id": "feature:speaker-id",
            "namespace": "fixture.voice",
            "name": "speaker-identity",
            "category": "undetermined",
            "claim": {
                "claim_id": "claim:speaker-id",
                "statement": "Speaker identification is withheld by covenant policy.",
                "confidence": "undetermined",
                "source": "model",
                "evidence_refs": ["receipt:filtered-resample"],
                "listening_pass_id": report["listening_pass_id"],
            },
            "value": {
                "status": "withheld",
                "reason": "Withheld under explicit listening covenant.",
            },
        }
    )

    apparatus = {
        "name": "fixture-audio-analyzer",
        "version": "1.2.0",
        "provider_id": "local",
        "model_id": "fixture/audio-inspect",
        "requested_model_id": "fixture/audio-inspect",
        "deployment_id": "local-cpu-0",
        "revision": "rev-2026-12",
        "runtime_backend": "cpu",
        "prompt_sha256": "a" * 64,
        "aperture_hz": [20, 8000],
    }
    rendition = {
        "submitted_sha256": "b" * 64,
        "representation_form": "waveform",
        "sample_rate_hz": 16000,
        "channels": 1,
        "start_sample": 0,
        "end_sample": 4000,
        "start_ms": 0,
        "end_ms": 250,
        "encoding": "pcm_s16le",
        "transformations": ["mono_mixdown"],
        "binding_basis": "verified",
    }
    telemetry = {
        "status": "complete",
        "latency_ms": 84.5,
        "input_tokens": 120,
        "output_tokens": 45,
        "cost_usd": 0.0,
    }

    layer = agent_report_to_observation_layer(
        report,
        parent_ids=[GENESIS_ID],
        created_at=T0,
        listening_mode="signal-inspection-listening",
        media_ref="m0",
        time_basis="media_offset_ms",
        orientation_sha256="c" * 64,
        context_policy="independent",
        input_rendition=rendition,
        apparatus=apparatus,
        telemetry=telemetry,
    )
    _assert_valid_auditum_layer(layer)

    assert layer["target_kind"] == "media"
    assert layer["time_basis"] == "media_offset_ms"
    assert layer["media_ref"] == "m0"
    assert layer["listening_mode"] == "signal-inspection-listening"
    assert layer["orientation_sha256"] == "c" * 64
    assert layer["context_policy"] == "independent"
    assert "context_layer_ids" not in layer
    assert layer["claim_permissions"] == {"heard_allowed": False}
    assert layer["apparatus"] == apparatus
    assert layer["input_rendition"] == rendition
    assert layer["telemetry"] == telemetry
    assert layer["limits"] == report["limitations"]

    assert [tier["name"] for tier in layer["tiers"]] == ["fixture.audio", "fixture.voice"]
    known_ev = layer["tiers"][0]["events"][0]
    assert known_ev["label"] == "window-duration"
    assert known_ev["basis"] == "measured"
    assert known_ev["value_status"] == "known"
    assert known_ev["value"] == 10
    assert known_ev["unit"] == "s"
    assert known_ev["start_ms"] == 50
    assert known_ev["end_ms"] == 200
    assert known_ev["confidence_kind"] == "not_provided"
    assert "confidence" not in known_ev

    withheld_ev = layer["tiers"][1]["events"][0]
    assert withheld_ev["label"] == "speaker-identity"
    assert withheld_ev["basis"] == "undetermined"
    assert withheld_ev["value_status"] == "withheld"
    assert withheld_ev["absence_reason"] == "Withheld under explicit listening covenant."
    assert "value" not in withheld_ev
    assert "unit" not in withheld_ev

    ext = layer["ext"][AKOUO_AUDITUM_PROFILE_ID]
    assert ext["contract"] == "akouo/agent-report/v0.1"
    assert ext["report_id"] == report["report_id"]
    assert ext["listening_pass_id"] == report["listening_pass_id"]
    assert ext["subject_ref"] == report["subject_ref"]
    assert ext["apparatus_ref"] == report["apparatus_ref"]
    assert ext["recipients"] == report["recipients"]
    assert ext["report_of_refs"] == []

    summary = observation_layer_to_akouo_summary(layer)
    assert summary["profile_id"] == AKOUO_AUDITUM_PROFILE_ID
    assert summary["listening_mode"] == "signal-inspection-listening"
    assert summary["target_kind"] == "media"
    assert summary["is_second_report"] is False
    assert summary["claim_permissions"] == {"heard_allowed": False}
    assert summary["orientation_sha256"] == "c" * 64
    assert summary["feature_status_counts"] == {"known": 1, "withheld": 1}
    assert summary["feature_statuses"][0]["has_value"] is True
    assert summary["feature_statuses"][1]["has_value"] is False
    assert summary["feature_statuses"][1]["absence_reason"] == "Withheld under explicit listening covenant."


def test_second_report_observation_layer():
    route, report = _second_report_route_and_report()
    layer = agent_report_to_observation_layer(
        report,
        parent_ids=[PRIOR_LAYER_ID],
        created_at=T1,
        listening_mode="memory-lineage-listening",
        route=route,
        context_policy="informed",
        context_layer_ids=[PRIOR_LAYER_ID],
        report_of_layer_ids=[PRIOR_LAYER_ID],
    )
    _assert_valid_auditum_layer(layer)

    assert layer["target_kind"] == "layer"
    assert layer["report_of_layer_ids"] == [PRIOR_LAYER_ID]
    assert layer["context_policy"] == "informed"
    assert layer["context_layer_ids"] == [PRIOR_LAYER_ID]
    assert layer["claim_permissions"] == {
        "heard_allowed": False,
        "measured_allowed": False,
        "inferred_allowed": True,
        "interpreted_allowed": True,
        "speculative_allowed": False,
        "must_include_undetermined": True,
    }
    assert layer["mode_frame"] == {
        "family": "ecological_mediated_lineage",
        "mode_id": "memory-lineage-listening",
        "role": "primary",
        "skill_ref": "akouo/v0.10/skills/memory-lineage-listening",
    }
    assert layer["sonic_register"] == "symbolic_inscribed"
    assert layer["evidence_level"] == "second_order_report"
    assert layer["auditory_scales"] == ["long_duration"]
    assert {tier["name"]: tier["category"] for tier in layer["tiers"]} == {
        "akouo.lineage": "memory_lineage",
        "akouo.lineage.undetermined": "undetermined_limits",
    }
    assert layer["ext"][AKOUO_AUDITUM_PROFILE_ID]["report_of_refs"] == ["record:retained"]
    assert layer["ext"][AKOUO_AUDITUM_PROFILE_ID]["route"]["profile"] == "second_report"

    summary = observation_layer_to_akouo_summary(layer)
    assert summary["is_second_report"] is True
    assert summary["target_kind"] == "layer"
    assert summary["report_of_layer_ids"] == [PRIOR_LAYER_ID]
    assert summary["report_of_refs"] == ["record:retained"]
    assert summary["listening_mode"] == "memory-lineage-listening"
    assert summary["claim_permissions"]["heard_allowed"] is False
    assert summary["claim_permissions"]["measured_allowed"] is False
    assert summary["feature_status_counts"] == {"known": 1, "unknown": 1}


def test_representation_route_layer_with_reading_convention():
    route, report = _representation_route_and_report()
    layer = agent_report_to_observation_layer(
        report,
        parent_ids=[GENESIS_ID],
        created_at=T2,
        route=route,
    )
    _assert_valid_auditum_layer(layer)

    assert layer["target_kind"] == "representation"
    assert layer["listening_mode"] == "agent-native-listening"
    assert layer["reading_convention"] == {"id": "fixture:morse", "revision": "1"}
    assert layer["claim_permissions"]["heard_allowed"] is False
    assert layer["claim_permissions"]["measured_allowed"] is False
    assert layer["claim_permissions"]["interpreted_allowed"] is True
    assert layer["claim_permissions"]["speculative_allowed"] is True

    explicit_layer = agent_report_to_observation_layer(
        report,
        parent_ids=[GENESIS_ID],
        created_at=T2,
        listening_mode="symbolic-fictional-listening",
        route=route,
        reading_convention={"id": "fixture:custom-notation", "revision": "2"},
    )
    _assert_valid_auditum_layer(explicit_layer)
    assert explicit_layer["listening_mode"] == "symbolic-fictional-listening"
    assert explicit_layer["reading_convention"] == {
        "id": "fixture:custom-notation",
        "revision": "2",
    }

    summary = observation_layer_to_akouo_summary(layer)
    assert summary["target_kind"] == "representation"
    assert summary["reading_convention"] == {"id": "fixture:morse", "revision": "1"}
    assert summary["claim_permissions"]["heard_allowed"] is False
    assert summary["feature_status_counts"] == {"known": 1, "not_applicable": 1}


@pytest.mark.parametrize(
    "preset_name",
    ["minimal", "research", "phantom-acoustics", "covenant", "swarm"],
)
def test_listening_profile_orientation_and_zero_prose_leakage(preset_name: str):
    preset_dir = REPO_ROOT / "presets" / "listening-md" / preset_name
    profile = json.loads((preset_dir / "profile.json").read_text(encoding="utf-8"))
    prose = (preset_dir / "LISTENING.md").read_text(encoding="utf-8")

    orientation = listening_profile_orientation(profile)
    assert orientation == {
        "orientation_sha256": profile["document_sha256"],
        "profile_ref": profile["profile_ref"],
        "revision_ref": profile["revision_ref"],
        "content_included": False,
    }

    layer = agent_report_to_observation_layer(
        _example_report(),
        parent_ids=[GENESIS_ID],
        created_at=T0,
        listening_mode="sovereign-listening",
        listening_profile=profile,
    )
    _assert_valid_auditum_layer(layer)
    assert layer["orientation_sha256"] == profile["document_sha256"]
    assert layer["ext"][AKOUO_AUDITUM_PROFILE_ID]["listening_profile"] == orientation

    serialized = json.dumps(layer)
    prose_lines = [
        line.strip()
        for line in prose.splitlines()
        if len(line.strip()) >= 24 and not line.strip().startswith("```")
    ]
    assert prose_lines
    for line in prose_lines:
        assert line not in serialized

    summary = observation_layer_to_akouo_summary(layer)
    assert summary["orientation_sha256"] == profile["document_sha256"]
    assert summary["listening_profile"] == orientation
    auditum_mod = _load_auditum_module()
    if auditum_mod is not None:
        manifest_mod = importlib.import_module("auditum.manifest")
        assert manifest_mod.unsafe_text(orientation["revision_ref"]) is False


def test_known_vs_absent_feature_values_and_time_basis():
    report = _example_report()
    report["features"] = [
        {
            "feature_id": "f:known",
            "namespace": "akouo.signal",
            "name": "centroid",
            "category": "measured",
            "claim": {
                "claim_id": "c:known",
                "statement": "Spectral centroid computed over frame.",
                "confidence": "high",
                "source": "dsp",
                "evidence_refs": ["repr:16k"],
                "listening_pass_id": report["listening_pass_id"],
                "time_range": {"start_s": 0.1, "end_s": 0.25},
            },
            "value": {"status": "known", "value": 1240.5, "unit": "Hz"},
        },
        {
            "feature_id": "f:unknown",
            "namespace": "akouo.signal",
            "name": "room-rt60",
            "category": "undetermined",
            "claim": {
                "claim_id": "c:unknown",
                "statement": "RT60 could not be estimated from steady tone.",
                "confidence": "undetermined",
                "source": "dsp",
                "evidence_refs": ["repr:16k"],
                "listening_pass_id": report["listening_pass_id"],
            },
            "value": {"status": "unknown", "reason": "No decay tail present."},
        },
        {
            "feature_id": "f:withheld",
            "namespace": "akouo.covenant",
            "name": "voice-biometrics",
            "category": "undetermined",
            "claim": {
                "claim_id": "c:withheld",
                "statement": "Voice biometric inference withheld.",
                "confidence": "undetermined",
                "source": "model",
                "evidence_refs": ["repr:16k"],
                "listening_pass_id": report["listening_pass_id"],
            },
            "value": {"status": "withheld", "reason": "Prohibited by listening covenant."},
        },
        {
            "feature_id": "f:unavailable",
            "namespace": "akouo.signal",
            "name": "ultrasonic-band",
            "category": "undetermined",
            "claim": {
                "claim_id": "c:unavailable",
                "statement": "Band above Nyquist is absent in 16 kHz rendition.",
                "confidence": "undetermined",
                "source": "metadata",
                "evidence_refs": ["repr:16k"],
                "listening_pass_id": report["listening_pass_id"],
            },
            "value": {"status": "unavailable", "reason": "Nyquist limit is 8 kHz."},
        },
        {
            "feature_id": "f:na",
            "namespace": "akouo.fiction",
            "name": "mythic-reading",
            "category": "speculative",
            "claim": {
                "claim_id": "c:na",
                "statement": "Declared speculative frame with no scalar quantity.",
                "confidence": "low",
                "source": "model",
                "evidence_refs": ["repr:16k"],
                "listening_pass_id": report["listening_pass_id"],
            },
            "value": {"status": "not_applicable", "reason": "Qualitative speculative pass."},
        },
    ]

    unanchored = agent_report_to_observation_layer(
        report,
        parent_ids=[GENESIS_ID],
        created_at=T0,
        time_basis="unanchored",
    )
    _assert_valid_auditum_layer(unanchored)
    known_unanchored = unanchored["tiers"][0]["events"][0]
    assert "start_ms" not in known_unanchored
    assert "end_ms" not in known_unanchored

    anchored = agent_report_to_observation_layer(
        report,
        parent_ids=[GENESIS_ID],
        created_at=T0,
        time_basis="media_offset_ms",
        media_ref="m0",
    )
    _assert_valid_auditum_layer(anchored)
    known_anchored = anchored["tiers"][0]["events"][0]
    assert known_anchored["start_ms"] == 100
    assert known_anchored["end_ms"] == 250

    all_events = [ev for tier in anchored["tiers"] for ev in tier["events"]]
    for ev in all_events:
        if ev["value_status"] == "known":
            assert "value" in ev and "unit" in ev
            assert "absence_reason" not in ev
        else:
            assert "value" not in ev and "unit" not in ev
            assert isinstance(ev["absence_reason"], str) and ev["absence_reason"]

    summary = observation_layer_to_akouo_summary(anchored)
    assert summary["feature_status_counts"] == {
        "known": 1,
        "unknown": 1,
        "withheld": 1,
        "unavailable": 1,
        "not_applicable": 1,
    }

    empty_report = _example_report()
    empty_report["features"] = []
    empty_layer = agent_report_to_observation_layer(
        empty_report,
        parent_ids=[GENESIS_ID],
        created_at=T0,
    )
    _assert_valid_auditum_layer(empty_layer)
    assert empty_layer["tiers"] == []
    assert observation_layer_to_akouo_summary(empty_layer)["feature_statuses"] == []

    plain_layer = {
        "schema": "auditum.layer/1",
        "kind": "observation",
        "parent_ids": [GENESIS_ID],
        "created_at": T0,
        "listener": {"type": "model", "id": "model:plain"},
        "time_basis": "unanchored",
        "listening_mode": "acoulogical-object-listening",
        "orientation_sha256": "d" * 64,
        "claim_permissions": {"heard_allowed": False},
        "tiers": [
            {
                "name": "plain",
                "events": [
                    {
                        "label": "texture",
                        "basis": "inferred",
                        "value_status": "known",
                        "value": "granular",
                        "unit": "label",
                    }
                ],
            }
        ],
    }
    _assert_valid_auditum_layer(plain_layer)
    plain_summary = observation_layer_to_akouo_summary(plain_layer)
    assert plain_summary["profile_id"] is None
    assert plain_summary["listening_mode"] == "acoulogical-object-listening"
    assert plain_summary["orientation_sha256"] == "d" * 64
    assert plain_summary["feature_status_counts"] == {"known": 1}


def test_heard_allowed_always_forced_false_even_with_permissive_route():
    route, report = _representation_route_and_report()
    permissive_route = deepcopy(route)
    permissive_route["claim_permissions"]["heard_allowed"] = True
    layer = agent_report_to_observation_layer(
        report,
        parent_ids=[GENESIS_ID],
        created_at=T2,
        route=permissive_route,
    )
    _assert_valid_auditum_layer(layer)
    assert layer["claim_permissions"]["heard_allowed"] is False


def test_fail_closed_rejections():
    # Invalid report: machine heard category
    bad_heard = _example_report()
    bad_heard["features"][0]["category"] = "heard"
    with pytest.raises(ValueError):
        agent_report_to_observation_layer(bad_heard, parent_ids=[GENESIS_ID], created_at=T0)

    # Invalid report: unknown value with numeric payload
    bad_absent = _example_report()
    bad_absent["features"][0]["value"] = {"status": "unknown", "reason": "missing", "value": 0}
    with pytest.raises(ValueError):
        agent_report_to_observation_layer(bad_absent, parent_ids=[GENESIS_ID], created_at=T0)

    # Invalid listening_mode (non-existent, router, reference-layer)
    for bad_mode in ("not-a-mode", "akouo-router", "reference-layer", ""):
        with pytest.raises(ValueError, match="listening_mode"):
            agent_report_to_observation_layer(
                _example_report(),
                parent_ids=[GENESIS_ID],
                created_at=T0,
                listening_mode=bad_mode,
            )

    # Invalid parent_ids & created_at
    for bad_parents in ([], ["not-a-sha256"], [GENESIS_ID, GENESIS_ID]):
        with pytest.raises(ValueError, match="parent_ids"):
            agent_report_to_observation_layer(_example_report(), parent_ids=bad_parents, created_at=T0)

    for bad_ts in ("2026-12-28T19:00:00+00:00", "2026-02-30T00:00:00Z", "not-a-time"):
        with pytest.raises(ValueError, match="created_at"):
            agent_report_to_observation_layer(_example_report(), parent_ids=[GENESIS_ID], created_at=bad_ts)

    # media_offset_ms requires media_ref
    with pytest.raises(ValueError, match="media_ref"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            time_basis="media_offset_ms",
        )

    # context_policy vs context_layer_ids semantic guards
    with pytest.raises(ValueError, match="independent"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            context_policy="independent",
            context_layer_ids=[GENESIS_ID],
        )
    with pytest.raises(ValueError, match="informed"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            context_policy="informed",
        )

    # Route permission violation (measured feature under measured_allowed=False route)
    rep_route, _ = _representation_route_and_report()
    with pytest.raises(ValueError, match="disallowed by claim_permissions"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            route=rep_route,
        )

    # Abstained route rejected fail-closed
    abstained = deepcopy(rep_route)
    abstained["decision"]["outcome"] = "abstain"
    with pytest.raises(ValueError, match="proceed"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            route=abstained,
        )

    # Listening profile tampering / prose injection / conflicting digest
    profile = json.loads(
        (REPO_ROOT / "presets" / "listening-md" / "minimal" / "profile.json").read_text(encoding="utf-8")
    )
    tampered = dict(profile, prose="raw listening prose")
    with pytest.raises(ValueError):
        listening_profile_orientation(tampered)
    with pytest.raises(ValueError, match="content_included"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            listening_profile={
                "orientation_sha256": profile["document_sha256"],
                "profile_ref": profile["profile_ref"],
                "revision_ref": profile["revision_ref"],
                "content_included": True,
            },
        )
    with pytest.raises(ValueError, match="conflicts"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            orientation_sha256="f" * 64,
            listening_profile=profile,
        )

    # Invalid apparatus / input_rendition / telemetry / summary inputs
    with pytest.raises(ValueError, match="aperture_hz"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            apparatus={"aperture_hz": [8000, 20]},
        )
    with pytest.raises(ValueError, match="end_sample"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            input_rendition={"start_sample": 100, "end_sample": 100},
        )
    with pytest.raises(ValueError, match="telemetry"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            telemetry={"latency_ms": 12.0},
        )
    with pytest.raises(ValueError, match="observation"):
        observation_layer_to_akouo_summary(
            {"schema": "auditum.layer/1", "kind": "encounter", "parent_ids": [], "created_at": T0, "subject": "x"}
        )


def test_end_to_end_auditum_pack_and_verify(tmp_path: Path):
    auditum_mod = _load_auditum_module()
    if auditum_mod is None:
        # Isolated environment without optional auditum-py: still assert standalone bridge invariants.
        layer = agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            listening_mode="signal-inspection-listening",
        )
        assert layer["schema"] == "auditum.layer/1"
        assert layer["ext"][AKOUO_AUDITUM_PROFILE_ID]["contract"] == "akouo/agent-report/v0.1"
        return

    wav = _make_wav(tmp_path / "tone.wav")
    bundle_dir = tmp_path / "akouo-session.auditum.d"
    _, _, genesis_id = auditum_mod.init_bundle(
        bundle_dir,
        subject="AKOÚŌ Auditum bridge conformance encounter",
        media_files=[("m0", wav, "wav", "audio/wav")],
        created_at=T0,
    )

    profile = json.loads(
        (REPO_ROOT / "presets" / "listening-md" / "covenant" / "profile.json").read_text(encoding="utf-8")
    )

    first_report = _example_report()
    first_report["features"][0]["claim"]["time_range"] = {"start_s": 0.0, "end_s": 0.25}
    first_report["features"].append(
        {
            "feature_id": "feature:identity",
            "namespace": "fixture.covenant",
            "name": "speaker-identity",
            "category": "undetermined",
            "claim": {
                "claim_id": "claim:identity",
                "statement": "Identity withheld under active listening profile.",
                "confidence": "undetermined",
                "source": "model",
                "evidence_refs": ["receipt:filtered-resample"],
                "listening_pass_id": first_report["listening_pass_id"],
            },
            "value": {"status": "withheld", "reason": "Withheld per listening covenant."},
        }
    )

    obs1 = agent_report_to_observation_layer(
        first_report,
        parent_ids=[genesis_id],
        created_at=T0,
        listening_mode="signal-inspection-listening",
        media_ref="m0",
        time_basis="media_offset_ms",
        listening_profile=profile,
        context_policy="independent",
        input_rendition={
            "submitted_sha256": hashlib.sha256(wav.read_bytes()).hexdigest(),
            "representation_form": "waveform",
            "sample_rate_hz": 16000,
            "channels": 1,
            "start_sample": 0,
            "end_sample": 4000,
            "start_ms": 0,
            "end_ms": 250,
            "encoding": "pcm_s16le",
            "binding_basis": "verified",
        },
        apparatus={
            "provider_id": "local",
            "model_id": "fixture/signal-inspector",
            "runtime_backend": "cpu",
            "aperture_hz": [20, 8000],
        },
        telemetry={"status": "complete", "latency_ms": 18.2, "cost_usd": 0.0},
    )
    obs1_id, _ = auditum_mod.append_layer(bundle_dir, obs1, parent_ids=[genesis_id], created_at=T0)

    second_route, second_report = _second_report_route_and_report()
    obs2 = agent_report_to_observation_layer(
        second_report,
        parent_ids=[obs1_id],
        created_at=T1,
        listening_mode="memory-lineage-listening",
        route=second_route,
        context_policy="informed",
        context_layer_ids=[obs1_id],
        report_of_layer_ids=[obs1_id],
    )
    obs2_id, _ = auditum_mod.append_layer(bundle_dir, obs2, parent_ids=[obs1_id], created_at=T1)

    rep_route, rep_report = _representation_route_and_report()
    obs3 = agent_report_to_observation_layer(
        rep_report,
        parent_ids=[obs2_id],
        created_at=T2,
        route=rep_route,
    )
    obs3_id, _ = auditum_mod.append_layer(bundle_dir, obs3, parent_ids=[obs2_id], created_at=T2)

    archive_path = tmp_path / "akouo-session.auditum"
    auditum_mod.pack(bundle_dir, archive_path)
    verification = auditum_mod.verify(archive_path)
    assert verification.ok, verification.errors
    assert verification.layer_count == 4
    assert AKOUO_AUDITUM_PROFILE_ID in verification.manifest["profiles"]

    unpacked = tmp_path / "unpacked.auditum.d"
    auditum_mod.unpack(archive_path, unpacked)
    for lid, expected_kind in (
        (obs1_id, "media"),
        (obs2_id, "layer"),
        (obs3_id, "representation"),
    ):
        stored = json.loads((unpacked / "layers" / "sha256" / f"{lid[7:]}.json").read_text(encoding="utf-8"))
        summary = observation_layer_to_akouo_summary(stored)
        assert summary["profile_id"] == AKOUO_AUDITUM_PROFILE_ID
        assert summary["target_kind"] == expected_kind
        assert summary["claim_permissions"]["heard_allowed"] is False


def test_orientation_identifier_rejects_prose_and_non_digest_profile_refs():
    prose_bytes = (
        REPO_ROOT / "presets" / "listening-md" / "minimal" / "LISTENING.md"
    ).read_bytes()
    sentence_ref = "Attend to the material actually supplied."
    prose_doc = create_document(
        prose_bytes,
        document_id="fixture:doc:prose-ref",
        revision_ref=sentence_ref,
        representation_ref="fixture:repr:prose-ref",
        artifact_ref="fixture:artifact:prose-ref",
        authors=["fixture-author"],
        authored_at=T0,
        terms_ref="fixture:terms",
        schemas_dir=SCHEMAS_DIR,
    )
    prose_profile = compile_profile(prose_doc, prose_bytes, schemas_dir=SCHEMAS_DIR)

    with pytest.raises(ValueError, match="revision_ref"):
        listening_profile_orientation(prose_profile, schemas_dir=SCHEMAS_DIR)

    with pytest.raises(ValueError, match="revision_ref"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            listening_profile=prose_profile,
            schemas_dir=SCHEMAS_DIR,
        )

    for bad_revision in (
        "file:///synthetic/location",
        "https://localhost/fake",
        "file:synthetic",
        "http:example.com",
        "https:example.com",
        "sftp:example.org",
        "custom:example.org",
        "akouo:localhost:v1",
        "akouo:127.0.0.1:v1",
        "akouo:..:v1",
        "C:",
        "C:localfile",
        "akouo:C:localfile",
        "cas:opaque",
        "user@host:v1",
    ):
        bad_doc = create_document(
            prose_bytes,
            document_id="fixture:doc:unsafe-ref",
            revision_ref=bad_revision,
            representation_ref="fixture:repr:unsafe-ref",
            artifact_ref="fixture:artifact:unsafe-ref",
            authors=["fixture-author"],
            authored_at=T0,
            terms_ref="fixture:terms",
            schemas_dir=SCHEMAS_DIR,
        )
        bad_profile = compile_profile(bad_doc, prose_bytes, schemas_dir=SCHEMAS_DIR)
        with pytest.raises(ValueError, match="revision_ref"):
            listening_profile_orientation(bad_profile, schemas_dir=SCHEMAS_DIR)
        with pytest.raises(ValueError, match="revision_ref"):
            agent_report_to_observation_layer(
                _example_report(),
                parent_ids=[GENESIS_ID],
                created_at=T0,
                listening_profile=bad_profile,
                schemas_dir=SCHEMAS_DIR,
            )

    valid_profile = json.loads(
        (REPO_ROOT / "presets" / "listening-md" / "minimal" / "profile.json").read_text(
            encoding="utf-8"
        )
    )

    non_digest_profile = deepcopy(valid_profile)
    non_digest_profile["profile_ref"] = "profile:minimal-v1"
    with pytest.raises(ValueError, match="profile_ref"):
        listening_profile_orientation(non_digest_profile, schemas_dir=SCHEMAS_DIR)

    mismatched_digest_profile = deepcopy(valid_profile)
    mismatched_digest_profile["profile_ref"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="profile_ref"):
        listening_profile_orientation(mismatched_digest_profile, schemas_dir=SCHEMAS_DIR)

    for bad_orientation in (
        {
            "orientation_sha256": valid_profile["document_sha256"],
            "profile_ref": "not-a-sha256-digest",
            "revision_ref": valid_profile["revision_ref"],
            "content_included": False,
        },
        {
            "orientation_sha256": valid_profile["document_sha256"],
            "profile_ref": valid_profile["profile_ref"],
            "revision_ref": sentence_ref,
            "content_included": False,
        },
        {
            "orientation_sha256": valid_profile["document_sha256"],
            "profile_ref": valid_profile["profile_ref"],
            "revision_ref": "a" * 129,
            "content_included": False,
        },
    ):
        with pytest.raises(ValueError):
            agent_report_to_observation_layer(
                _example_report(),
                parent_ids=[GENESIS_ID],
                created_at=T0,
                listening_profile=bad_orientation,
                schemas_dir=SCHEMAS_DIR,
            )


def test_target_kind_and_second_report_layer_invariants():
    second_route, second_report = _second_report_route_and_report()

    # Second-report route without explicit report_of_layer_ids must fail closed.
    for missing_layers in (None, []):
        with pytest.raises(ValueError, match="report_of_layer_ids"):
            agent_report_to_observation_layer(
                second_report,
                parent_ids=[PRIOR_LAYER_ID],
                created_at=T1,
                listening_mode="memory-lineage-listening",
                route=second_route,
                report_of_layer_ids=missing_layers,
                schemas_dir=SCHEMAS_DIR,
            )

    # Standalone report with non-empty report_of_refs also requires report_of_layer_ids.
    with pytest.raises(ValueError, match="report_of_layer_ids"):
        agent_report_to_observation_layer(
            second_report,
            parent_ids=[PRIOR_LAYER_ID],
            created_at=T1,
            listening_mode="memory-lineage-listening",
            schemas_dir=SCHEMAS_DIR,
        )

    # Representation route must reject report_of_layer_ids and non-empty report_of_refs.
    rep_route, rep_report = _representation_route_and_report()
    with pytest.raises(ValueError, match="representation-route/v1"):
        agent_report_to_observation_layer(
            rep_report,
            parent_ids=[GENESIS_ID],
            created_at=T2,
            route=rep_route,
            report_of_layer_ids=[PRIOR_LAYER_ID],
            schemas_dir=SCHEMAS_DIR,
        )

    rep_report_with_refs = deepcopy(rep_report)
    rep_report_with_refs["report_of_refs"] = ["record:prior"]
    with pytest.raises(ValueError, match="representation-route/v1"):
        agent_report_to_observation_layer(
            rep_report_with_refs,
            parent_ids=[GENESIS_ID],
            created_at=T2,
            route=rep_route,
            schemas_dir=SCHEMAS_DIR,
        )

    # First-order report with empty report_of_refs must reject ungrounded report_of_layer_ids.
    with pytest.raises(ValueError, match="report_of_refs"):
        agent_report_to_observation_layer(
            _example_report(),
            parent_ids=[GENESIS_ID],
            created_at=T0,
            report_of_layer_ids=[PRIOR_LAYER_ID],
            schemas_dir=SCHEMAS_DIR,
        )


def test_agent_route_report_binding_enforced():
    second_route, second_report = _second_report_route_and_report()

    # Mismatched listener_id against retained route is rejected fail-closed.
    wrong_listener = deepcopy(second_report)
    wrong_listener["listener_id"] = "agent:other-listener"
    with pytest.raises(ValueError, match="listener_id"):
        agent_report_to_observation_layer(
            wrong_listener,
            parent_ids=[PRIOR_LAYER_ID],
            created_at=T1,
            listening_mode="memory-lineage-listening",
            route=second_route,
            report_of_layer_ids=[PRIOR_LAYER_ID],
            schemas_dir=SCHEMAS_DIR,
        )

    # Unresolved evidence_refs outside route scope is rejected fail-closed.
    unrelated_evidence = deepcopy(second_report)
    unrelated_evidence["features"][0]["claim"]["evidence_refs"] = ["evidence:unrelated"]
    with pytest.raises(ValueError, match="unresolved"):
        agent_report_to_observation_layer(
            unrelated_evidence,
            parent_ids=[PRIOR_LAYER_ID],
            created_at=T1,
            listening_mode="memory-lineage-listening",
            route=second_route,
            report_of_layer_ids=[PRIOR_LAYER_ID],
            schemas_dir=SCHEMAS_DIR,
        )

    # Missing required undetermined claim when route requires it is rejected.
    no_undetermined = deepcopy(second_report)
    no_undetermined["features"] = [no_undetermined["features"][0]]
    with pytest.raises(ValueError, match="undetermined"):
        agent_report_to_observation_layer(
            no_undetermined,
            parent_ids=[PRIOR_LAYER_ID],
            created_at=T1,
            listening_mode="memory-lineage-listening",
            route=second_route,
            report_of_layer_ids=[PRIOR_LAYER_ID],
            schemas_dir=SCHEMAS_DIR,
        )

    # Beyond route with a measured feature enforces measurement_refs binding.
    access = json.loads(
        (REPO_ROOT / "tests" / "fixtures" / "spectral-access.json").read_text(encoding="utf-8")
    )
    spectral = json.loads(
        (REPO_ROOT / "examples" / "extended-spectrum-request-example.json").read_text(
            encoding="utf-8"
        )
    )
    beyond_req = json.loads(
        (REPO_ROOT / "examples" / "agent-route-request-example.json").read_text(encoding="utf-8")
    )
    beyond_req.update(profile="beyond", requested_categories=["measured"])
    beyond_route = plan_agent_route(
        beyond_req,
        access,
        validate_access=Mock(return_value=[]),
        spectral_request=spectral,
        schemas_dir=SCHEMAS_DIR,
        manifest_path=REPO_ROOT / "agent-routes.manifest.json",
    )
    assert beyond_route["decision"]["outcome"] == "proceed"

    beyond_report = {
        "contract": "akouo/agent-report/v0.1",
        "report_id": beyond_req["report_id"],
        "listener_id": beyond_req["listener_id"],
        "listening_pass_id": beyond_req["listening_pass_id"],
        "subject_ref": beyond_req["relation"]["ref"],
        "input_refs": deepcopy(beyond_req["input_refs"]),
        "apparatus_ref": beyond_req["apparatus_ref"],
        "report_format": "structured",
        "recipients": deepcopy(beyond_req["recipients"]),
        "report_of_refs": deepcopy(beyond_req["report_of_refs"]),
        "features": [
            {
                "feature_id": "feature:band-energy",
                "namespace": "akouo.spectral",
                "name": "band-energy",
                "category": "measured",
                "claim": {
                    "claim_id": "claim:band-energy",
                    "statement": "Measured band energy from separately validated measurement output.",
                    "confidence": "high",
                    "source": "dsp",
                    "evidence_refs": ["measurement:result"],
                    "listening_pass_id": beyond_req["listening_pass_id"],
                },
                "value": {"status": "known", "value": 42, "unit": "Hz"},
            },
            {
                "feature_id": "feature:unknown",
                "namespace": "akouo.spectral",
                "name": "unobserved-band",
                "category": "undetermined",
                "claim": {
                    "claim_id": "claim:unknown",
                    "statement": "Features outside the validated band remain undetermined.",
                    "confidence": "undetermined",
                    "source": "model",
                    "evidence_refs": [beyond_req["input_refs"][0]],
                    "listening_pass_id": beyond_req["listening_pass_id"],
                },
                "value": {"status": "unknown", "reason": "Outside declared band."},
            },
        ],
        "limitations": ["Synthetic beyond-band route test."],
    }

    with pytest.raises(ValueError, match="unresolved|measurement"):
        agent_report_to_observation_layer(
            beyond_report,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            listening_mode="agent-native-listening",
            route=beyond_route,
            schemas_dir=SCHEMAS_DIR,
        )

    beyond_layer = agent_report_to_observation_layer(
        beyond_report,
        parent_ids=[GENESIS_ID],
        created_at=T0,
        listening_mode="agent-native-listening",
        route=beyond_route,
        measurement_refs=["measurement:result"],
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_layer(beyond_layer)
    assert beyond_layer["target_kind"] == "media"
    assert beyond_layer["claim_permissions"]["measured_allowed"] is True
    assert beyond_layer["claim_permissions"]["heard_allowed"] is False


# ---------------------------------------------------------------------------
# Auditum v1.0-draft3 (0.3.0) tests: mode_frame, policy, route_decision, acoulogy
# ---------------------------------------------------------------------------

def test_all_17_modes_map_to_five_acoulogical_families_and_mode_frame():
    expected_families = {
        "perceptual_morphological": {
            "acoulogical-object-listening",
            "musical-aesthetic-listening",
            "embodied-affective-listening",
            "audiovisual-scenic-listening",
        },
        "signal_material_machine": {
            "signal-inspection-listening",
            "material-event-listening",
            "agent-native-listening",
        },
        "semantic_vocal_symbolic": {
            "voice-speech-listening",
            "symbolic-fictional-listening",
        },
        "ecological_mediated_lineage": {
            "ecological-posthuman-listening",
            "transductive-media-listening",
            "memory-lineage-listening",
        },
        "critical_evidentiary_sovereign": {
            "forensic-archival-listening",
            "critical-political-listening",
            "accessibility-normative-listening",
            "corpus-listening",
            "sovereign-listening",
        },
    }
    assert sum(len(v) for v in expected_families.values()) == 17

    auditum_mod = _load_auditum_module()
    manifest_mod = importlib.import_module("auditum.manifest") if auditum_mod is not None else None

    report = _example_report()
    for family, modes in expected_families.items():
        for mode in sorted(modes):
            assert MODE_TO_ACOULOGICAL_FAMILY[mode] == family
            frame = listening_mode_to_mode_frame(
                mode,
                role="primary",
                submodes=["reduced-pass"],
                causal_situation="acousmatic_contextual",
                tradition="algorithmic-acoulogy",
            )
            assert frame == {
                "family": family,
                "mode_id": mode,
                "role": "primary",
                "skill_ref": f"akouo/v0.10/skills/{mode}",
                "submodes": ["reduced-pass"],
                "causal_situation": "acousmatic_contextual",
                "tradition": "algorithmic-acoulogy",
            }
            if manifest_mod is not None:
                assert manifest_mod.unsafe_text(frame["skill_ref"]) is False

            layer = agent_report_to_observation_layer(
                report,
                parent_ids=[GENESIS_ID],
                created_at=T0,
                listening_mode=mode,
            )
            _assert_valid_auditum_layer(layer)
            assert layer["listening_mode"] == mode
            assert layer["mode_frame"]["family"] == family
            assert layer["mode_frame"]["mode_id"] == mode
            assert layer["mode_frame"]["skill_ref"] == f"akouo/v0.10/skills/{mode}"
            assert layer["mode_frame"]["role"] in {
                "solo",
                "primary",
                "secondary",
                "corrective",
                "comparative",
                "archival",
                "governance",
                "other",
            }
            summary = observation_layer_to_akouo_summary(layer)
            assert summary["mode_frame"] == layer["mode_frame"]
            assert summary["acoulogical_family"] == family

    # Explicit mode_frame conflicts fail closed.
    with pytest.raises(ValueError, match="mode_frame.family"):
        agent_report_to_observation_layer(
            report,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            listening_mode="signal-inspection-listening",
            mode_frame={"family": "perceptual_morphological"},
        )
    with pytest.raises(ValueError, match="mode_frame.mode_id"):
        agent_report_to_observation_layer(
            report,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            listening_mode="signal-inspection-listening",
            mode_frame={"family": "signal_material_machine", "mode_id": "material-event-listening"},
        )
    with pytest.raises(ValueError, match="listening_mode"):
        listening_mode_to_mode_frame("akouo-router")


def test_draft3_observation_fields_and_16_tier_categories():
    report = _example_report()
    report["features"] = [
        {
            "feature_id": f"feature:{idx}",
            "namespace": f"ns.{cat}",
            "name": f"metric-{cat}",
            "category": "undetermined" if cat == "undetermined_limits" else "measured",
            "claim": {
                "claim_id": f"claim:{idx}",
                "statement": f"Structured feature in category {cat}.",
                "confidence": "undetermined" if cat == "undetermined_limits" else "high",
                "source": "dsp",
                "evidence_refs": ["receipt:filtered-resample"],
                "listening_pass_id": report["listening_pass_id"],
            },
            "value": (
                {"status": "unknown", "reason": "Explicitly undetermined limit."}
                if cat == "undetermined_limits"
                else {"status": "known", "value": idx, "unit": "score"}
            ),
        }
        for idx, cat in enumerate(CANONICAL_TIER_CATEGORIES)
    ]

    override_map = {f"ns.{cat}": cat for cat in CANONICAL_TIER_CATEGORIES}
    layer = agent_report_to_observation_layer(
        report,
        parent_ids=[GENESIS_ID],
        created_at=T0,
        listening_mode="signal-inspection-listening",
        mode_role="primary",
        media_ref="m0",
        time_basis="media_sample",
        sonic_register="machine_signal",
        auditory_scales=["micro", "event"],
        clock_domain="media_sample",
        evidence_level="instrument_measured",
        policy_layer_ids=[PRIOR_LAYER_ID],
        must_include_undetermined=True,
        tier_categories=override_map,
        listener_role="dsp_inspector",
        apparatus={
            "name": "multires-dsp",
            "substrate": "dsp_deterministic",
            "known_blind_spots": ["below 20 Hz infrasound", "uncalibrated SPL"],
        },
    )
    _assert_valid_auditum_layer(layer)
    assert layer["time_basis"] == "media_sample"
    assert layer["media_ref"] == "m0"
    assert layer["listener"]["role"] == "dsp_inspector"
    assert layer["sonic_register"] == "machine_signal"
    assert layer["auditory_scales"] == ["micro", "event"]
    assert layer["clock_domain"] == "media_sample"
    assert layer["evidence_level"] == "instrument_measured"
    assert layer["policy_layer_ids"] == [PRIOR_LAYER_ID]
    assert layer["claim_permissions"] == {"heard_allowed": False, "must_include_undetermined": True}
    assert layer["apparatus"]["substrate"] == "dsp_deterministic"
    assert layer["apparatus"]["known_blind_spots"] == ["below 20 Hz infrasound", "uncalibrated SPL"]

    emitted_categories = [tier["category"] for tier in layer["tiers"]]
    assert emitted_categories == list(CANONICAL_TIER_CATEGORIES)

    summary = observation_layer_to_akouo_summary(layer)
    assert summary["sonic_register"] == "machine_signal"
    assert summary["auditory_scales"] == ["micro", "event"]
    assert summary["evidence_level"] == "instrument_measured"
    assert summary["policy_layer_ids"] == [PRIOR_LAYER_ID]
    assert len(summary["tier_categories"]) == 16
    assert all(fs["tier_category"] in CANONICAL_TIER_CATEGORIES for fs in summary["feature_statuses"])

    # Standalone report with only measured features + must_include_undetermined=True synthesizes undetermined_limits tier.
    measured_only = _example_report()
    layer_with_limits = agent_report_to_observation_layer(
        measured_only,
        parent_ids=[GENESIS_ID],
        created_at=T0,
        listening_mode="signal-inspection-listening",
        must_include_undetermined=True,
    )
    _assert_valid_auditum_layer(layer_with_limits)
    assert any(t["category"] == "undetermined_limits" for t in layer_with_limits["tiers"])
    undet_tier = next(t for t in layer_with_limits["tiers"] if t["category"] == "undetermined_limits")
    assert undet_tier["events"][0]["basis"] == "undetermined"
    assert undet_tier["events"][0]["absence_reason"] == measured_only["limitations"][0]

    # Fail-closed checks for draft3 fields.
    with pytest.raises(ValueError, match="direct_perceptual"):
        agent_report_to_observation_layer(
            measured_only,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            evidence_level="direct_perceptual",
        )
    with pytest.raises(ValueError, match="media_ref"):
        agent_report_to_observation_layer(
            measured_only,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            time_basis="media_sample",
        )
    with pytest.raises(ValueError, match="sonic_register"):
        agent_report_to_observation_layer(
            measured_only,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            sonic_register="invalid_register",
        )
    with pytest.raises(ValueError, match="auditory_scales"):
        agent_report_to_observation_layer(
            measured_only,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            auditory_scales=["micro", "micro"],
        )
    with pytest.raises(ValueError, match="tier_categories"):
        agent_report_to_observation_layer(
            measured_only,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            tier_categories={"fixture.audio": "not_a_category"},
        )
    with pytest.raises(ValueError, match="substrate"):
        agent_report_to_observation_layer(
            measured_only,
            parent_ids=[GENESIS_ID],
            created_at=T0,
            apparatus={"substrate": "unknown_substrate"},
        )


@pytest.mark.parametrize(
    "preset_name",
    ["minimal", "research", "phantom-acoustics", "covenant", "swarm"],
)
def test_listening_profile_to_auditum_policy_all_presets_and_markdown(preset_name: str):
    preset_dir = REPO_ROOT / "presets" / "listening-md" / preset_name
    profile_path = preset_dir / "profile.json"
    md_path = preset_dir / "LISTENING.md"
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    raw_md = md_path.read_bytes()
    prose = raw_md.decode("utf-8")

    from_profile = listening_profile_to_auditum_policy(profile, schemas_dir=SCHEMAS_DIR)
    from_profile_path = listening_profile_to_auditum_policy(profile_path, schemas_dir=SCHEMAS_DIR)
    from_md = listening_profile_to_auditum_policy(raw_md, policy_id=profile["revision_ref"], schemas_dir=SCHEMAS_DIR)
    from_md_path = listening_profile_to_auditum_policy(md_path, policy_id=profile["revision_ref"], schemas_dir=SCHEMAS_DIR)

    assert from_profile == from_profile_path
    assert from_md == from_md_path

    for compiled in (from_profile, from_md):
        pol = compiled["policy"]
        _assert_valid_auditum_policy(pol)
        assert pol["schema"] == "auditum.policy/1"
        assert pol["policy_id"] == profile["revision_ref"]
        assert pol["source_document_sha256"] == hashlib.sha256(raw_md).hexdigest()
        assert compiled["source_document_sha256"] == pol["source_document_sha256"]
        assert len(compiled["policy_profile_sha256"]) == 64

        # Commitment spans match exact UTF-8 byte slices of LISTENING.md,
        # and zero prose from those spans leaks into compiled policy JSON.
        serialized = json.dumps(pol)
        assert pol["commitment_spans"]
        checked_prose_lines = 0
        for span in pol["commitment_spans"]:
            chunk = raw_md[span["start_byte"] : span["end_byte"]]
            assert hashlib.sha256(chunk).hexdigest() == span["sha256"]
            for line in chunk.decode("utf-8").splitlines():
                stripped = line.strip()
                if len(stripped) >= 28:
                    assert stripped not in serialized
                    checked_prose_lines += 1
        assert checked_prose_lines > 0

        auditum_mod = _load_auditum_module()
        if auditum_mod is not None:
            assert compiled["policy_profile_sha256"] == auditum_mod.policy_profile_sha256(pol)

    # Covenant preset enforces bounded-disclosure (deny public audience).
    if preset_name == "covenant":
        assert from_profile["policy"]["constraints"]["redaction_policy"]["denied_audiences"] == ["public"]
        assert from_md["policy"]["constraints"]["redaction_policy"]["denied_audiences"] == ["public"]
        assert from_profile["policy"]["constraints"]["opacity_and_silence"]["require_attributed_refusal"] is True
    if preset_name == "phantom-acoustics":
        assert from_profile["policy"]["constraints"]["media_policy"]["forbid_audio_previews"] is True


def test_listening_profile_to_auditum_policy_auditum_markdown_parity_and_rejections():
    # Auditum-native YAML listening-controls-v1 fence matches auditum.compile_listening_markdown bit-for-bit!
    yaml_md = (
        "# Quiet River Covenant\n\n"
        "Personal reflection outside the control fence stays hashed in commitment_spans.\n\n"
        "```listening-controls-v1\n"
        "policy_id: covenant:quiet-river-v1\n"
        "policy_version: 1.0.0\n"
        "listening_modes:\n"
        "  allow: [signal-inspection-listening, ecological-posthuman-listening]\n"
        "  deny: [voice-speech-listening]\n"
        "claim_permissions:\n"
        "  heard_allowed: false\n"
        "  measured_allowed: true\n"
        "  must_include_undetermined: true\n"
        "forbidden_extractions: [speech_transcript, speaker_biometrics, inline_audio]\n"
        "media_policy:\n"
        "  retain_audio: false\n"
        "  max_window_ms: 5000\n"
        "  require_speech_free: true\n"
        "feature_policy:\n"
        "  max_reidentification_risk: low\n"
        "  forbid_reconstructable_features: true\n"
        "redaction_policy:\n"
        "  denied_audiences: [public]\n"
        "```\n\n"
        "Trailing personal commitment outside fence.\n"
    )
    compiled = listening_profile_to_auditum_policy(yaml_md)
    _assert_valid_auditum_policy(compiled["policy"])
    assert compiled["policy_id"] == "covenant:quiet-river-v1"
    assert compiled["policy"]["policy_version"] == "1.0.0"
    assert len(compiled["policy"]["commitment_spans"]) == 2
    assert "Personal reflection" not in json.dumps(compiled["policy"])
    assert "Trailing personal commitment" not in json.dumps(compiled["policy"])

    auditum_mod = _load_auditum_module()
    if auditum_mod is not None:
        native = auditum_mod.compile_listening_markdown(yaml_md)
        assert compiled["policy"] == native["policy"]
        assert compiled["policy_profile_sha256"] == native["policy_profile_sha256"]

    # Custom AKOÚŌ retention.target deny controls compile to full Auditum constraints.
    akouo_ret_md = (
        "# Strict Field Covenant\n\n"
        "```listening-controls-v1\n"
        '{"grammar":"akouo/listening-controls/v1","controls":['
        '{"control_id":"no-raw","gate":"retention","target":"retention.target","operator":"deny_values","values":["raw-audio","location","transcript","biometric","identity"],"required":true}'
        "]}\n"
        "```\n"
    )
    ret_compiled = listening_profile_to_auditum_policy(akouo_ret_md, policy_id="covenant:strict-field")
    _assert_valid_auditum_policy(ret_compiled["policy"])
    ret_c = ret_compiled["policy"]["constraints"]
    assert set(ret_c["forbidden_extractions"]) == {
        "inline_audio",
        "exact_location",
        "speech_transcript",
        "speaker_biometrics",
        "speaker_identity",
    }
    assert ret_c["feature_policy"]["forbid_reconstructable_features"] is True
    assert set(ret_c["redaction_policy"]["isolate_categories"]) == {
        "location",
        "transcript",
        "biometric",
        "identity",
    }

    # Fail-closed rejections.
    with pytest.raises(ValueError):
        listening_profile_to_auditum_policy("   \n")
    with pytest.raises(ValueError):
        listening_profile_to_auditum_policy(b"hello\x00world")
    with pytest.raises(ValueError, match="Unterminated"):
        listening_profile_to_auditum_policy("# Unclosed\n```listening-controls-v1\n{}\n")
    with pytest.raises(ValueError, match="Multiple"):
        listening_profile_to_auditum_policy(
            "```auditum-policy-v1\n{}\n```\n```listening-controls-v1\n{}\n```\n"
        )
    with pytest.raises(ValueError):
        listening_profile_to_auditum_policy(
            yaml_md,
            constraints={"forbidden_extractions": ["not_a_valid_extraction"]},
        )


def _akouo_controls_md(title: str, controls: list[dict[str, object]]) -> str:
    payload = json.dumps(
        {"grammar": "akouo/listening-controls/v1", "controls": controls},
        separators=(",", ":"),
    )
    return f"# {title}\n\n```listening-controls-v1\n{payload}\n```\n"


def test_akouo_controls_intersect_audience_allowlists():
    # Multiple required disclosure.destination allowlists must intersect, never union.
    overlap_controls = [
        {
            "control_id": "allow-a",
            "gate": "disclosure",
            "target": "disclosure.destination",
            "operator": "allow_values",
            "values": ["public", "researchers", "archive"],
            "required": True,
        },
        {
            "control_id": "allow-b",
            "gate": "disclosure",
            "target": "disclosure.destination",
            "operator": "allow_values",
            "values": ["archive", "researchers", "partners"],
            "required": True,
        },
    ]
    overlap_fwd = listening_profile_to_auditum_policy(
        _akouo_controls_md("Overlap", overlap_controls),
        policy_id="covenant:allowlist-overlap",
    )
    overlap_rev = listening_profile_to_auditum_policy(
        _akouo_controls_md("Overlap", list(reversed(overlap_controls))),
        policy_id="covenant:allowlist-overlap",
    )
    _assert_valid_auditum_policy(overlap_fwd["policy"])
    assert overlap_fwd["policy"]["constraints"]["redaction_policy"]["allowed_audiences"] == [
        "archive",
        "researchers",
    ]
    assert overlap_fwd["policy"]["constraints"] == overlap_rev["policy"]["constraints"]

    # Disjoint allowlists must collapse to [] (deny-all), never omitted or unioned.
    disjoint_controls = [
        {
            "control_id": "allow-public",
            "gate": "disclosure",
            "target": "disclosure.destination",
            "operator": "allow_values",
            "values": ["public"],
            "required": True,
        },
        {
            "control_id": "allow-archive",
            "gate": "disclosure",
            "target": "disclosure.destination",
            "operator": "allow_values",
            "values": ["archive"],
            "required": True,
        },
    ]
    disjoint = listening_profile_to_auditum_policy(
        _akouo_controls_md("Disjoint", disjoint_controls),
        policy_id="covenant:allowlist-disjoint",
    )
    _assert_valid_auditum_policy(disjoint["policy"])
    assert disjoint["policy"]["constraints"]["redaction_policy"]["allowed_audiences"] == []

    # Merging extra constraints also intersects allowlists rather than unioning them.
    merged = listening_profile_to_auditum_policy(
        _akouo_controls_md("Merged", overlap_controls),
        policy_id="covenant:allowlist-merged",
        constraints={
            "redaction_policy": {"allowed_audiences": ["archive", "internal"]},
            "media_policy": {"allowed_statuses": ["absent", "withheld", "ephemeral_local"]},
        },
    )
    _assert_valid_auditum_policy(merged["policy"])
    assert merged["policy"]["constraints"]["redaction_policy"]["allowed_audiences"] == ["archive"]


def test_akouo_controls_intersect_audio_media_statuses_order_independently():
    # Conflicting audio input/retention controls must intersect allowed_statuses deterministically
    # regardless of control order (never widened to include ephemeral_local).
    audio_controls = [
        {
            "control_id": "no-audio-input",
            "gate": "input",
            "target": "input.form",
            "operator": "deny_values",
            "values": ["audio"],
            "required": True,
        },
        {
            "control_id": "no-raw-retention",
            "gate": "retention",
            "target": "retention.target",
            "operator": "deny_values",
            "values": ["raw-audio", "transcript"],
            "required": True,
        },
    ]
    audio_fwd = listening_profile_to_auditum_policy(
        _akouo_controls_md("Audio", audio_controls),
        policy_id="covenant:audio-conflict",
    )
    audio_rev = listening_profile_to_auditum_policy(
        _akouo_controls_md("Audio", list(reversed(audio_controls))),
        policy_id="covenant:audio-conflict",
    )
    _assert_valid_auditum_policy(audio_fwd["policy"])
    assert audio_fwd["policy"]["constraints"]["media_policy"]["allowed_statuses"] == [
        "absent",
        "withheld",
    ]
    assert audio_fwd["policy"]["constraints"]["feature_policy"]["forbid_reconstructable_features"] is True
    assert audio_fwd["policy"]["constraints"] == audio_rev["policy"]["constraints"]

    # Extra media_policy.allowed_statuses override also narrows by intersection.
    audio_narrowed = listening_profile_to_auditum_policy(
        _akouo_controls_md("Audio", audio_controls),
        policy_id="covenant:audio-narrowed",
        constraints={"media_policy": {"allowed_statuses": ["absent", "ephemeral_local"]}},
    )
    _assert_valid_auditum_policy(audio_narrowed["policy"])
    assert audio_narrowed["policy"]["constraints"]["media_policy"]["allowed_statuses"] == ["absent"]


def test_route_decision_to_governance_layer_all_outcomes_and_agent_route():
    # Real v0.9 accountable listening example route decision.
    v09_example = json.loads(
        (REPO_ROOT / "examples" / "v0.9-accountable-listening-example.json").read_text(encoding="utf-8")
    )
    example_decision = v09_example["listening_output"]["route_decisions"][0]
    gov_example = route_decision_to_governance_layer(
        example_decision,
        parent_ids=[GENESIS_ID],
        mode_chain=["corpus-listening", "critical-political-listening"],
        policy_sha256="a" * 64,
        policy_layer_id=PRIOR_LAYER_ID,
        control_ids=["bounded-disclosure"],
        rules_applied=["no-untyped-prose"],
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_layer(gov_example)
    assert gov_example["schema"] == "auditum.layer/1"
    assert gov_example["kind"] == "governance"
    assert gov_example["subtype"] == "route_decision"
    assert gov_example["authority"] == "listener-1"
    assert gov_example["gate"] == "disclosure"
    assert gov_example["outcome"] == "withhold"
    assert gov_example["subject"] == example_decision["subject"]
    assert gov_example["reason"] == example_decision["reason"]
    assert gov_example["created_at"] == example_decision["decided_at"]
    assert gov_example["content_included"] is False
    assert gov_example["mode_chain"] == ["corpus-listening", "critical-political-listening"]
    assert gov_example["policy_sha256"] == "a" * 64
    assert gov_example["policy_layer_id"] == PRIOR_LAYER_ID
    assert gov_example["control_ids"] == ["bounded-disclosure"]
    assert gov_example["rules_applied"] == ["no-untyped-prose"]
    assert gov_example["note"] == example_decision["note"]
    assert gov_example["ext"][AKOUO_AUDITUM_PROFILE_ID]["decision_id"] == example_decision["id"]

    # Every canonical outcome maps cleanly.
    for outcome in ("proceed", "pause", "defer", "abstain", "refuse", "withhold", "forget", "do_not_act"):
        dec = deepcopy(example_decision)
        dec["id"] = f"decision:{outcome}"
        dec["outcome"] = outcome
        layer = route_decision_to_governance_layer(dec, parent_ids=[GENESIS_ID], schemas_dir=SCHEMAS_DIR)
        _assert_valid_auditum_layer(layer)
        assert layer["outcome"] == outcome
        assert layer["content_included"] is False

    # Passing a full akouo/agent-route/v0.1 result (including an abstained route!).
    second_route, _ = _second_report_route_and_report()
    abstained_route = deepcopy(second_route)
    abstained_route["decision"]["outcome"] = "abstain"
    abstained_route["decision"]["reason"] = "Requested measurement exceeds retained second-report evidence."
    abstained_route["decision"]["decided_at"] = T1
    gov_route = route_decision_to_governance_layer(
        abstained_route,
        parent_ids=[PRIOR_LAYER_ID],
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_layer(gov_route)
    assert gov_route["outcome"] == "abstain"
    assert gov_route["mode_chain"] == abstained_route["mode_chain"]
    assert gov_route["claim_permissions"]["heard_allowed"] is False
    assert gov_route["ext"][AKOUO_AUDITUM_PROFILE_ID]["route_contract"] == "akouo/agent-route/v0.1"
    assert gov_route["ext"][AKOUO_AUDITUM_PROFILE_ID]["profile"] == "second_report"

    # Fail-closed rejections.
    with pytest.raises(ValueError, match="parent_ids"):
        route_decision_to_governance_layer(example_decision, parent_ids=[])
    with pytest.raises(ValueError, match="mode_chain"):
        route_decision_to_governance_layer(
            example_decision,
            parent_ids=[GENESIS_ID],
            mode_chain=["not-a-listening-mode"],
        )
    bad_dec = deepcopy(example_decision)
    bad_dec["outcome"] = "silently_ignore"
    with pytest.raises(ValueError, match="decision"):
        route_decision_to_governance_layer(bad_dec, parent_ids=[GENESIS_ID])


def test_ensemble_to_acoulogy_extension_plural_and_ear_swarm():
    layer_a = "sha256:" + "a" * 64
    layer_b = "sha256:" + "b" * 64
    layer_c = "sha256:" + "c" * 64

    plural = {
        "id": "ensemble:plural-01",
        "kind": "plural_listening",
        "participant_ids": ["agent:signal", "agent:ecological"],
        "listening_pass_ids": ["pass:signal-1", "pass:eco-1"],
        "influence_edges": [],
        "permissions_preserved": True,
        "disagreements_preserved": True,
        "dissolution_rule": "Dissolve after independent comparative archive pass.",
    }
    plural_ext = ensemble_to_acoulogy_extension(
        plural,
        pass_layer_ids={"pass:signal-1": layer_a, "pass:eco-1": layer_b},
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_acoulogy(plural_ext)
    assert plural_ext["schema"] == "auditum.acoulogy/1"
    assert plural_ext["ensemble"]["kind"] == "plural_listening"
    assert plural_ext["ensemble"]["participant_layer_ids"] == [layer_a, layer_b]
    assert "influence_edges" not in plural_ext["ensemble"]
    assert plural_ext["ensemble"]["permissions_preserved"] is True
    assert plural_ext["ensemble"]["disagreements_preserved"] is True

    swarm = {
        "id": "ensemble:swarm-01",
        "kind": "ear_swarm",
        "participant_ids": ["agent:signal", "agent:acoulogy", "agent:critical"],
        "listening_pass_ids": ["pass:signal-1", "pass:acoulogy-2", "pass:critical-3"],
        "influence_edges": [
            {
                "from_pass_id": "pass:signal-1",
                "to_pass_id": "pass:acoulogy-2",
                "effect": "Calibrated spectral aperture above 2 kHz before morphological reading.",
            },
            {
                "from_pass_id": "pass:acoulogy-2",
                "to_pass_id": "pass:critical-3",
                "effect": "Critiqued causal overreach in acousmatic source reading.",
            },
        ],
        "permissions_preserved": True,
        "disagreements_preserved": True,
        "dissolution_rule": "Dissolve after third corrective pass completes.",
    }
    swarm_ext = ensemble_to_acoulogy_extension(
        swarm,
        pass_layer_ids={
            "pass:signal-1": layer_a,
            "pass:acoulogy-2": layer_b,
            "pass:critical-3": layer_c,
        },
        clocks=[{"clock_id": "clk-pcm", "domain": "media_sample", "rate_hz": 48000}],
        apertures=[
            {
                "aperture_id": "ap-band",
                "kind": "frequency_band",
                "range_hz": [20, 8000],
                "blind_spots": ["above 8 kHz"],
            }
        ],
        mediations={
            "transduction": "condenser capsule",
            "encoding_compression": "16-bit PCM WAV",
            "segmentation_windowing": "250 ms analysis window",
            "representation_projection": "scalar spectral features",
            "interface_playback": "none (headless DSP)",
            "institutional_governance": "AKOÚŌ covenant boundary",
        },
        risks={
            "causal_overreach": {"level": "medium", "note": "acousmatic clip"},
            "vococentrism": {"level": "low"},
            "anthropocentrism": {"level": "low"},
            "false_consensus": {"level": "low"},
            "reidentification_privacy": {"level": "low"},
            "machinic_hallucination": {"level": "medium"},
        },
        morphology={"mass": "complex", "dynamic_profile": "sustained", "grain": "fine"},
        figurative={"present": False},
        ergo_auditory={"feedback_loop": False},
        cross_scale_relations=[{"from_scale": "micro", "to_scale": "event", "relation": "aggregates_into"}],
        human_projections=[
            {
                "kind": "spectrogram_tile",
                "transform_description": "Log-frequency magnitude plot for human review.",
                "losses": ["phase discarded"],
            }
        ],
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_acoulogy(swarm_ext)
    assert swarm_ext["ensemble"]["kind"] == "ear_swarm"
    assert swarm_ext["ensemble"]["participant_layer_ids"] == [layer_a, layer_b, layer_c]
    edges = swarm_ext["ensemble"]["influence_edges"]
    assert len(edges) == 2
    assert edges[0]["from_layer_id"] == layer_a
    assert edges[0]["to_layer_id"] == layer_b
    assert edges[0]["relation"] == "calibrated_by"
    assert edges[1]["from_layer_id"] == layer_b
    assert edges[1]["to_layer_id"] == layer_c
    assert edges[1]["relation"] == "critiqued_by"
    assert swarm_ext["human_projections"][0]["not_direct_human_hearing"] is True

    # Fail-closed rejections.
    bad_swarm = deepcopy(swarm)
    bad_swarm["influence_edges"] = []
    with pytest.raises(ValueError, match="ensemble"):
        ensemble_to_acoulogy_extension(
            bad_swarm,
            pass_layer_ids={"pass:signal-1": layer_a, "pass:acoulogy-2": layer_b, "pass:critical-3": layer_c},
            schemas_dir=SCHEMAS_DIR,
        )
    with pytest.raises(ValueError, match="missing layer mapping"):
        ensemble_to_acoulogy_extension(
            plural,
            pass_layer_ids={"pass:signal-1": layer_a},
            schemas_dir=SCHEMAS_DIR,
        )
    with pytest.raises(ValueError, match="alias"):
        ensemble_to_acoulogy_extension(
            plural,
            pass_layer_ids={"pass:signal-1": layer_a, "pass:eco-1": layer_a},
            schemas_dir=SCHEMAS_DIR,
        )
    self_edge = deepcopy(swarm)
    self_edge["influence_edges"] = [
        {"from_pass_id": "pass:signal-1", "to_pass_id": "pass:signal-1", "effect": "loop"}
    ]
    with pytest.raises(ValueError, match="self-referencing"):
        ensemble_to_acoulogy_extension(
            self_edge,
            pass_layer_ids={"pass:signal-1": layer_a, "pass:acoulogy-2": layer_b, "pass:critical-3": layer_c},
            schemas_dir=SCHEMAS_DIR,
        )
    with pytest.raises(ValueError, match="range_hz"):
        ensemble_to_acoulogy_extension(
            plural,
            pass_layer_ids={"pass:signal-1": layer_a, "pass:eco-1": layer_b},
            apertures=[{"kind": "frequency_band", "range_hz": [8000, 20]}],
            schemas_dir=SCHEMAS_DIR,
        )


def test_all_draft3_bridge_functions_standalone_without_auditum():
    covenant_profile = json.loads(
        (REPO_ROOT / "presets" / "listening-md" / "covenant" / "profile.json").read_text(encoding="utf-8")
    )
    covenant_md = (REPO_ROOT / "presets" / "listening-md" / "covenant" / "LISTENING.md").read_bytes()
    v09_example = json.loads(
        (REPO_ROOT / "examples" / "v0.9-accountable-listening-example.json").read_text(encoding="utf-8")
    )
    decision = v09_example["listening_output"]["route_decisions"][0]
    swarm = {
        "id": "ensemble:standalone-swarm",
        "kind": "ear_swarm",
        "participant_ids": ["agent:a", "agent:b"],
        "listening_pass_ids": ["pass:a", "pass:b"],
        "influence_edges": [
            {"from_pass_id": "pass:a", "to_pass_id": "pass:b", "effect": "Routed to corrective ear."}
        ],
        "permissions_preserved": True,
        "disagreements_preserved": True,
        "dissolution_rule": "Dissolve after single pass.",
    }
    report = _example_report()

    with patch.dict(
        sys.modules,
        {
            "auditum": None,
            "auditum.schema": None,
            "auditum.errors": None,
            "auditum.manifest": None,
            "auditum.policy": None,
            "auditum.jcs": None,
        },
    ):
        frame = listening_mode_to_mode_frame("sovereign-listening", role="governance")
        compiled_prof = listening_profile_to_auditum_policy(covenant_profile, schemas_dir=SCHEMAS_DIR)
        compiled_md = listening_profile_to_auditum_policy(covenant_md, schemas_dir=SCHEMAS_DIR)
        gov_layer = route_decision_to_governance_layer(
            decision,
            parent_ids=[GENESIS_ID],
            policy_sha256=compiled_prof["source_document_sha256"],
            schemas_dir=SCHEMAS_DIR,
        )
        acoulogy = ensemble_to_acoulogy_extension(
            swarm,
            pass_layer_ids={"pass:a": GENESIS_ID, "pass:b": PRIOR_LAYER_ID},
            schemas_dir=SCHEMAS_DIR,
        )
        obs = agent_report_to_observation_layer(
            report,
            parent_ids=[PRIOR_LAYER_ID],
            created_at=T1,
            listening_mode="sovereign-listening",
            mode_frame=frame,
            listening_profile=covenant_profile,
            policy_layer_ids=[GENESIS_ID],
            must_include_undetermined=True,
            acoulogy_ext=acoulogy,
            schemas_dir=SCHEMAS_DIR,
        )
        summary = observation_layer_to_akouo_summary(obs)

    assert compiled_prof["policy"]["schema"] == "auditum.policy/1"
    assert compiled_md["source_document_sha256"] == compiled_prof["source_document_sha256"]
    assert gov_layer["subtype"] == "route_decision"
    assert acoulogy["ensemble"]["influence_edges"][0]["relation"] == "routed_to"
    assert obs["mode_frame"]["family"] == "critical_evidentiary_sovereign"
    assert obs["ext"][AUDITUM_ACOULOGY_PROFILE_ID] == acoulogy
    assert summary["acoulogical_family"] == "critical_evidentiary_sovereign"
    assert "undetermined_limits" in summary["tier_categories"].values()


def test_end_to_end_draft3_all_seven_schemas_and_policy_verify(tmp_path: Path):
    covenant_profile = json.loads(
        (REPO_ROOT / "presets" / "listening-md" / "covenant" / "profile.json").read_text(encoding="utf-8")
    )
    compiled_policy = listening_profile_to_auditum_policy(covenant_profile, schemas_dir=SCHEMAS_DIR)
    policy_doc = compiled_policy["policy"]
    _assert_valid_auditum_policy(policy_doc)

    auditum_mod = _load_auditum_module()
    if auditum_mod is None:
        # Isolated environment without optional auditum-py: verify standalone outputs.
        assert compiled_policy["source_document_sha256"] == covenant_profile["document_sha256"]
        assert policy_doc["constraints"]["redaction_policy"]["denied_audiences"] == ["public"]
        return

    assert auditum_mod.__version__ == "0.3.0"

    # Confirm all 7 v1.0-draft3 schemas are present and loadable.
    all_seven = ("manifest", "layer", "signature", "disclosure", "collection", "policy", "acoulogy")
    for schema_name in all_seven:
        assert _load_auditum_schema_validator(schema_name) is not None, f"Missing {schema_name}.schema.json"

    wav = _make_wav(tmp_path / "draft3-tone.wav")
    bundle_dir = tmp_path / "akouo-draft3.auditum.d"
    _, _, genesis_id = auditum_mod.init_bundle(
        bundle_dir,
        subject="AKOÚŌ v0.14.0 / Auditum v1.0-draft3 full conformance encounter",
        media_files=[("m0", wav, "wav", "audio/wav")],
        profiles=["auditum.governance/1", AKOUO_AUDITUM_PROFILE_ID, AUDITUM_ACOULOGY_PROFILE_ID],
        created_at=T0,
    )

    # 1. Governance policy_ref layer + Mode B self-contained policy_constraints disclosure (private audience).
    policy_disclosure = {
        "schema": "auditum.disclosure/1",
        "audience": "private_research",
        "category": "policy_constraints",
        "payload": policy_doc,
        "created_at": T0,
    }
    _assert_valid_auditum_schema("disclosure", policy_disclosure)

    policy_layer = {
        "schema": "auditum.layer/1",
        "kind": "governance",
        "subtype": "policy_ref",
        "parent_ids": [genesis_id],
        "created_at": T0,
        "authority": "steward:akouo-test",
        "policy_id": compiled_policy["policy_id"],
        "policy_sha256": compiled_policy["source_document_sha256"],
        "policy_profile_sha256": compiled_policy["policy_profile_sha256"],
        "policy_grammar": policy_doc["source_grammar"],
        "commitment_count": len(policy_doc["commitment_spans"]),
        "content_included": False,
    }
    _assert_valid_auditum_layer(policy_layer)
    signing_priv = None
    if auditum_mod.has_crypto():
        signing_priv, _ = auditum_mod.generate_ed25519_keypair()

    policy_lid, _ = auditum_mod.append_layer(
        bundle_dir,
        policy_layer,
        parent_ids=[genesis_id],
        created_at=T0,
        disclosures=[policy_disclosure],
        signing_private_key=signing_priv,
        signer_label="steward:akouo-test" if signing_priv is not None else None,
        signature_purpose="governance" if signing_priv is not None else None,
    )

    # 2. First-order observation layer referencing ancestor policy_lid + covenant orientation_sha256.
    first_report = _example_report()
    first_report["listener_id"] = "agent:signal-inspector"
    first_report["features"][0]["claim"]["time_range"] = {"start_s": 0.0, "end_s": 0.25}
    obs1 = agent_report_to_observation_layer(
        first_report,
        parent_ids=[policy_lid],
        created_at=T0,
        listening_mode="signal-inspection-listening",
        media_ref="m0",
        time_basis="media_offset_ms",
        listening_profile=covenant_profile,
        policy_layer_ids=[policy_lid],
        must_include_undetermined=True,
        context_policy="independent",
        apparatus={
            "provider_id": "local",
            "model_id": "fixture/signal-inspector",
            "substrate": "dsp_deterministic",
            "known_blind_spots": ["below 20 Hz infrasound"],
        },
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_layer(obs1)
    obs1_id, _ = auditum_mod.append_layer(bundle_dir, obs1, parent_ids=[policy_lid], created_at=T0)

    # 3. Core governance route_decision layer (coded silence: withhold public disclosure).
    v09_example = json.loads(
        (REPO_ROOT / "examples" / "v0.9-accountable-listening-example.json").read_text(encoding="utf-8")
    )
    rd_layer = route_decision_to_governance_layer(
        v09_example["listening_output"]["route_decisions"][0],
        parent_ids=[obs1_id],
        created_at=T1,
        mode_chain=["signal-inspection-listening", "sovereign-listening"],
        policy_sha256=compiled_policy["source_document_sha256"],
        policy_layer_id=policy_lid,
        control_ids=["bounded-disclosure"],
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_layer(rd_layer)
    rd_id, _ = auditum_mod.append_layer(bundle_dir, rd_layer, parent_ids=[obs1_id], created_at=T1)

    # 4. Second-order observation layer informed by obs1_id (forming a causal DAG chain obs1 -> rd -> obs2).
    second_route, second_report = _second_report_route_and_report()
    obs2 = agent_report_to_observation_layer(
        second_report,
        parent_ids=[rd_id],
        created_at=T1,
        listening_mode="memory-lineage-listening",
        route=second_route,
        listening_profile=covenant_profile,
        policy_layer_ids=[policy_lid],
        context_policy="informed",
        context_layer_ids=[obs1_id],
        report_of_layer_ids=[obs1_id],
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_layer(obs2)
    obs2_id, _ = auditum_mod.append_layer(bundle_dir, obs2, parent_ids=[rd_id], created_at=T1)

    # 5. Synthesis observation carrying Tier 2 auditum.acoulogy/1 ear_swarm with verified causal edge obs1 -> obs2.
    ear_swarm = {
        "id": "ensemble:draft3-swarm",
        "kind": "ear_swarm",
        "participant_ids": [first_report["listener_id"], second_report["listener_id"]],
        "listening_pass_ids": [first_report["listening_pass_id"], second_report["listening_pass_id"]],
        "influence_edges": [
            {
                "from_pass_id": first_report["listening_pass_id"],
                "to_pass_id": second_report["listening_pass_id"],
                "effect": "Informed second-order lineage reading after signal inspection.",
            }
        ],
        "permissions_preserved": True,
        "disagreements_preserved": True,
        "dissolution_rule": "Dissolve after archival synthesis completes.",
    }
    acoulogy_ext = ensemble_to_acoulogy_extension(
        ear_swarm,
        pass_layer_ids={
            first_report["listening_pass_id"]: obs1_id,
            second_report["listening_pass_id"]: obs2_id,
        },
        clocks=[{"clock_id": "clk-wav", "domain": "media_sample", "rate_hz": 16000}],
        human_projections=[
            {
                "kind": "textual_gloss",
                "transform_description": "Structured text summary over signal and lineage observations.",
            }
        ],
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_acoulogy(acoulogy_ext)

    synth_report = deepcopy(second_report)
    synth_report["report_id"] = "report:draft3-swarm-synth"
    synth_report["listening_pass_id"] = "pass:draft3-swarm-synth"
    for feat in synth_report["features"]:
        feat["claim"]["listening_pass_id"] = synth_report["listening_pass_id"]
    obs3 = agent_report_to_observation_layer(
        synth_report,
        parent_ids=[obs2_id],
        created_at=T2,
        listening_mode="acoulogical-object-listening",
        mode_role="comparative",
        listening_profile=covenant_profile,
        policy_layer_ids=[policy_lid],
        context_policy="informed",
        context_layer_ids=[obs1_id, obs2_id],
        report_of_layer_ids=[obs1_id, obs2_id],
        listener_type="ensemble",
        must_include_undetermined=True,
        acoulogy_ext=acoulogy_ext,
        schemas_dir=SCHEMAS_DIR,
    )
    _assert_valid_auditum_layer(obs3)
    obs3_id, _ = auditum_mod.append_layer(bundle_dir, obs3, parent_ids=[obs2_id], created_at=T2)

    # Pack and verify live with Mode A external policy + Mode B embedded disclosure!
    archive_path = tmp_path / "akouo-draft3.auditum"
    auditum_mod.pack(bundle_dir, archive_path)
    verification = auditum_mod.verify(archive_path, policies=[compiled_policy])
    assert verification.ok, verification.errors
    assert verification.layer_count == 6
    assert verification.policy_conformance is not None
    assert verification.policy_conformance["status"] == "conformant"
    assert AKOUO_AUDITUM_PROFILE_ID in verification.manifest["profiles"]
    assert AUDITUM_ACOULOGY_PROFILE_ID in verification.manifest["profiles"]
    assert "auditum.governance/1" in verification.manifest["profiles"]

    # Mode B verification without external policies arg also passes automatically!
    mode_b_ver = auditum_mod.verify(archive_path)
    assert mode_b_ver.ok, mode_b_ver.errors
    assert mode_b_ver.policy_conformance is not None
    assert mode_b_ver.policy_conformance["status"] == "conformant"

    # Validate unpacked manifest, signatures (if crypto), disclosures, and a collection manifest against all 7 schemas.
    _assert_valid_auditum_schema("manifest", verification.manifest)
    unpacked = tmp_path / "unpacked-draft3.auditum.d"
    auditum_mod.unpack(archive_path, unpacked)
    for sig_file in (unpacked / "signatures").glob("*.sig.json") if (unpacked / "signatures").is_dir() else []:
        _assert_valid_auditum_schema("signature", json.loads(sig_file.read_text(encoding="utf-8")))

    collection_doc = {
        "schema": "auditum.collection/1",
        "collection_id": "col:akouo-draft3-test",
        "collection_kind": "corpus",
        "title": "AKOÚŌ v0.14.0 draft3 conformance collection",
        "created_at": T2,
        "orientation_sha256": compiled_policy["source_document_sha256"],
        "policy_ref": {
            "policy_id": compiled_policy["policy_id"],
            "policy_sha256": compiled_policy["source_document_sha256"],
            "policy_profile_sha256": compiled_policy["policy_profile_sha256"],
            "content_included": False,
        },
        "members": [
            {
                "genesis_id": genesis_id,
                "status": "present",
                "head_ids": [obs3_id],
            }
        ],
    }
    _assert_valid_auditum_schema("collection", collection_doc)
    auditum_mod.validate_collection(collection_doc)

    # Negative live test 1: Covenant policy rejects a disclosure targeting denied audience "public"!
    bad_pol_dir = tmp_path / "bad-public-disclosure.auditum.d"
    _, _, bad_gid = auditum_mod.init_bundle(
        bad_pol_dir,
        subject="Violates bounded-disclosure covenant",
        projection="full",
        profiles=["auditum.governance/1"],
        created_at=T0,
    )
    auditum_mod.append_layer(
        bad_pol_dir,
        {
            "schema": "auditum.layer/1",
            "kind": "governance",
            "subtype": "policy_ref",
            "parent_ids": [bad_gid],
            "created_at": T0,
            "authority": "steward:akouo-test",
            "policy_id": compiled_policy["policy_id"],
            "policy_sha256": compiled_policy["source_document_sha256"],
            "policy_profile_sha256": compiled_policy["policy_profile_sha256"],
            "content_included": False,
        },
        parent_ids=[bad_gid],
        created_at=T0,
        disclosures=[
            {
                "schema": "auditum.disclosure/1",
                "audience": "public",
                "category": "private_note",
                "payload": {"note": "Disallowed under bounded-disclosure"},
            }
        ],
    )
    bad_ver = auditum_mod.verify(bad_pol_dir, policies=[compiled_policy])
    assert bad_ver.ok is False
    assert any(err.code == auditum_mod.AUDITUM_E_POLICY_VIOLATION for err in bad_ver.errors)

    # Negative live test 2: Reversed ear_swarm causal edge (obs2 -> obs1) is rejected by auditum DAG check!
    reversed_swarm = deepcopy(ear_swarm)
    reversed_swarm["influence_edges"] = [
        {
            "from_pass_id": second_report["listening_pass_id"],
            "to_pass_id": first_report["listening_pass_id"],
            "effect": "Reversed acausal edge should be rejected.",
        }
    ]
    reversed_ext = ensemble_to_acoulogy_extension(
        reversed_swarm,
        pass_layer_ids={
            first_report["listening_pass_id"]: obs1_id,
            second_report["listening_pass_id"]: obs2_id,
        },
        schemas_dir=SCHEMAS_DIR,
    )
    bad_obs = agent_report_to_observation_layer(
        synth_report,
        parent_ids=[obs3_id],
        created_at=T2,
        listening_mode="acoulogical-object-listening",
        report_of_layer_ids=[obs1_id, obs2_id],
        acoulogy_ext=reversed_ext,
        schemas_dir=SCHEMAS_DIR,
    )
    with pytest.raises(auditum_mod.AuditumError) as exc_rev:
        auditum_mod.append_layer(bundle_dir, bad_obs, parent_ids=[obs3_id], created_at=T2)
    assert exc_rev.value.code == auditum_mod.AUDITUM_E_INVALID_LAYER
