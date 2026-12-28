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
    AKOUO_AUDITUM_PROFILE_ID,
    agent_report_to_observation_layer,
    list_listening_modes,
    listening_profile_orientation,
    observation_layer_to_akouo_summary,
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


def _load_auditum_layer_validator() -> Draft202012Validator | None:
    candidates: list[Path] = []
    env_schema = os.environ.get("AUDITUM_LAYER_SCHEMA")
    if env_schema:
        candidates.append(Path(env_schema))
    candidates.append(REPO_ROOT.parent / "auditum-record" / "schemas" / "v1" / "layer.schema.json")
    for candidate in candidates:
        if candidate.is_file():
            schema = json.loads(candidate.read_text(encoding="utf-8"))
            return Draft202012Validator(schema)
    auditum_mod = _load_auditum_module()
    if auditum_mod is not None:
        schemas_mod = importlib.import_module("auditum._schemas")
        return Draft202012Validator(schemas_mod.SCHEMAS["layer"])
    return None


def _assert_valid_auditum_layer(layer: dict) -> None:
    validator = _load_auditum_layer_validator()
    if validator is not None:
        errors = [
            f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}"
            for err in validator.iter_errors(layer)
        ]
        assert errors == [], f"layer.schema.json rejected layer: {errors}"
    auditum_mod = _load_auditum_module()
    if auditum_mod is not None:
        schema_mod = importlib.import_module("auditum.schema")
        schema_mod.validate(layer, "layer", auditum_mod.AUDITUM_E_INVALID_LAYER)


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
    assert AKOUO_AUDITUM_PROFILE_ID == "org.sonicfieldlabs.akouo/1"
    for name in (
        "AKOUO_AUDITUM_PROFILE_ID",
        "list_listening_modes",
        "listening_profile_orientation",
        "agent_report_to_observation_layer",
        "observation_layer_to_akouo_summary",
    ):
        assert name in akouo_contract.__all__
        assert hasattr(akouo_contract, name)

    modes = list_listening_modes()
    assert len(modes) == 17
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
    }
    assert "must_include_undetermined" not in layer["claim_permissions"]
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
