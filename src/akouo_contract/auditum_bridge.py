"""Bridge between AKOÚŌ structured listening contracts and Auditum Record v1 (v1.0-draft3).

Translates validated AKOÚŌ contracts offline into schema-valid ``auditum/1``
``v1.0-draft3`` (``0.3.0``) objects:

- ``agent_report_to_observation_layer()`` -> ``auditum.layer/1`` ``observation``
  with ``org.sonicfieldlabs.akouo/1`` extension, structured ``mode_frame``
  across the 5 vendor-neutral Acoulogical Families, ``sonic_register``,
  ``auditory_scales``, ``evidence_level``, and categorized ``tiers[]``
  (including ``undetermined_limits`` when ``must_include_undetermined`` is active).
- ``listening_profile_to_auditum_policy()`` -> ``auditum.policy/1`` compiled
  deterministically from an ``akouo/listening-profile/v1`` profile or raw
  ``LISTENING.md`` without ever inlining personal prose, plus RFC 8785 JCS
  ``policy_profile_sha256``.
- ``route_decision_to_governance_layer()`` -> ``auditum.layer/1`` ``governance``
  (``subtype: "route_decision"``) for accountable coded silence and routing gates.
- ``ensemble_to_acoulogy_extension()`` -> ``auditum.acoulogy/1`` Tier 2 payload
  preserving ``plural_listening`` vs. ``ear_swarm`` causal ``influence_edges``.

This module validates AKOÚŌ inputs offline against bundled schemas and keeps
``auditum`` optional at runtime. It performs no model execution and never
inlines raw ``LISTENING.md`` prose.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from . import CONTRACT, load_manifest
from .agent_report import agent_report_errors
from .agent_routes import agent_route_report_errors
from .listening_profiles import (
    DEFAULT_CONTEXT_BYTES,
    GRAMMAR as AKOUO_LISTENING_CONTROLS_GRAMMAR,
    MAX_DOCUMENT_BYTES,
    _control_shape,
)
from .validation import contract_errors, nonfinite

AKOUO_AUDITUM_PROFILE_ID = "org.sonicfieldlabs.akouo/1"
AUDITUM_LAYER_SCHEMA = "auditum.layer/1"
AUDITUM_POLICY_SCHEMA = "auditum.policy/1"
AUDITUM_ACOULOGY_SCHEMA = "auditum.acoulogy/1"
AUDITUM_ACOULOGY_PROFILE_ID = "auditum.acoulogy/1"

ACOULOGICAL_FAMILIES: tuple[str, ...] = (
    "perceptual_morphological",
    "signal_material_machine",
    "semantic_vocal_symbolic",
    "ecological_mediated_lineage",
    "critical_evidentiary_sovereign",
)

MODE_TO_ACOULOGICAL_FAMILY: dict[str, str] = {
    # perceptual_morphological (4)
    "acoulogical-object-listening": "perceptual_morphological",
    "musical-aesthetic-listening": "perceptual_morphological",
    "embodied-affective-listening": "perceptual_morphological",
    "audiovisual-scenic-listening": "perceptual_morphological",
    # signal_material_machine (3)
    "signal-inspection-listening": "signal_material_machine",
    "material-event-listening": "signal_material_machine",
    "agent-native-listening": "signal_material_machine",
    # semantic_vocal_symbolic (2)
    "voice-speech-listening": "semantic_vocal_symbolic",
    "symbolic-fictional-listening": "semantic_vocal_symbolic",
    # ecological_mediated_lineage (3)
    "ecological-posthuman-listening": "ecological_mediated_lineage",
    "transductive-media-listening": "ecological_mediated_lineage",
    "memory-lineage-listening": "ecological_mediated_lineage",
    # critical_evidentiary_sovereign (5)
    "forensic-archival-listening": "critical_evidentiary_sovereign",
    "critical-political-listening": "critical_evidentiary_sovereign",
    "accessibility-normative-listening": "critical_evidentiary_sovereign",
    "corpus-listening": "critical_evidentiary_sovereign",
    "sovereign-listening": "critical_evidentiary_sovereign",
}

CANONICAL_TIER_CATEGORIES: tuple[str, ...] = (
    "signal_measurement",
    "spectral_morphology",
    "temporal_rhythm",
    "pitch_harmony",
    "source_causality",
    "voice_speech",
    "spatial_field",
    "affect_embodiment",
    "mediation_apparatus",
    "ecology_context",
    "semantic_symbolic",
    "aesthetic_evaluation",
    "memory_lineage",
    "governance_absence",
    "undetermined_limits",
    "other",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_PROFILE_ID_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+/[0-9]+(?:\.[0-9]+)?$"
)
_AUDIENCE_RE = re.compile(r"^(?!\*$)\S(?:[\s\S]*\S)?$")
_REVISION_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,127}$")
_REVISION_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_DRIVE_LETTER_SEGMENT_RE = re.compile(r"(?:^|[^A-Za-z0-9])[A-Za-z]:")
_DISALLOWED_URI_SCHEMES = frozenset({
    "about",
    "az",
    "blob",
    "chrome",
    "content",
    "data",
    "file",
    "ftp",
    "ftps",
    "git",
    "gopher",
    "gs",
    "http",
    "https",
    "ipfs",
    "ipns",
    "javascript",
    "ldap",
    "ldaps",
    "magnet",
    "mailto",
    "nfs",
    "rsync",
    "s3",
    "scp",
    "sftp",
    "smb",
    "ssh",
    "svn",
    "tel",
    "telnet",
    "view-source",
    "ws",
    "wss",
})
_UNSAFE_HOST_RE = re.compile(
    r"(?:^|[:._-])(?:localhost|localdomain|internal|lan|home\.arpa)(?:$|[:._-])|"
    r"(?:^|[^0-9])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:$|[^0-9])",
    re.IGNORECASE,
)
_SCHEME_HOSTNAME_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9._-]*:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$"
)
_MEDIA_REF_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_RFC3339_UTC_RE = re.compile(
    r"^(?!0000)[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,9})?Z$"
)
_POLICY_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")

_MAX_SAFE_INT = 9007199254740991
_VALID_TIME_BASES = frozenset({"media_offset_ms", "media_sample", "utc_iso", "unanchored"})
_VALID_LISTENER_TYPES = frozenset({"human", "model", "sensor", "ensemble"})
_VALID_CONTEXT_POLICIES = frozenset({"independent", "informed"})
_VALID_REPRESENTATION_FORMS = frozenset({
    "waveform",
    "spectrogram",
    "mel_spectrogram",
    "transcript",
    "features",
    "symbolic",
    "other",
})
_VALID_BINDING_BASES = frozenset({"verified", "unknown"})
_VALID_TELEMETRY_STATUSES = frozenset({"complete", "abstained", "failed", "cancelled"})
_ABSENT_VALUE_STATUSES = frozenset({"unknown", "withheld", "unavailable", "not_applicable"})
_CLAIM_PERMISSION_KEYS = (
    "heard_allowed",
    "measured_allowed",
    "inferred_allowed",
    "interpreted_allowed",
    "speculative_allowed",
)
_ALL_CLAIM_PERMISSION_KEYS = (*_CLAIM_PERMISSION_KEYS, "must_include_undetermined")
_VALID_MODE_FRAME_ROLES = frozenset({
    "solo",
    "primary",
    "secondary",
    "corrective",
    "comparative",
    "archival",
    "governance",
    "other",
})
_VALID_CAUSAL_SITUATIONS = frozenset({
    "visualized_identified",
    "acousmatic_contextual",
    "acousmatic_unidentified",
    "causal_vagueness",
})
_VALID_SONIC_REGISTERS = frozenset({
    "acoustic_direct",
    "electroacoustic_mediated",
    "acousmatic",
    "machine_signal",
    "symbolic_inscribed",
    "hybrid",
    "other",
})
_VALID_AUDITORY_SCALES = frozenset({
    "micro",
    "event",
    "phrase",
    "soundscape",
    "long_duration",
    "multi_scale",
    "other",
})
_VALID_CLOCK_DOMAINS = frozenset({
    "utc_wall",
    "media_sample",
    "audio_buffer",
    "musical_beat",
    "ecological_cycle",
    "session_relative",
    "unanchored",
    "other",
})
_VALID_ACOULOGY_CLOCK_DOMAINS = frozenset({
    "utc_wall",
    "media_sample",
    "audio_buffer",
    "musical_beat",
    "ecological_cycle",
    "session_relative",
    "other",
})
_VALID_EVIDENCE_LEVELS = frozenset({
    "direct_perceptual",
    "instrument_measured",
    "model_inferred",
    "second_order_report",
    "contested",
    "undetermined",
})
_VALID_APPARATUS_SUBSTRATES = frozenset({
    "human_cochlear",
    "human_embodied",
    "dsp_deterministic",
    "neural_audio_model",
    "multimodal_llm",
    "hardware_sensor",
    "hybrid_ensemble",
    "other",
})
_VALID_TIER_CATEGORIES = frozenset(CANONICAL_TIER_CATEGORIES)
_VALID_ROUTE_OUTCOMES = frozenset({
    "proceed",
    "pause",
    "defer",
    "abstain",
    "refuse",
    "withhold",
    "forget",
    "do_not_act",
})
_VALID_CODED_SILENCE_OUTCOMES = _VALID_ROUTE_OUTCOMES - {"proceed"}
_VALID_INFLUENCE_RELATIONS = frozenset({
    "informed_by",
    "critiqued_by",
    "calibrated_by",
    "re_listened_by",
    "routed_to",
    "other",
})
_VALID_FORBIDDEN_EXTRACTIONS = frozenset({
    "speech_transcript",
    "speaker_identity",
    "speaker_biometrics",
    "affect",
    "song_identity",
    "exact_location",
    "raw_events",
    "spectral_detail",
    "untyped_prose",
    "inline_audio",
})
_VALID_MEDIA_STATUSES = frozenset({
    "embedded",
    "external",
    "ephemeral_local",
    "withheld",
    "absent",
})
_VALID_REID_RISKS = frozenset({"low", "medium", "high", "unknown"})
_VALID_DISCLOSURE_CATEGORIES = frozenset({
    "location",
    "identity",
    "private_note",
    "policy_prose",
    "ungranted_summary",
    "biometric",
    "transcript",
    "policy_constraints",
    "other",
})
_VALID_PROJECTIONS = frozenset({"full", "thin", "redacted", "absent"})
_VALID_POLICY_CONSTRAINT_KEYS = frozenset({
    "listening_modes",
    "claim_permissions",
    "forbidden_extractions",
    "denied_tier_names",
    "media_policy",
    "feature_policy",
    "redaction_policy",
    "opacity_and_silence",
    "custody_policy",
})
_VALID_ACOULOGY_TOP_KEYS = frozenset({
    "schema",
    "clocks",
    "apertures",
    "mediations",
    "risks",
    "alternative_readings",
    "morphology",
    "figurative",
    "ergo_auditory",
    "ensemble",
    "cross_scale_relations",
    "human_projections",
})
_VALID_APERTURE_KINDS = frozenset({
    "frequency_band",
    "temporal_window",
    "spatial_sector",
    "dynamic_range",
    "symbolic_filter",
    "other",
})
_VALID_MEDIATION_AXES = frozenset({
    "transduction",
    "encoding_compression",
    "segmentation_windowing",
    "representation_projection",
    "interface_playback",
    "institutional_governance",
})
_VALID_RISK_AXES = frozenset({
    "causal_overreach",
    "vococentrism",
    "anthropocentrism",
    "false_consensus",
    "reidentification_privacy",
    "machinic_hallucination",
})
_VALID_RISK_LEVELS = frozenset({"none", "low", "medium", "high", "unknown"})
_VALID_READING_BASES = frozenset({
    "observed",
    "measured",
    "inferred",
    "interpreted",
    "speculative",
    "uncertain",
    "undetermined",
})
_VALID_MORPHOLOGY_MASSES = frozenset({
    "tonic",
    "complex",
    "variable",
    "nodal",
    "noise",
    "hybrid",
    "undetermined",
})
_VALID_HUMAN_PROJECTION_KINDS = frozenset({
    "audification",
    "sonification",
    "spectrogram_tile",
    "waveform_plot",
    "spatial_map",
    "textual_gloss",
    "other",
})

_APPARATUS_STRING_LIMITS = {
    "name": (0, 256),
    "version": (0, 128),
    "provider_id": (1, 128),
    "model_id": (1, 256),
    "requested_model_id": (1, 256),
    "deployment_id": (1, 128),
    "revision": (1, 128),
    "runtime_backend": (1, 64),
    "notes": (0, 2048),
}
_APPARATUS_SHA256_KEYS = frozenset({"weights_sha256", "input_sha256", "prompt_sha256"})
_APPARATUS_ALLOWED_KEYS = (
    frozenset(_APPARATUS_STRING_LIMITS)
    | _APPARATUS_SHA256_KEYS
    | {"aperture_hz", "substrate", "known_blind_spots"}
)
_INPUT_RENDITION_ALLOWED_KEYS = frozenset({
    "submitted_sha256",
    "representation_form",
    "sample_rate_hz",
    "channels",
    "start_sample",
    "end_sample",
    "start_ms",
    "end_ms",
    "encoding",
    "transformations",
    "binding_basis",
})
_TELEMETRY_ALLOWED_KEYS = frozenset({
    "status",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "cost_usd",
})
_MODE_FRAME_ALLOWED_KEYS = frozenset({
    "family",
    "mode_id",
    "submodes",
    "role",
    "causal_situation",
    "tradition",
    "skill_ref",
})

_MODE_DEFAULT_SONIC_REGISTER: dict[str, str] = {
    "acoulogical-object-listening": "acousmatic",
    "musical-aesthetic-listening": "acousmatic",
    "embodied-affective-listening": "acousmatic",
    "audiovisual-scenic-listening": "electroacoustic_mediated",
    "signal-inspection-listening": "machine_signal",
    "material-event-listening": "machine_signal",
    "agent-native-listening": "machine_signal",
    "voice-speech-listening": "electroacoustic_mediated",
    "symbolic-fictional-listening": "symbolic_inscribed",
    "ecological-posthuman-listening": "electroacoustic_mediated",
    "transductive-media-listening": "electroacoustic_mediated",
    "memory-lineage-listening": "electroacoustic_mediated",
    "forensic-archival-listening": "electroacoustic_mediated",
    "critical-political-listening": "electroacoustic_mediated",
    "accessibility-normative-listening": "electroacoustic_mediated",
    "corpus-listening": "electroacoustic_mediated",
    "sovereign-listening": "electroacoustic_mediated",
}

_MODE_DEFAULT_AUDITORY_SCALE: dict[str, str] = {
    "acoulogical-object-listening": "event",
    "musical-aesthetic-listening": "phrase",
    "embodied-affective-listening": "event",
    "audiovisual-scenic-listening": "phrase",
    "signal-inspection-listening": "event",
    "material-event-listening": "event",
    "agent-native-listening": "event",
    "voice-speech-listening": "phrase",
    "symbolic-fictional-listening": "multi_scale",
    "ecological-posthuman-listening": "soundscape",
    "transductive-media-listening": "multi_scale",
    "memory-lineage-listening": "long_duration",
    "forensic-archival-listening": "long_duration",
    "critical-political-listening": "multi_scale",
    "accessibility-normative-listening": "multi_scale",
    "corpus-listening": "long_duration",
    "sovereign-listening": "multi_scale",
}

_MODE_DEFAULT_TIER_CATEGORY: dict[str, str] = {
    "acoulogical-object-listening": "spectral_morphology",
    "musical-aesthetic-listening": "aesthetic_evaluation",
    "embodied-affective-listening": "affect_embodiment",
    "audiovisual-scenic-listening": "semantic_symbolic",
    "signal-inspection-listening": "signal_measurement",
    "material-event-listening": "source_causality",
    "agent-native-listening": "signal_measurement",
    "voice-speech-listening": "voice_speech",
    "symbolic-fictional-listening": "semantic_symbolic",
    "ecological-posthuman-listening": "ecology_context",
    "transductive-media-listening": "mediation_apparatus",
    "memory-lineage-listening": "memory_lineage",
    "forensic-archival-listening": "mediation_apparatus",
    "critical-political-listening": "ecology_context",
    "accessibility-normative-listening": "affect_embodiment",
    "corpus-listening": "memory_lineage",
    "sovereign-listening": "governance_absence",
}

_TIER_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("undetermined_limits", ("undetermined", "limitation", "limit", "unknown", "blind_spot", "blindspot")),
    ("governance_absence", ("covenant", "sovereign", "governance", "policy", "refusal", "absence", "consent", "withheld", "privacy")),
    ("memory_lineage", ("lineage", "memory", "akousma", "archive", "provenance", "corpus", "history")),
    ("voice_speech", ("voice", "speech", "vocal", "transcript", "asr", "prosody", "speaker")),
    ("spectral_morphology", ("spectral", "morph", "timbre", "stft", "mel", "fft", "grain", "texture", "acoulog")),
    ("temporal_rhythm", ("rhythm", "tempo", "bpm", "onset", "beat", "meter", "cadence", "temporal")),
    ("pitch_harmony", ("pitch", "harmony", "harmonic", "chord", "f0", "melody", "tuning", "tonal")),
    ("spatial_field", ("spatial", "stereo", "ambisonic", "azimuth", "doa", "reverb", "room", "acoustic")),
    ("affect_embodiment", ("affect", "embodied", "body", "somatic", "fatigue", "haptic", "emotion", "access")),
    ("mediation_apparatus", ("mediation", "apparatus", "transduc", "codec", "mic", "sensor", "device", "playback", "hardware")),
    ("ecology_context", ("ecolog", "habitat", "soundscape", "bioacoustic", "weather", "environment", "species", "geophony", "biophony")),
    ("semantic_symbolic", ("symbol", "fiction", "representation", "morse", "midi", "score", "notation", "glyph", "code", "semantic", "myth", "scene", "audiovisual")),
    ("aesthetic_evaluation", ("aesthetic", "music", "genre", "evaluation", "critique", "form", "style", "production")),
    ("source_causality", ("source", "causal", "material", "foley", "instrument", "vibration", "resonance")),
    ("signal_measurement", ("signal", "audio", "dsp", "metric", "loudness", "lufs", "rms", "level", "clip", "snr", "noise", "measure")),
)

_JCS_CONTROL_ESCAPES: dict[int, str] = {
    0x08: "\\b",
    0x09: "\\t",
    0x0A: "\\n",
    0x0C: "\\f",
    0x0D: "\\r",
    0x22: '\\"',
    0x5C: "\\\\",
}


# ---------------------------------------------------------------------------
# Standalone RFC 8785 JCS canonicalization (bit-identical to auditum.jcs)
# ---------------------------------------------------------------------------

def _jcs_serialize_number(value: int | float) -> str:
    if isinstance(value, bool):
        raise ValueError("Boolean cannot be serialized as a JSON number")
    if isinstance(value, int):
        if -_MAX_SAFE_INT <= value <= _MAX_SAFE_INT:
            return str(value)
        try:
            fval = float(value)
        except OverflowError as exc:
            raise ValueError("Integer outside IEEE-754 double range") from exc
    else:
        fval = value
    if not math.isfinite(fval):
        raise ValueError(f"Non-finite number not permitted in RFC 8785 JCS: {fval!r}")
    if fval == 0.0:
        return "0"
    sign = "-" if fval < 0.0 else ""
    mag = -fval if fval < 0.0 else fval
    rep = repr(mag)
    if "e" in rep or "E" in rep:
        mantissa_str, exp_str = rep.lower().split("e", 1)
        exp_val = int(exp_str)
    else:
        mantissa_str = rep
        exp_val = 0
    if "." in mantissa_str:
        int_part, frac_part = mantissa_str.split(".", 1)
        raw_digits = int_part + frac_part
        dec_pos = len(int_part) + exp_val
    else:
        raw_digits = mantissa_str
        dec_pos = len(mantissa_str) + exp_val
    stripped_leading = raw_digits.lstrip("0")
    leading_zeros = len(raw_digits) - len(stripped_leading)
    n = dec_pos - leading_zeros
    digits = stripped_leading.rstrip("0")
    if not digits:
        return "0"
    k = len(digits)
    if k <= n <= 21:
        return sign + digits + ("0" * (n - k))
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + ("0" * (-n)) + digits
    mantissa = digits if k == 1 else (digits[0] + "." + digits[1:])
    exp_out = n - 1
    exp_sign = "+" if exp_out > 0 else "-"
    return f"{sign}{mantissa}e{exp_sign}{abs(exp_out)}"


def _jcs_serialize_string(value: str) -> str:
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError(f"Lone surrogate U+{code:04X} is not valid UTF-8 for RFC 8785 JCS")
        esc = _JCS_CONTROL_ESCAPES.get(code)
        if esc is not None:
            out.append(esc)
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _jcs_canonicalize(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return _jcs_serialize_number(value)
    if isinstance(value, str):
        return _jcs_serialize_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_jcs_canonicalize(item) for item in value) + "]"
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise ValueError(f"JSON object keys must be strings, got {type(key).__name__}")
        sorted_keys = sorted(value.keys(), key=lambda k: k.encode("utf-16-be"))
        parts = [f"{_jcs_serialize_string(k)}:{_jcs_canonicalize(value[k])}" for k in sorted_keys]
        return "{" + ",".join(parts) + "}"
    raise ValueError(f"Unsupported type for RFC 8785 JCS serialization: {type(value).__name__}")


def _sha256_jcs_hex(value: Any) -> str:
    return hashlib.sha256(_jcs_canonicalize(value).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Primitive validators
# ---------------------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and not nonfinite(value)


def _check_str(value: Any, name: str, *, min_len: int = 1, max_len: int | None = None) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name}: expected string")
    if len(value) < min_len or (max_len is not None and len(value) > max_len):
        raise ValueError(f"{name}: length out of allowed range")
    return value


def _check_unique_str_list(
    values: Any,
    name: str,
    *,
    min_items: int = 0,
    min_len: int = 1,
    max_len: int | None = None,
    allowed: frozenset[str] | None = None,
) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{name}: expected sequence of strings")
    items = list(values)
    if len(items) < min_items:
        raise ValueError(f"{name}: requires at least {min_items} item(s)")
    seen: set[str] = set()
    out: list[str] = []
    for idx, item in enumerate(items):
        s = _check_str(item, f"{name}[{idx}]", min_len=min_len, max_len=max_len)
        if allowed is not None and s not in allowed:
            raise ValueError(f"{name}[{idx}]: unsupported value {s!r}")
        if s in seen:
            raise ValueError(f"{name}: duplicate value {s!r}")
        seen.add(s)
        out.append(s)
    return out


def _check_sha256_hex(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
        raise ValueError(f"{name}: expected 64-character lowercase hex SHA-256 digest")
    return value


def _check_sha256_ref(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_REF_RE.fullmatch(value):
        raise ValueError(f"{name}: expected sha256:<64 lowercase hex> reference")
    return value


def _check_profile_ref(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_REF_RE.fullmatch(value):
        raise ValueError(f"{name}: expected sha256:<64 lowercase hex> profile digest reference")
    return value


def _check_audience(value: Any, name: str) -> str:
    s = _check_str(value, name, min_len=1, max_len=256)
    if not _AUDIENCE_RE.fullmatch(s):
        raise ValueError(f"{name}: invalid Auditum audience {s!r}")
    return s


def _check_revision_ref(value: Any, name: str) -> str:
    if (
        not isinstance(value, str)
        or not _REVISION_REF_RE.fullmatch(value)
        or ".." in value
        or value.endswith(":")
        or _DRIVE_LETTER_SEGMENT_RE.search(value) is not None
        or _UNSAFE_HOST_RE.search(value) is not None
    ):
        raise ValueError(
            f"{name}: expected bounded opaque revision identifier without whitespace, paths, or URIs"
        )
    segments = value.split(":")
    for seg in segments:
        if not _REVISION_SEGMENT_RE.fullmatch(seg):
            raise ValueError(
                f"{name}: expected bounded opaque revision identifier without empty or malformed segments"
            )
    for seg in segments[:-1]:
        low = seg.lower()
        if low in _DISALLOWED_URI_SCHEMES:
            raise ValueError(f"{name}: URI or transport scheme {seg!r} is not permitted")
        if low == "cas" and not re.fullmatch(r"cas:sha256:[0-9a-f]{64}", value):
            raise ValueError(f"{name}: invalid cas digest identifier")
    if (
        _SCHEME_HOSTNAME_RE.fullmatch(value) is not None
        and segments[0].lower() not in {"urn", "doi", "did"}
    ):
        raise ValueError(f"{name}: URI-like scheme/host identifier is not permitted")
    try:
        from auditum.manifest import unsafe_text as auditum_unsafe_text
    except ImportError:
        auditum_unsafe_text = None
    if auditum_unsafe_text is not None and auditum_unsafe_text(value):
        raise ValueError(f"{name}: rejected by Auditum unsafe_text policy")
    return value


def _check_sha256_ref_list(values: Any, name: str, *, min_items: int = 0) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{name}: expected a sequence of sha256:<hex> layer references")
    items = list(values)
    if len(items) < min_items:
        raise ValueError(f"{name}: requires at least {min_items} layer reference(s)")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not _SHA256_REF_RE.fullmatch(item):
            raise ValueError(f"{name}: invalid sha256 layer reference {item!r}")
        if item in seen:
            raise ValueError(f"{name}: duplicate layer reference {item!r}")
        seen.add(item)
    return items


def _check_rfc3339_utc(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _RFC3339_UTC_RE.fullmatch(value):
        raise ValueError(f"{name}: expected RFC 3339 UTC timestamp ending in 'Z'")
    try:
        date.fromisoformat(value[:10])
    except ValueError:
        raise ValueError(f"{name}: invalid calendar date in RFC 3339 timestamp") from None
    return value


def _check_number_pair(
    value: Any,
    name: str,
    *,
    nonnegative: bool = True,
) -> list[int | float]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(_is_number(v) for v in value)
        or (nonnegative and any(v < 0 for v in value))
        or value[0] > value[1]
    ):
        bound_msg = " with 0 <= low <= high" if nonnegative else " with low <= high"
        raise ValueError(f"{name}: expected [low, high]{bound_msg}")
    return [value[0], value[1]]


def _seconds_to_ms(seconds: int | float) -> int | float:
    ms = round(float(seconds) * 1000.0, 6)
    return int(ms) if ms.is_integer() else ms


def _validate_claim_permissions_dict(value: Any, name: str = "claim_permissions") -> dict[str, bool]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name}: expected object")
    unknown = set(value) - set(_ALL_CLAIM_PERMISSION_KEYS)
    if unknown:
        raise ValueError(f"{name}: unsupported keys: " + ", ".join(sorted(unknown)))
    out: dict[str, bool] = {}
    for key, item in value.items():
        if not isinstance(item, bool):
            raise ValueError(f"{name}.{key}: expected boolean")
        out[key] = item
    return out


def _validate_apparatus(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("apparatus: expected object")
    if nonfinite(value):
        raise ValueError("apparatus: numbers must be finite")
    unknown = set(value) - _APPARATUS_ALLOWED_KEYS
    if unknown:
        raise ValueError("apparatus: unsupported keys: " + ", ".join(sorted(unknown)))
    cleaned = deepcopy(value)
    for key, (min_len, max_len) in _APPARATUS_STRING_LIMITS.items():
        if key in cleaned:
            _check_str(cleaned[key], f"apparatus.{key}", min_len=min_len, max_len=max_len)
    for key in _APPARATUS_SHA256_KEYS:
        if key in cleaned:
            _check_sha256_hex(cleaned[key], f"apparatus.{key}")
    if "aperture_hz" in cleaned:
        pair = cleaned["aperture_hz"]
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(_is_number(v) and v >= 0 for v in pair)
            or pair[0] > pair[1]
        ):
            raise ValueError("apparatus.aperture_hz: expected [low_hz, high_hz] with 0 <= low_hz <= high_hz")
    if "substrate" in cleaned and cleaned["substrate"] not in _VALID_APPARATUS_SUBSTRATES:
        raise ValueError(f"apparatus.substrate: unsupported value {cleaned['substrate']!r}")
    if "known_blind_spots" in cleaned:
        cleaned["known_blind_spots"] = _check_unique_str_list(
            cleaned["known_blind_spots"],
            "apparatus.known_blind_spots",
            min_len=1,
            max_len=512,
        )
    return cleaned


def _validate_input_rendition(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("input_rendition: expected object")
    if nonfinite(value):
        raise ValueError("input_rendition: numbers must be finite")
    unknown = set(value) - _INPUT_RENDITION_ALLOWED_KEYS
    if unknown:
        raise ValueError("input_rendition: unsupported keys: " + ", ".join(sorted(unknown)))
    cleaned = deepcopy(value)
    if "submitted_sha256" in cleaned:
        _check_sha256_hex(cleaned["submitted_sha256"], "input_rendition.submitted_sha256")
    if "representation_form" in cleaned and cleaned["representation_form"] not in _VALID_REPRESENTATION_FORMS:
        raise ValueError("input_rendition.representation_form: unsupported value")
    if "sample_rate_hz" in cleaned:
        sr = cleaned["sample_rate_hz"]
        if not _is_int(sr) or not (1 <= sr <= 1_000_000):
            raise ValueError("input_rendition.sample_rate_hz: expected integer in 1..1000000")
    if "channels" in cleaned:
        ch = cleaned["channels"]
        if not _is_int(ch) or not (1 <= ch <= 256):
            raise ValueError("input_rendition.channels: expected integer in 1..256")
    if "end_sample" in cleaned and "start_sample" not in cleaned:
        raise ValueError("input_rendition.end_sample requires start_sample")
    if "start_sample" in cleaned:
        ss = cleaned["start_sample"]
        if not _is_int(ss) or not (0 <= ss <= _MAX_SAFE_INT):
            raise ValueError("input_rendition.start_sample: expected nonnegative integer")
    if "end_sample" in cleaned:
        es = cleaned["end_sample"]
        if not _is_int(es) or not (1 <= es <= _MAX_SAFE_INT) or cleaned["start_sample"] >= es:
            raise ValueError("input_rendition.end_sample: expected integer strictly greater than start_sample")
    if "end_ms" in cleaned and "start_ms" not in cleaned:
        raise ValueError("input_rendition.end_ms requires start_ms")
    if "start_ms" in cleaned:
        sm = cleaned["start_ms"]
        if not _is_number(sm) or sm < 0:
            raise ValueError("input_rendition.start_ms: expected nonnegative finite number")
    if "end_ms" in cleaned:
        em = cleaned["end_ms"]
        if not _is_number(em) or em < 0 or cleaned["start_ms"] > em:
            raise ValueError("input_rendition.end_ms: expected finite number >= start_ms")
    if "encoding" in cleaned:
        _check_str(cleaned["encoding"], "input_rendition.encoding", min_len=1, max_len=128)
    if "transformations" in cleaned:
        tx = cleaned["transformations"]
        if not isinstance(tx, list):
            raise ValueError("input_rendition.transformations: expected list of strings")
        for idx, item in enumerate(tx):
            _check_str(item, f"input_rendition.transformations[{idx}]", min_len=1, max_len=256)
    if "binding_basis" in cleaned and cleaned["binding_basis"] not in _VALID_BINDING_BASES:
        raise ValueError("input_rendition.binding_basis: unsupported value")
    return cleaned


def _validate_telemetry(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("telemetry: expected object")
    if nonfinite(value):
        raise ValueError("telemetry: numbers must be finite")
    unknown = set(value) - _TELEMETRY_ALLOWED_KEYS
    if unknown:
        raise ValueError("telemetry: unsupported keys: " + ", ".join(sorted(unknown)))
    if value.get("status") not in _VALID_TELEMETRY_STATUSES:
        raise ValueError("telemetry.status: required and must be complete, abstained, failed, or cancelled")
    cleaned = deepcopy(value)
    for key in ("latency_ms", "cost_usd"):
        if key in cleaned and (not _is_number(cleaned[key]) or cleaned[key] < 0):
            raise ValueError(f"telemetry.{key}: expected nonnegative finite number")
    for key in ("input_tokens", "output_tokens"):
        if key in cleaned and (not _is_int(cleaned[key]) or not (0 <= cleaned[key] <= _MAX_SAFE_INT)):
            raise ValueError(f"telemetry.{key}: expected nonnegative integer")
    return cleaned


def _validate_reading_convention(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"id", "revision"}:
        raise ValueError("reading_convention: expected object with exact keys 'id' and 'revision'")
    return {
        "id": _check_str(value["id"], "reading_convention.id", min_len=1, max_len=128),
        "revision": _check_str(value["revision"], "reading_convention.revision", min_len=1, max_len=64),
    }


def _validate_mode_frame(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("mode_frame: expected object")
    unknown = set(value) - _MODE_FRAME_ALLOWED_KEYS
    if unknown:
        raise ValueError("mode_frame: unsupported keys: " + ", ".join(sorted(unknown)))
    family = value.get("family")
    if not isinstance(family, str) or family not in ACOULOGICAL_FAMILIES:
        raise ValueError(f"mode_frame.family: unsupported Acoulogical Family {family!r}")
    out: dict[str, Any] = {"family": family}
    if "mode_id" in value:
        out["mode_id"] = _check_str(value["mode_id"], "mode_frame.mode_id", min_len=1, max_len=128)
    if "submodes" in value:
        out["submodes"] = _check_unique_str_list(
            value["submodes"], "mode_frame.submodes", min_len=1, max_len=128
        )
    if "role" in value:
        role = value["role"]
        if not isinstance(role, str) or role not in _VALID_MODE_FRAME_ROLES:
            raise ValueError(f"mode_frame.role: unsupported role {role!r}")
        out["role"] = role
    if "causal_situation" in value:
        cs = value["causal_situation"]
        if not isinstance(cs, str) or cs not in _VALID_CAUSAL_SITUATIONS:
            raise ValueError(f"mode_frame.causal_situation: unsupported value {cs!r}")
        out["causal_situation"] = cs
    if "tradition" in value:
        out["tradition"] = _check_str(value["tradition"], "mode_frame.tradition", min_len=1, max_len=256)
    if "skill_ref" in value:
        out["skill_ref"] = _check_str(value["skill_ref"], "mode_frame.skill_ref", min_len=1, max_len=256)
    return out


def _validate_with_optional_auditum(layer: dict[str, Any]) -> None:
    try:
        from auditum.errors import AUDITUM_E_INVALID_LAYER, AuditumError
        from auditum.schema import validate as auditum_validate
    except ImportError:
        return
    try:
        auditum_validate(layer, "layer", AUDITUM_E_INVALID_LAYER)
    except AuditumError as exc:
        raise ValueError(f"Auditum layer schema validation failed: {exc.message}") from exc


def _validate_policy_with_optional_auditum(policy_doc: dict[str, Any]) -> None:
    try:
        from auditum.errors import AuditumError
        from auditum.policy import validate_policy as auditum_validate_policy
    except ImportError:
        return
    try:
        auditum_validate_policy(policy_doc)
    except AuditumError as exc:
        raise ValueError(f"Auditum policy schema validation failed: {exc.message}") from exc


def _validate_acoulogy_with_optional_auditum(acoulogy_doc: dict[str, Any]) -> None:
    try:
        from auditum.errors import AUDITUM_E_INVALID_LAYER, AuditumError
        from auditum.schema import validate as auditum_validate
    except ImportError:
        return
    try:
        auditum_validate(acoulogy_doc, "acoulogy", AUDITUM_E_INVALID_LAYER)
    except AuditumError as exc:
        raise ValueError(f"Auditum acoulogy schema validation failed: {exc.message}") from exc


# ---------------------------------------------------------------------------
# Listening modes & structured mode_frame
# ---------------------------------------------------------------------------

def list_listening_modes(*, manifest_path: Path | None = None) -> list[str]:
    """Return the canonical list of AKOÚŌ listening mode skill IDs from akouo.manifest.json."""
    if manifest_path is not None:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    else:
        manifest = load_manifest()
    return [skill["id"] for skill in manifest["skills"] if skill.get("kind") == "mode"]


def listening_mode_to_mode_frame(
    listening_mode: str,
    *,
    role: str = "solo",
    submodes: Sequence[str] | None = None,
    causal_situation: str | None = None,
    tradition: str | None = None,
    skill_ref: str | None = None,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Map one of the 17 AKOÚŌ listening modes to a v1.0-draft3 ``mode_frame`` object."""
    valid_modes = set(list_listening_modes(manifest_path=manifest_path))
    if not isinstance(listening_mode, str) or listening_mode not in valid_modes:
        raise ValueError(f"listening_mode: unknown AKOÚŌ listening mode {listening_mode!r}")
    family = MODE_TO_ACOULOGICAL_FAMILY.get(listening_mode)
    if family is None:
        raise ValueError(f"listening_mode: no Acoulogical Family mapping for {listening_mode!r}")

    frame: dict[str, Any] = {
        "family": family,
        "mode_id": listening_mode,
        "role": role,
        "skill_ref": skill_ref if skill_ref is not None else f"{CONTRACT}/skills/{listening_mode}",
    }
    if submodes is not None:
        frame["submodes"] = list(submodes)
    if causal_situation is not None:
        frame["causal_situation"] = causal_situation
    if tradition is not None:
        frame["tradition"] = tradition
    return _validate_mode_frame(frame)


def _infer_mode_role(
    effective_mode: str,
    *,
    route_contract: str | None,
    validated_route: dict[str, Any] | None,
) -> str:
    if route_contract == "akouo/agent-route/v0.1" and validated_route is not None:
        chain = validated_route.get("mode_chain", [])
        if len(chain) == 1 and chain[0] == effective_mode:
            return "solo"
        if chain and chain[0] == effective_mode:
            return "primary"
        if effective_mode in chain:
            idx = chain.index(effective_mode)
            if idx == len(chain) - 1 and len(chain) >= 3:
                return "corrective"
            return "secondary"
    if effective_mode == "sovereign-listening":
        return "governance"
    if effective_mode in ("forensic-archival-listening", "memory-lineage-listening"):
        return "archival"
    return "solo"


def _infer_sonic_register(
    *,
    target_kind: str,
    effective_mode: str | None,
    input_rendition: Mapping[str, Any] | None,
    report: Mapping[str, Any],
) -> str:
    if target_kind in ("representation", "layer"):
        return "symbolic_inscribed"
    if isinstance(input_rendition, Mapping):
        form = input_rendition.get("representation_form")
        if form in ("symbolic", "transcript"):
            return "symbolic_inscribed"
        if form in ("waveform", "spectrogram", "mel_spectrogram", "features"):
            if effective_mode in ("signal-inspection-listening", "agent-native-listening", "material-event-listening"):
                return "machine_signal"
    if effective_mode is not None:
        return _MODE_DEFAULT_SONIC_REGISTER[effective_mode]
    if any(f["claim"]["source"] == "dsp" for f in report["features"]):
        return "machine_signal"
    return "machine_signal"


def _infer_auditory_scales(
    *,
    target_kind: str,
    effective_mode: str | None,
    input_rendition: Mapping[str, Any] | None,
    report: Mapping[str, Any],
) -> list[str]:
    scales: list[str] = []

    def _add(scale: str) -> None:
        if scale not in scales:
            scales.append(scale)

    for feature in report["features"]:
        window = feature["claim"].get("time_range")
        if window is not None:
            span = float(window["end_s"]) - float(window["start_s"])
            if span < 0.1:
                _add("micro")
            elif span < 5.0:
                _add("event")
            elif span < 60.0:
                _add("phrase")
            else:
                _add("long_duration")

    if not scales and isinstance(input_rendition, Mapping):
        if "start_ms" in input_rendition and "end_ms" in input_rendition:
            span_ms = float(input_rendition["end_ms"]) - float(input_rendition["start_ms"])
            if span_ms < 100.0:
                _add("micro")
            elif span_ms < 5000.0:
                _add("event")
            elif span_ms < 60000.0:
                _add("phrase")
            else:
                _add("long_duration")

    if not scales:
        if effective_mode is not None:
            _add(_MODE_DEFAULT_AUDITORY_SCALE[effective_mode])
        elif target_kind == "layer":
            _add("long_duration")
        elif target_kind == "representation":
            _add("multi_scale")
        else:
            _add("event")

    return scales


def _infer_evidence_level(
    *,
    target_kind: str,
    report: Mapping[str, Any],
) -> str:
    if target_kind == "layer":
        return "second_order_report"
    features = report["features"]
    if not features:
        return "undetermined"
    categories = {f["category"] for f in features}
    if categories == {"undetermined"}:
        return "undetermined"
    if "measured" in categories:
        return "instrument_measured"
    if target_kind == "representation":
        sources = {f["claim"]["source"] for f in features}
        if sources <= {"description", "memory", "transcript", "context"}:
            return "second_order_report"
    return "model_inferred"


def _classify_tier_category(
    tier_name: str,
    events: Sequence[Mapping[str, Any]],
    *,
    effective_mode: str | None = None,
    force_undetermined: bool = False,
) -> str:
    if force_undetermined:
        return "undetermined_limits"
    if events and all(ev.get("basis") == "undetermined" for ev in events):
        if all(ev.get("value_status") == "withheld" for ev in events):
            return "governance_absence"
        return "undetermined_limits"
    low_name = tier_name.lower()
    for category, keywords in _TIER_CATEGORY_KEYWORDS:
        if any(kw in low_name for kw in keywords):
            return category
    joined_labels = " ".join(str(ev.get("label", "")).lower() for ev in events)
    for category, keywords in _TIER_CATEGORY_KEYWORDS:
        if any(kw in joined_labels for kw in keywords):
            return category
    if events and all(ev.get("basis") == "measured" for ev in events):
        return "signal_measurement"
    if effective_mode is not None:
        return _MODE_DEFAULT_TIER_CATEGORY.get(effective_mode, "other")
    return "other"


# ---------------------------------------------------------------------------
# Listening profile digest orientation & auditum.policy/1 compiler
# ---------------------------------------------------------------------------

def listening_profile_orientation(profile: Any, *, schemas_dir: Path | None = None) -> dict[str, Any]:
    """Extract digest-only orientation metadata from an akouo/listening-profile/v1 profile.

    Validates ``profile`` against the bundled ``listening-profile`` schema and
    requires opaque digest/revision identifiers so raw ``LISTENING.md`` prose
    cannot leak through identifier fields.
    """
    errors = contract_errors("listening-profile", profile, schemas_dir=schemas_dir)
    if errors:
        raise ValueError("; ".join(errors))
    profile_ref = _check_profile_ref(profile["profile_ref"], "listening_profile.profile_ref")
    if profile_ref != f"sha256:{profile['sha256']}":
        raise ValueError("listening_profile.profile_ref: must match profile sha256 digest")
    revision_ref = _check_revision_ref(profile["revision_ref"], "listening_profile.revision_ref")
    return {
        "orientation_sha256": profile["document_sha256"],
        "profile_ref": profile_ref,
        "revision_ref": revision_ref,
        "content_included": False,
    }


def _coerce_listening_profile(profile: Any, *, schemas_dir: Path | None = None) -> dict[str, Any]:
    if isinstance(profile, dict) and profile.get("contract") == "akouo/listening-profile/v1":
        return listening_profile_orientation(profile, schemas_dir=schemas_dir)
    if (
        isinstance(profile, dict)
        and set(profile) == {"orientation_sha256", "profile_ref", "revision_ref", "content_included"}
    ):
        if profile["content_included"] is not False:
            raise ValueError("listening_profile.content_included must be False")
        return {
            "orientation_sha256": _check_sha256_hex(
                profile["orientation_sha256"], "listening_profile.orientation_sha256"
            ),
            "profile_ref": _check_profile_ref(
                profile["profile_ref"], "listening_profile.profile_ref"
            ),
            "revision_ref": _check_revision_ref(
                profile["revision_ref"], "listening_profile.revision_ref"
            ),
            "content_included": False,
        }
    raise ValueError(
        "listening_profile: expected a valid akouo/listening-profile/v1 or listening_profile_orientation() object"
    )


def _strict_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError(f"Duplicate JSON key {key!r} in policy control block")
        out[key] = val
    return out


def _parse_json_strict(text: str) -> Any:
    def _bad_const(tok: str) -> Any:
        raise ValueError(f"Non-finite JSON constant {tok!r} in policy control block")
    return json.loads(text, object_pairs_hook=_strict_json_pairs, parse_constant=_bad_const)


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1] in (" ", "\t"):
                return line[:idx].rstrip()
    return line.rstrip()


def _split_inline_csv(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
                continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return parts


def _parse_yaml_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "":
        return ""
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            return _parse_json_strict(s)
        return s[1:-1].replace("''", "'")
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        try:
            return _parse_json_strict(s)
        except ValueError:
            return [_parse_yaml_scalar(part) for part in _split_inline_csv(inner)]
    if s.startswith("{") and s.endswith("}"):
        try:
            return _parse_json_strict(s)
        except ValueError:
            inner = s[1:-1].strip()
            out: dict[str, Any] = {}
            if inner:
                for part in _split_inline_csv(inner):
                    if ":" not in part:
                        raise ValueError(f"Invalid inline mapping item: {part!r}")
                    k, v = part.split(":", 1)
                    out[str(_parse_yaml_scalar(k))] = _parse_yaml_scalar(v)
            return out
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", s):
        return int(s)
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)\.[0-9]+(?:[eE][+-]?[0-9]+)?", s):
        return float(s)
    return s


def _parse_yaml_block(lines: list[tuple[int, str]], start: int, min_indent: int) -> tuple[Any, int]:
    if start >= len(lines):
        return {}, start
    first_indent, first_text = lines[start]
    if first_indent < min_indent:
        return {}, start
    if first_text.startswith("- ") or first_text == "-":
        items: list[Any] = []
        idx = start
        while idx < len(lines):
            indent, text = lines[idx]
            if indent < first_indent:
                break
            if indent > first_indent:
                raise ValueError(f"Unexpected list indentation near {text!r}")
            if not (text.startswith("- ") or text == "-"):
                break
            rest = text[2:].strip() if text.startswith("- ") else ""
            idx += 1
            if not rest:
                if idx < len(lines) and lines[idx][0] > indent:
                    val, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                    items.append(val)
                else:
                    items.append(None)
            elif ":" in rest and not rest.startswith(('"', "'", "[", "{")):
                key, _, vraw = rest.partition(":")
                item_obj: dict[str, Any] = {}
                key = key.strip()
                vraw = vraw.strip()
                if vraw:
                    item_obj[key] = _parse_yaml_scalar(vraw)
                elif idx < len(lines) and lines[idx][0] > indent + 2:
                    item_obj[key], idx = _parse_yaml_block(lines, idx, lines[idx][0])
                else:
                    item_obj[key] = None
                if idx < len(lines) and lines[idx][0] > indent:
                    more, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                    if not isinstance(more, dict):
                        raise ValueError("Expected mapping continuation in list item")
                    item_obj.update(more)
                items.append(item_obj)
            else:
                items.append(_parse_yaml_scalar(rest))
        return items, idx
    mapping: dict[str, Any] = {}
    idx = start
    while idx < len(lines):
        indent, text = lines[idx]
        if indent < first_indent:
            break
        if indent > first_indent:
            raise ValueError(f"Unexpected mapping indentation near {text!r}")
        if ":" not in text:
            raise ValueError(f"Expected key: value line, got {text!r}")
        key, _, vraw = text.partition(":")
        key = key.strip()
        if not key:
            raise ValueError("Empty key in policy control block")
        if key in mapping:
            raise ValueError(f"Duplicate key {key!r} in policy control block")
        vraw = vraw.strip()
        idx += 1
        if vraw:
            mapping[key] = _parse_yaml_scalar(vraw)
        elif idx < len(lines) and lines[idx][0] > indent:
            val, idx = _parse_yaml_block(lines, idx, lines[idx][0])
            mapping[key] = val
        else:
            mapping[key] = {}
    return mapping, idx


def _parse_policy_control_block(block_text: str) -> dict[str, Any]:
    stripped = block_text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{"):
        parsed = _parse_json_strict(stripped)
        if not isinstance(parsed, dict):
            raise ValueError("Policy control JSON block must be an object")
        return parsed
    tokenized: list[tuple[int, str]] = []
    for raw_line in block_text.splitlines():
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise ValueError("Tabs are not permitted for indentation in policy blocks")
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokenized.append((indent, cleaned.strip()))
    if not tokenized:
        return {}
    result, next_idx = _parse_yaml_block(tokenized, 0, tokenized[0][0])
    if next_idx != len(tokenized) or not isinstance(result, dict):
        raise ValueError("Policy control block must parse to a top-level object")
    return result


def _normalize_auditum_constraints(
    raw_cfg: Mapping[str, Any], grammar: str
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Normalize an auditum-policy-v1 or Auditum-style listening-controls-v1 block."""
    pid = raw_cfg.get("policy_id") or raw_cfg.get("id") or raw_cfg.get("profile_id")
    pver = raw_cfg.get("policy_version") or raw_cfg.get("version")
    src = raw_cfg.get("constraints") if isinstance(raw_cfg.get("constraints"), Mapping) else raw_cfg
    constraints: dict[str, Any] = {}

    lm: dict[str, Any] = {}
    raw_lm = src.get("listening_modes") if "listening_modes" in src else src.get("modes")
    if isinstance(raw_lm, Mapping):
        if "allow" in raw_lm:
            lm["allow"] = list(raw_lm["allow"])
        if "deny" in raw_lm:
            lm["deny"] = list(raw_lm["deny"])
    elif isinstance(raw_lm, list):
        lm["allow"] = list(raw_lm)
    for ak in ("allow_modes", "allowed_modes"):
        if ak in src and isinstance(src[ak], list):
            lm["allow"] = list(src[ak])
    for dk in ("deny_modes", "denied_modes"):
        if dk in src and isinstance(src[dk], list):
            lm["deny"] = list(src[dk])
    if lm:
        constraints["listening_modes"] = lm

    raw_cp = src.get("claim_permissions") if "claim_permissions" in src else src.get("claims")
    if isinstance(raw_cp, Mapping):
        constraints["claim_permissions"] = dict(raw_cp)

    for fk in ("forbidden_extractions", "forbid", "forbidden", "never_extract"):
        if fk in src and isinstance(src[fk], list):
            constraints["forbidden_extractions"] = list(src[fk])
            break

    for tk in ("denied_tier_names", "denied_tiers"):
        if tk in src and isinstance(src[tk], list):
            constraints["denied_tier_names"] = list(src[tk])
            break

    raw_mp = src.get("media_policy") if "media_policy" in src else src.get("media")
    if isinstance(raw_mp, Mapping):
        mp: dict[str, Any] = {}
        for key in (
            "allowed_statuses",
            "max_window_ms",
            "quiet_hours_utc",
            "require_speech_free",
            "require_media_binding",
            "forbid_audio_previews",
        ):
            if key in raw_mp:
                mp[key] = deepcopy(raw_mp[key])
        if raw_mp.get("retain_audio") is False and "allowed_statuses" not in mp:
            mp["allowed_statuses"] = ["ephemeral_local", "withheld", "absent"]
        if "speech_free" in raw_mp and "require_speech_free" not in mp:
            mp["require_speech_free"] = bool(raw_mp["speech_free"])
        if mp:
            constraints["media_policy"] = mp

    raw_fp = src.get("feature_policy") if "feature_policy" in src else src.get("features")
    if isinstance(raw_fp, Mapping):
        fp: dict[str, Any] = {}
        for key in (
            "max_reidentification_risk",
            "denied_feature_kinds",
            "max_embedding_dimensions",
            "allowed_embedding_spaces_sha256",
            "forbid_reconstructable_features",
            "allow_low_res_spectral",
        ):
            if key in raw_fp:
                fp[key] = deepcopy(raw_fp[key])
        if fp:
            constraints["feature_policy"] = fp

    raw_rp = src.get("redaction_policy") if "redaction_policy" in src else src.get("redaction")
    if isinstance(raw_rp, Mapping):
        rp: dict[str, Any] = {}
        for key in (
            "forbid_public_prose",
            "isolate_categories",
            "location_coarsening_km",
            "allowed_projections",
            "allowed_audiences",
            "denied_audiences",
        ):
            if key in raw_rp:
                rp[key] = deepcopy(raw_rp[key])
        if raw_rp.get("no_untyped_prose") is True and "forbid_public_prose" not in rp:
            rp["forbid_public_prose"] = True
        if rp:
            constraints["redaction_policy"] = rp

    raw_os = src.get("opacity_and_silence") if "opacity_and_silence" in src else src.get("opacity")
    if isinstance(raw_os, Mapping):
        os_obj: dict[str, Any] = {}
        for key in (
            "forbid_policy_prose_in_public_layers",
            "coded_silence_default_outcome",
            "require_attributed_refusal",
            "require_coded_silence_on_violation",
        ):
            if key in raw_os:
                os_obj[key] = deepcopy(raw_os[key])
        if os_obj:
            constraints["opacity_and_silence"] = os_obj

    raw_cu = src.get("custody_policy") if "custody_policy" in src else src.get("custody")
    if isinstance(raw_cu, Mapping):
        cu: dict[str, Any] = {}
        for key in (
            "require_signed_governance",
            "require_signed_observations",
            "require_snapshot_attestation",
            "require_timestamps",
        ):
            if key in raw_cu:
                cu[key] = deepcopy(raw_cu[key])
        if cu:
            constraints["custody_policy"] = cu

    if grammar == "auditum-policy-v1" and isinstance(raw_cfg.get("constraints"), Mapping):
        for key, val in raw_cfg["constraints"].items():
            if key not in constraints:
                constraints[key] = deepcopy(val)

    return (str(pid) if pid is not None else None), (str(pver) if pver is not None else None), constraints


def _intersect_unique_sorted(current: list[str] | None, incoming: Sequence[str]) -> list[str]:
    """Intersect string sets deterministically so control order cannot widen permissions."""
    incoming_set = {str(item) for item in incoming}
    if current is None:
        return sorted(incoming_set)
    return sorted(set(current) & incoming_set)


def _compile_akouo_controls_to_constraints(controls: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Translate AKOÚŌ ``akouo/listening-controls/v1`` rules into ``auditum.policy/1`` constraints."""
    forbidden: list[str] = []
    denied_audiences: list[str] = []
    allowed_audiences: list[str] | None = None
    isolate_categories: list[str] = []
    allowed_media_statuses: list[str] | None = None
    forbid_audio_previews = False
    forbid_reconstructable_features = False
    require_attributed_refusal = False

    def _add_unique(target_list: list[str], item: str) -> None:
        if item not in target_list:
            target_list.append(item)

    for control in controls:
        gate = control.get("gate")
        target = control.get("target")
        operator = control.get("operator")
        values = control.get("values") or []

        if gate == "disclosure" and target == "disclosure.destination":
            if operator == "deny_values":
                for val in values:
                    _add_unique(denied_audiences, str(val))
                require_attributed_refusal = True
            elif operator == "allow_values":
                allowed_audiences = _intersect_unique_sorted(allowed_audiences, values)
                require_attributed_refusal = True
        elif gate == "input" and target == "input.form":
            if (operator == "deny_values" and "audio" in values) or (
                operator == "allow_values" and "audio" not in values
            ):
                _add_unique(forbidden, "inline_audio")
                allowed_media_statuses = _intersect_unique_sorted(
                    allowed_media_statuses, ("withheld", "absent")
                )
                require_attributed_refusal = True
        elif gate == "output" and target == "output.form":
            if (operator == "deny_values" and "audio" in values) or (
                operator == "allow_values" and "audio" not in values
            ):
                forbid_audio_previews = True
        elif gate == "retention" and target == "retention.target" and operator == "deny_values":
            require_attributed_refusal = True
            for raw_val in values:
                low = str(raw_val).lower().replace("-", "_")
                if low in ("audio", "raw_audio", "media", "inline_audio"):
                    _add_unique(forbidden, "inline_audio")
                    allowed_media_statuses = _intersect_unique_sorted(
                        allowed_media_statuses, ("ephemeral_local", "withheld", "absent")
                    )
                    forbid_reconstructable_features = True
                elif low in ("location", "exact_location"):
                    _add_unique(forbidden, "exact_location")
                    _add_unique(isolate_categories, "location")
                elif low in ("transcript", "speech_transcript"):
                    _add_unique(forbidden, "speech_transcript")
                    _add_unique(isolate_categories, "transcript")
                elif low in ("biometric", "speaker_biometrics"):
                    _add_unique(forbidden, "speaker_biometrics")
                    _add_unique(isolate_categories, "biometric")
                elif low in ("identity", "speaker_identity"):
                    _add_unique(forbidden, "speaker_identity")
                    _add_unique(isolate_categories, "identity")
        elif operator == "require_refs":
            require_attributed_refusal = True

    constraints: dict[str, Any] = {}
    if forbidden:
        constraints["forbidden_extractions"] = sorted(forbidden)

    media_policy: dict[str, Any] = {}
    if allowed_media_statuses is not None:
        media_policy["allowed_statuses"] = allowed_media_statuses
    if forbid_audio_previews:
        media_policy["forbid_audio_previews"] = True
    if media_policy:
        constraints["media_policy"] = media_policy

    if forbid_reconstructable_features:
        constraints["feature_policy"] = {"forbid_reconstructable_features": True}

    redaction_policy: dict[str, Any] = {}
    if isolate_categories:
        redaction_policy["isolate_categories"] = sorted(isolate_categories)
    if allowed_audiences is not None:
        redaction_policy["allowed_audiences"] = allowed_audiences
    if denied_audiences:
        redaction_policy["denied_audiences"] = sorted(denied_audiences)
    if redaction_policy:
        constraints["redaction_policy"] = redaction_policy

    opacity: dict[str, Any] = {"forbid_policy_prose_in_public_layers": True}
    if require_attributed_refusal:
        opacity["require_attributed_refusal"] = True
    constraints["opacity_and_silence"] = opacity
    return constraints


def _merge_constraints(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, val in extra.items():
        if isinstance(val, Mapping) and isinstance(merged.get(key), dict):
            sub = deepcopy(merged[key])
            for sk, sv in val.items():
                if isinstance(sv, list) and isinstance(sub.get(sk), list):
                    if (key, sk) in (
                        ("redaction_policy", "allowed_audiences"),
                        ("media_policy", "allowed_statuses"),
                    ):
                        sub[sk] = _intersect_unique_sorted(sub[sk], sv)
                    else:
                        combined = list(sub[sk])
                        for item in sv:
                            if item not in combined:
                                combined.append(deepcopy(item))
                        sub[sk] = combined
                else:
                    sub[sk] = deepcopy(sv)
            merged[key] = sub
        elif isinstance(val, list) and isinstance(merged.get(key), list):
            combined = list(merged[key])
            for item in val:
                if item not in combined:
                    combined.append(deepcopy(item))
            merged[key] = combined
        else:
            merged[key] = deepcopy(val)
    return merged


def _validate_policy_constraints(constraints: Any) -> dict[str, Any]:
    if not isinstance(constraints, Mapping):
        raise ValueError("policy.constraints: expected object")
    if nonfinite(constraints):
        raise ValueError("policy.constraints: numbers must be finite")
    unknown = set(constraints) - _VALID_POLICY_CONSTRAINT_KEYS
    if unknown:
        raise ValueError("policy.constraints: unsupported keys: " + ", ".join(sorted(unknown)))
    out: dict[str, Any] = {}

    if "listening_modes" in constraints:
        lm = constraints["listening_modes"]
        if not isinstance(lm, Mapping) or (set(lm) - {"allow", "deny"}):
            raise ValueError("policy.constraints.listening_modes: expected object with allow/deny")
        lm_out: dict[str, Any] = {}
        for k in ("allow", "deny"):
            if k in lm:
                lm_out[k] = _check_unique_str_list(
                    lm[k], f"policy.constraints.listening_modes.{k}", min_len=1, max_len=128
                )
        out["listening_modes"] = lm_out

    if "claim_permissions" in constraints:
        out["claim_permissions"] = _validate_claim_permissions_dict(
            constraints["claim_permissions"], "policy.constraints.claim_permissions"
        )

    if "forbidden_extractions" in constraints:
        out["forbidden_extractions"] = _check_unique_str_list(
            constraints["forbidden_extractions"],
            "policy.constraints.forbidden_extractions",
            allowed=_VALID_FORBIDDEN_EXTRACTIONS,
        )

    if "denied_tier_names" in constraints:
        out["denied_tier_names"] = _check_unique_str_list(
            constraints["denied_tier_names"],
            "policy.constraints.denied_tier_names",
            min_len=1,
            max_len=128,
        )

    if "media_policy" in constraints:
        mp = constraints["media_policy"]
        mp_keys = {
            "allowed_statuses",
            "max_window_ms",
            "quiet_hours_utc",
            "require_speech_free",
            "require_media_binding",
            "forbid_audio_previews",
        }
        if not isinstance(mp, Mapping) or (set(mp) - mp_keys):
            raise ValueError("policy.constraints.media_policy: unsupported structure")
        mp_out: dict[str, Any] = {}
        if "allowed_statuses" in mp:
            mp_out["allowed_statuses"] = _check_unique_str_list(
                mp["allowed_statuses"],
                "policy.constraints.media_policy.allowed_statuses",
                allowed=_VALID_MEDIA_STATUSES,
            )
        if "max_window_ms" in mp:
            mw = mp["max_window_ms"]
            if not _is_number(mw) or mw <= 0:
                raise ValueError("policy.constraints.media_policy.max_window_ms: expected > 0")
            mp_out["max_window_ms"] = mw
        if "quiet_hours_utc" in mp:
            qhs = mp["quiet_hours_utc"]
            if not isinstance(qhs, list):
                raise ValueError("policy.constraints.media_policy.quiet_hours_utc: expected list")
            qh_out: list[dict[str, int]] = []
            for idx, win in enumerate(qhs):
                if (
                    not isinstance(win, Mapping)
                    or set(win) - {"start_hour", "end_hour", "start_minute", "end_minute"}
                    or "start_hour" not in win
                    or "end_hour" not in win
                ):
                    raise ValueError(f"policy.constraints.media_policy.quiet_hours_utc[{idx}]: invalid window")
                sh, eh = win["start_hour"], win["end_hour"]
                if not _is_int(sh) or not (0 <= sh <= 23) or not _is_int(eh) or not (0 <= eh <= 24):
                    raise ValueError(f"policy.constraints.media_policy.quiet_hours_utc[{idx}]: hour out of range")
                item: dict[str, int] = {"start_hour": sh, "end_hour": eh}
                for mk in ("start_minute", "end_minute"):
                    if mk in win:
                        mv = win[mk]
                        if not _is_int(mv) or not (0 <= mv <= 59):
                            raise ValueError(f"policy.constraints.media_policy.quiet_hours_utc[{idx}].{mk}: invalid minute")
                        item[mk] = mv
                qh_out.append(item)
            mp_out["quiet_hours_utc"] = qh_out
        for bk in ("require_speech_free", "require_media_binding", "forbid_audio_previews"):
            if bk in mp:
                if not isinstance(mp[bk], bool):
                    raise ValueError(f"policy.constraints.media_policy.{bk}: expected boolean")
                mp_out[bk] = mp[bk]
        out["media_policy"] = mp_out

    if "feature_policy" in constraints:
        fp = constraints["feature_policy"]
        fp_keys = {
            "max_reidentification_risk",
            "denied_feature_kinds",
            "max_embedding_dimensions",
            "allowed_embedding_spaces_sha256",
            "forbid_reconstructable_features",
            "allow_low_res_spectral",
        }
        if not isinstance(fp, Mapping) or (set(fp) - fp_keys):
            raise ValueError("policy.constraints.feature_policy: unsupported structure")
        fp_out: dict[str, Any] = {}
        if "max_reidentification_risk" in fp:
            mr = fp["max_reidentification_risk"]
            if mr not in _VALID_REID_RISKS:
                raise ValueError(f"policy.constraints.feature_policy.max_reidentification_risk: invalid {mr!r}")
            fp_out["max_reidentification_risk"] = mr
        if "denied_feature_kinds" in fp:
            fp_out["denied_feature_kinds"] = _check_unique_str_list(
                fp["denied_feature_kinds"],
                "policy.constraints.feature_policy.denied_feature_kinds",
                min_len=1,
                max_len=128,
            )
        if "max_embedding_dimensions" in fp:
            md = fp["max_embedding_dimensions"]
            if not _is_int(md) or not (1 <= md <= 65536):
                raise ValueError("policy.constraints.feature_policy.max_embedding_dimensions: invalid integer")
            fp_out["max_embedding_dimensions"] = md
        if "allowed_embedding_spaces_sha256" in fp:
            raw_spaces = fp["allowed_embedding_spaces_sha256"]
            if isinstance(raw_spaces, (str, bytes)) or not isinstance(raw_spaces, Sequence):
                raise ValueError("policy.constraints.feature_policy.allowed_embedding_spaces_sha256: expected list")
            spaces: list[str] = []
            seen_s: set[str] = set()
            for idx, item in enumerate(raw_spaces):
                hx = _check_sha256_hex(item, f"allowed_embedding_spaces_sha256[{idx}]")
                if hx in seen_s:
                    raise ValueError("allowed_embedding_spaces_sha256: duplicate digest")
                seen_s.add(hx)
                spaces.append(hx)
            fp_out["allowed_embedding_spaces_sha256"] = spaces
        for bk in ("forbid_reconstructable_features", "allow_low_res_spectral"):
            if bk in fp:
                if not isinstance(fp[bk], bool):
                    raise ValueError(f"policy.constraints.feature_policy.{bk}: expected boolean")
                fp_out[bk] = fp[bk]
        out["feature_policy"] = fp_out

    if "redaction_policy" in constraints:
        rp = constraints["redaction_policy"]
        rp_keys = {
            "forbid_public_prose",
            "isolate_categories",
            "location_coarsening_km",
            "allowed_projections",
            "allowed_audiences",
            "denied_audiences",
        }
        if not isinstance(rp, Mapping) or (set(rp) - rp_keys):
            raise ValueError("policy.constraints.redaction_policy: unsupported structure")
        rp_out: dict[str, Any] = {}
        if "forbid_public_prose" in rp:
            if not isinstance(rp["forbid_public_prose"], bool):
                raise ValueError("policy.constraints.redaction_policy.forbid_public_prose: expected boolean")
            rp_out["forbid_public_prose"] = rp["forbid_public_prose"]
        if "isolate_categories" in rp:
            rp_out["isolate_categories"] = _check_unique_str_list(
                rp["isolate_categories"],
                "policy.constraints.redaction_policy.isolate_categories",
                allowed=_VALID_DISCLOSURE_CATEGORIES,
            )
        if "location_coarsening_km" in rp:
            km = rp["location_coarsening_km"]
            if not _is_number(km) or km < 0:
                raise ValueError("policy.constraints.redaction_policy.location_coarsening_km: expected >= 0")
            rp_out["location_coarsening_km"] = km
        if "allowed_projections" in rp:
            rp_out["allowed_projections"] = _check_unique_str_list(
                rp["allowed_projections"],
                "policy.constraints.redaction_policy.allowed_projections",
                allowed=_VALID_PROJECTIONS,
            )
        for ak in ("allowed_audiences", "denied_audiences"):
            if ak in rp:
                raw_auds = rp[ak]
                if isinstance(raw_auds, (str, bytes)) or not isinstance(raw_auds, Sequence):
                    raise ValueError(f"policy.constraints.redaction_policy.{ak}: expected list")
                auds: list[str] = []
                seen_a: set[str] = set()
                for idx, item in enumerate(raw_auds):
                    a = _check_audience(item, f"policy.constraints.redaction_policy.{ak}[{idx}]")
                    if a in seen_a:
                        raise ValueError(f"policy.constraints.redaction_policy.{ak}: duplicate audience {a!r}")
                    seen_a.add(a)
                    auds.append(a)
                rp_out[ak] = auds
        out["redaction_policy"] = rp_out

    if "opacity_and_silence" in constraints:
        os_cfg = constraints["opacity_and_silence"]
        os_keys = {
            "forbid_policy_prose_in_public_layers",
            "coded_silence_default_outcome",
            "require_attributed_refusal",
            "require_coded_silence_on_violation",
        }
        if not isinstance(os_cfg, Mapping) or (set(os_cfg) - os_keys):
            raise ValueError("policy.constraints.opacity_and_silence: unsupported structure")
        os_out: dict[str, Any] = {}
        for bk in (
            "forbid_policy_prose_in_public_layers",
            "require_attributed_refusal",
            "require_coded_silence_on_violation",
        ):
            if bk in os_cfg:
                if not isinstance(os_cfg[bk], bool):
                    raise ValueError(f"policy.constraints.opacity_and_silence.{bk}: expected boolean")
                os_out[bk] = os_cfg[bk]
        if "coded_silence_default_outcome" in os_cfg:
            cso = os_cfg["coded_silence_default_outcome"]
            if cso not in _VALID_CODED_SILENCE_OUTCOMES:
                raise ValueError(f"policy.constraints.opacity_and_silence.coded_silence_default_outcome: invalid {cso!r}")
            os_out["coded_silence_default_outcome"] = cso
        out["opacity_and_silence"] = os_out

    if "custody_policy" in constraints:
        cu = constraints["custody_policy"]
        cu_keys = {
            "require_signed_governance",
            "require_signed_observations",
            "require_snapshot_attestation",
            "require_timestamps",
        }
        if not isinstance(cu, Mapping) or (set(cu) - cu_keys):
            raise ValueError("policy.constraints.custody_policy: unsupported structure")
        cu_out: dict[str, bool] = {}
        for bk, bv in cu.items():
            if not isinstance(bv, bool):
                raise ValueError(f"policy.constraints.custody_policy.{bk}: expected boolean")
            cu_out[bk] = bv
        out["custody_policy"] = cu_out

    return out


def _validate_policy_doc(policy_doc: dict[str, Any]) -> dict[str, Any]:
    allowed_top = {
        "schema",
        "policy_id",
        "policy_version",
        "source_grammar",
        "source_document_sha256",
        "commitment_spans",
        "constraints",
        "ext",
    }
    if not isinstance(policy_doc, dict) or (set(policy_doc) - allowed_top):
        raise ValueError("policy: unsupported top-level keys")
    if policy_doc.get("schema") != AUDITUM_POLICY_SCHEMA:
        raise ValueError(f"policy.schema: expected {AUDITUM_POLICY_SCHEMA!r}")
    _check_str(policy_doc.get("policy_id"), "policy.policy_id", min_len=1, max_len=256)
    if "policy_version" in policy_doc:
        _check_str(policy_doc["policy_version"], "policy.policy_version", min_len=1, max_len=64)
    if "source_grammar" in policy_doc:
        _check_str(policy_doc["source_grammar"], "policy.source_grammar", min_len=1, max_len=128)
    _check_sha256_hex(policy_doc.get("source_document_sha256"), "policy.source_document_sha256")
    if "commitment_spans" in policy_doc:
        spans = policy_doc["commitment_spans"]
        if not isinstance(spans, list):
            raise ValueError("policy.commitment_spans: expected list")
        for idx, span in enumerate(spans):
            if not isinstance(span, dict) or set(span) != {"start_byte", "end_byte", "sha256"}:
                raise ValueError(f"policy.commitment_spans[{idx}]: invalid span shape")
            sb, eb = span["start_byte"], span["end_byte"]
            if (
                not _is_int(sb)
                or not _is_int(eb)
                or not (0 <= sb <= eb <= _MAX_SAFE_INT)
            ):
                raise ValueError(f"policy.commitment_spans[{idx}]: invalid byte range")
            _check_sha256_hex(span["sha256"], f"policy.commitment_spans[{idx}].sha256")
    policy_doc["constraints"] = _validate_policy_constraints(policy_doc.get("constraints"))
    if "ext" in policy_doc:
        ext = policy_doc["ext"]
        if not isinstance(ext, dict):
            raise ValueError("policy.ext: expected object")
        for key, val in ext.items():
            if not isinstance(key, str) or len(key) > 128 or not _PROFILE_ID_RE.fullmatch(key):
                raise ValueError(f"policy.ext: invalid profile namespace {key!r}")
            if not isinstance(val, dict):
                raise ValueError(f"policy.ext[{key!r}]: expected object")
    _validate_policy_with_optional_auditum(policy_doc)
    return policy_doc


def _extract_markdown_policy_fences(raw_bytes: bytes) -> list[tuple[str, int, int, str]]:
    """Find top-level ``listening-controls-v1`` or ``auditum-policy-v1`` Markdown fences."""
    lines = raw_bytes.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    active: tuple[int, str, int, str] | None = None
    found: list[tuple[str, int, int, str]] = []
    for idx, line in enumerate(lines):
        text = line.decode("utf-8").rstrip("\r\n")
        match = _POLICY_FENCE_OPEN_RE.fullmatch(text)
        if active is None:
            if match:
                fence, info = match.groups()
                if fence[0] == "`" and "`" in info:
                    continue
                active = (idx, fence[0], len(fence), info.strip())
        elif (
            match
            and match.group(1)[0] == active[1]
            and len(match.group(1)) >= active[2]
            and not match.group(2).strip()
        ):
            start_idx, _, _, info = active
            if info.startswith("listening-controls") or info.startswith("auditum-policy"):
                if info not in ("listening-controls-v1", "auditum-policy-v1"):
                    raise ValueError(f"Unsupported policy control fence grammar {info!r}")
                body = b"".join(lines[start_idx + 1 : idx]).decode("utf-8")
                found.append((info, offsets[start_idx], offsets[idx + 1], body))
            active = None

    if active is not None and (
        active[3].startswith("listening-controls") or active[3].startswith("auditum-policy")
    ):
        raise ValueError("Unterminated policy control fence")
    if len(found) > 1:
        raise ValueError("Multiple top-level policy control fences found; policy must be unambiguous")
    return found


def listening_profile_to_auditum_policy(
    profile_or_markdown: Mapping[str, Any] | str | bytes | Path,
    *,
    policy_id: str | None = None,
    policy_version: str | None = None,
    constraints: Mapping[str, Any] | None = None,
    schemas_dir: Path | None = None,
) -> dict[str, Any]:
    """Compile an AKOÚŌ ``listening-profile/v1`` or ``LISTENING.md`` into ``auditum.policy/1``.

    Accepts:
    - a validated ``akouo/listening-profile/v1`` profile dict;
    - raw ``LISTENING.md`` UTF-8 ``str``, ``bytes``, or ``Path`` containing either an
      AKOÚŌ ``listening-controls-v1`` JSON envelope, no control fence (prose-only
      commitments), or an Auditum ``auditum-policy-v1`` / ``listening-controls-v1``
      policy block;
    - a ``Path`` to a ``profile.json`` file.

    Returns ``{policy, policy_id, source_document_sha256, policy_profile_sha256}``,
    where ``policy`` is schema-valid ``auditum.policy/1`` (zero inlined prose) and
    ``policy_profile_sha256`` is its RFC 8785 JCS SHA-256 hex digest. The returned
    dict can be passed directly to ``auditum.verify(..., policies=[result])``.
    """
    if isinstance(profile_or_markdown, Path):
        raw_path_bytes = profile_or_markdown.read_bytes()
        if raw_path_bytes.lstrip().startswith(b"{"):
            loaded = _parse_json_strict(raw_path_bytes.decode("utf-8"))
            return listening_profile_to_auditum_policy(
                loaded,
                policy_id=policy_id,
                policy_version=policy_version,
                constraints=constraints,
                schemas_dir=schemas_dir,
            )
        profile_or_markdown = raw_path_bytes

    if isinstance(profile_or_markdown, Mapping):
        profile = dict(profile_or_markdown)
        orientation = listening_profile_orientation(profile, schemas_dir=schemas_dir)
        control_ids = [c["control_id"] for c in profile["controls"]]
        if len(control_ids) != len(set(control_ids)):
            raise ValueError("listening_profile: duplicate control_id")
        for control in profile["controls"]:
            _control_shape(control)

        spans: list[dict[str, Any]] = []
        commitment_refs: list[str] = []
        for idx, span in enumerate(profile["commitment_spans"]):
            sb = span["range"]["start"]
            eb = span["range"]["end"]
            if sb > eb:
                raise ValueError(f"listening_profile.commitment_spans[{idx}]: reversed byte range")
            spans.append(
                {
                    "start_byte": sb,
                    "end_byte": eb,
                    "sha256": span["sha256"],
                }
            )
            commitment_refs.append(span["commitment_ref"])

        resolved_pid = _check_str(
            policy_id if policy_id is not None else orientation["revision_ref"],
            "policy_id",
            min_len=1,
            max_len=256,
        )
        compiled_constraints = _compile_akouo_controls_to_constraints(profile["controls"])
        if constraints is not None:
            compiled_constraints = _merge_constraints(compiled_constraints, constraints)

        policy_doc: dict[str, Any] = {
            "schema": AUDITUM_POLICY_SCHEMA,
            "policy_id": resolved_pid,
            "source_grammar": "listening-controls-v1",
            "source_document_sha256": orientation["orientation_sha256"],
            "constraints": compiled_constraints,
            "ext": {
                AKOUO_AUDITUM_PROFILE_ID: {
                    "contract": profile["contract"],
                    "parser": profile["parser"],
                    "profile_ref": orientation["profile_ref"],
                    "revision_ref": orientation["revision_ref"],
                    "document_record_sha256": profile["document_record_sha256"],
                    "context": deepcopy(profile["context"]),
                    "controls": deepcopy(profile["controls"]),
                    "commitment_refs": commitment_refs,
                    "content_included": False,
                }
            },
        }
        if policy_version is not None:
            policy_doc["policy_version"] = _check_str(policy_version, "policy_version", min_len=1, max_len=64)
        if spans:
            policy_doc["commitment_spans"] = spans

        _validate_policy_doc(policy_doc)
        prof_sha = _sha256_jcs_hex(policy_doc)
        return {
            "policy": policy_doc,
            "policy_id": resolved_pid,
            "source_document_sha256": orientation["orientation_sha256"],
            "policy_profile_sha256": prof_sha,
        }

    if isinstance(profile_or_markdown, (str, bytes)):
        if isinstance(profile_or_markdown, str):
            raw_bytes = profile_or_markdown.encode("utf-8")
        else:
            raw_bytes = profile_or_markdown
        if not raw_bytes or len(raw_bytes) > MAX_DOCUMENT_BYTES or b"\0" in raw_bytes:
            raise ValueError("LISTENING.md must be nonempty, NUL-free, and within the explicit byte limit")
        try:
            raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("LISTENING.md must be valid UTF-8") from exc

        source_sha = hashlib.sha256(raw_bytes).hexdigest()
        fences = _extract_markdown_policy_fences(raw_bytes)

        if not fences:
            if not raw_bytes.strip():
                raise ValueError("LISTENING.md must not be blank")
            resolved_pid = _check_str(
                policy_id if policy_id is not None else f"akouo:policy:{source_sha[:16]}",
                "policy_id",
                min_len=1,
                max_len=256,
            )
            compiled_constraints: dict[str, Any] = {
                "opacity_and_silence": {"forbid_policy_prose_in_public_layers": True}
            }
            if constraints is not None:
                compiled_constraints = _merge_constraints(compiled_constraints, constraints)
            policy_doc = {
                "schema": AUDITUM_POLICY_SCHEMA,
                "policy_id": resolved_pid,
                "source_grammar": "listening-controls-v1",
                "source_document_sha256": source_sha,
                "commitment_spans": [
                    {
                        "start_byte": 0,
                        "end_byte": len(raw_bytes),
                        "sha256": source_sha,
                    }
                ],
                "constraints": compiled_constraints,
                "ext": {
                    AKOUO_AUDITUM_PROFILE_ID: {
                        "parser": AKOUO_LISTENING_CONTROLS_GRAMMAR,
                        "context": {"policy": "full", "max_bytes": DEFAULT_CONTEXT_BYTES},
                        "controls": [],
                        "content_included": False,
                    }
                },
            }
            if policy_version is not None:
                policy_doc["policy_version"] = _check_str(policy_version, "policy_version", min_len=1, max_len=64)
            _validate_policy_doc(policy_doc)
            prof_sha = _sha256_jcs_hex(policy_doc)
            return {
                "policy": policy_doc,
                "policy_id": resolved_pid,
                "source_document_sha256": source_sha,
                "policy_profile_sha256": prof_sha,
            }

        grammar, fence_start, fence_end, body_text = fences[0]
        parsed_cfg = _parse_policy_control_block(body_text)

        spans = []
        for s_byte, e_byte in ((0, fence_start), (fence_end, len(raw_bytes))):
            if e_byte > s_byte and raw_bytes[s_byte:e_byte].strip():
                spans.append(
                    {
                        "start_byte": s_byte,
                        "end_byte": e_byte,
                        "sha256": hashlib.sha256(raw_bytes[s_byte:e_byte]).hexdigest(),
                    }
                )

        # Branch A: Native AKOÚŌ JSON envelope (`{"grammar": "akouo/listening-controls/v1", "controls": [...]}`)
        is_akouo_envelope = (
            grammar == "listening-controls-v1"
            and parsed_cfg.get("grammar") == AKOUO_LISTENING_CONTROLS_GRAMMAR
        )
        if is_akouo_envelope:
            if set(parsed_cfg) - {"grammar", "controls", "context"} or not isinstance(
                parsed_cfg.get("controls"), list
            ):
                raise ValueError("Invalid explicit AKOÚŌ listening-controls-v1 envelope")
            controls = deepcopy(parsed_cfg["controls"])
            context_cfg = deepcopy(
                parsed_cfg.get("context", {"policy": "full", "max_bytes": DEFAULT_CONTEXT_BYTES})
            )
            # Validate controls & context via bundled listening-profile schema rules.
            synthetic_profile = {
                "contract": "akouo/listening-profile/v1",
                "profile_ref": "sha256:" + ("0" * 64),
                "sha256": "0" * 64,
                "revision_ref": "akouo:inline:v1",
                "document_sha256": source_sha,
                "document_record_sha256": source_sha,
                "parser": AKOUO_LISTENING_CONTROLS_GRAMMAR,
                "controls": controls,
                "commitment_spans": [
                    {
                        "commitment_ref": f"akouo:inline:v1:commitment:{i}",
                        "range": {"start": sp["start_byte"], "end": sp["end_byte"]},
                        "sha256": sp["sha256"],
                    }
                    for i, sp in enumerate(spans)
                ],
                "context": context_cfg,
            }
            prof_errors = contract_errors("listening-profile", synthetic_profile, schemas_dir=schemas_dir)
            if prof_errors:
                raise ValueError("; ".join(prof_errors))
            cids = [c["control_id"] for c in controls]
            if len(cids) != len(set(cids)):
                raise ValueError("Duplicate control_id in AKOÚŌ listening-controls-v1 envelope")
            for control in controls:
                _control_shape(control)

            resolved_pid = _check_str(
                policy_id if policy_id is not None else f"akouo:policy:{source_sha[:16]}",
                "policy_id",
                min_len=1,
                max_len=256,
            )
            compiled_constraints = _compile_akouo_controls_to_constraints(controls)
            if constraints is not None:
                compiled_constraints = _merge_constraints(compiled_constraints, constraints)

            policy_doc = {
                "schema": AUDITUM_POLICY_SCHEMA,
                "policy_id": resolved_pid,
                "source_grammar": "listening-controls-v1",
                "source_document_sha256": source_sha,
                "constraints": compiled_constraints,
                "ext": {
                    AKOUO_AUDITUM_PROFILE_ID: {
                        "parser": AKOUO_LISTENING_CONTROLS_GRAMMAR,
                        "context": context_cfg,
                        "controls": controls,
                        "content_included": False,
                    }
                },
            }
            if policy_version is not None:
                policy_doc["policy_version"] = _check_str(policy_version, "policy_version", min_len=1, max_len=64)
            if spans:
                policy_doc["commitment_spans"] = spans
            _validate_policy_doc(policy_doc)
            prof_sha = _sha256_jcs_hex(policy_doc)
            return {
                "policy": policy_doc,
                "policy_id": resolved_pid,
                "source_document_sha256": source_sha,
                "policy_profile_sha256": prof_sha,
            }

        # Branch B: Auditum-native `auditum-policy-v1` or YAML/JSON `listening-controls-v1` block
        parsed_pid, parsed_ver, compiled_constraints = _normalize_auditum_constraints(parsed_cfg, grammar)
        if constraints is not None:
            compiled_constraints = _merge_constraints(compiled_constraints, constraints)
        resolved_pid = _check_str(
            policy_id or parsed_pid or f"policy:{source_sha[:16]}",
            "policy_id",
            min_len=1,
            max_len=256,
        )
        resolved_ver = policy_version if policy_version is not None else parsed_ver
        policy_doc = {
            "schema": AUDITUM_POLICY_SCHEMA,
            "policy_id": resolved_pid,
            "source_grammar": grammar,
            "source_document_sha256": source_sha,
            "constraints": compiled_constraints,
        }
        if resolved_ver is not None:
            policy_doc["policy_version"] = _check_str(resolved_ver, "policy_version", min_len=1, max_len=64)
        if spans:
            policy_doc["commitment_spans"] = spans

        _validate_policy_doc(policy_doc)
        prof_sha = _sha256_jcs_hex(policy_doc)
        return {
            "policy": policy_doc,
            "policy_id": resolved_pid,
            "source_document_sha256": source_sha,
            "policy_profile_sha256": prof_sha,
        }

    raise ValueError(
        "profile_or_markdown: expected an akouo/listening-profile/v1 dict, LISTENING.md str/bytes, or Path"
    )


# ---------------------------------------------------------------------------
# Governance route_decision bridge (Coded Silence)
# ---------------------------------------------------------------------------

def route_decision_to_governance_layer(
    decision: Mapping[str, Any],
    *,
    parent_ids: Sequence[str],
    created_at: str | None = None,
    authority: str | None = None,
    mode_chain: Sequence[str] | None = None,
    claim_permissions: Mapping[str, Any] | None = None,
    policy_sha256: str | None = None,
    policy_layer_id: str | None = None,
    control_ids: Sequence[str] | None = None,
    rules_applied: Sequence[str] | None = None,
    schemas_dir: Path | None = None,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Map an AKOÚŌ ``route-decision`` (or ``akouo/agent-route/v0.1`` result) to an Auditum ``governance`` (``route_decision``) layer."""
    if not isinstance(decision, Mapping):
        raise ValueError("decision: expected AKOÚŌ route-decision or agent-route result object")

    route_meta: dict[str, Any] | None = None
    inferred_mode_chain: Sequence[str] | None = mode_chain
    inferred_claim_perms: Mapping[str, Any] | None = claim_permissions

    if decision.get("contract") == "akouo/agent-route/v0.1":
        route_errors = contract_errors("agent-route-result", dict(decision), schemas_dir=schemas_dir)
        if route_errors:
            raise ValueError("decision: " + "; ".join(route_errors))
        inner_decision = decision["decision"]
        if inferred_mode_chain is None:
            inferred_mode_chain = decision["mode_chain"]
        if inferred_claim_perms is None:
            perms_copy = {k: bool(v) for k, v in decision["claim_permissions"].items()}
            perms_copy["heard_allowed"] = False
            inferred_claim_perms = perms_copy
        route_meta = {
            "route_contract": decision["contract"],
            "request_id": decision["request"]["request_id"],
            "profile": decision["request"]["profile"],
        }
    else:
        inner_decision = dict(decision)
        dec_errors = contract_errors("route-decision", inner_decision, schemas_dir=schemas_dir)
        if dec_errors:
            raise ValueError("decision: " + "; ".join(dec_errors))

    validated_parents = _check_sha256_ref_list(parent_ids, "parent_ids", min_items=1)
    resolved_created_at = _check_rfc3339_utc(
        created_at if created_at is not None else inner_decision["decided_at"],
        "created_at",
    )
    resolved_authority = _check_str(
        authority if authority is not None else inner_decision["authority"]["actor"],
        "authority",
        min_len=1,
        max_len=512,
    )
    gate = _check_str(inner_decision["gate"], "decision.gate", min_len=1, max_len=128)
    outcome = inner_decision["outcome"]
    if outcome not in _VALID_ROUTE_OUTCOMES:
        raise ValueError(f"decision.outcome: unsupported outcome {outcome!r}")
    subject = _check_str(inner_decision["subject"], "decision.subject", min_len=1, max_len=512)
    reason = _check_str(inner_decision["reason"], "decision.reason", min_len=1, max_len=2048)

    auth_obj = inner_decision["authority"]
    authority_details: dict[str, Any] = {
        "mode": auth_obj["mode"],
        "actor": auth_obj["actor"],
        "requires_confirmation": bool(auth_obj["requires_confirmation"]),
        "reversible": bool(auth_obj["reversible"]),
    }
    if auth_obj.get("covenant_ref") is not None:
        authority_details["covenant_ref"] = auth_obj["covenant_ref"]
    if auth_obj.get("granted_by") is not None:
        authority_details["granted_by"] = auth_obj["granted_by"]

    akouo_ext: dict[str, Any] = {
        "contract": "akouo/route-decision/v1",
        "decision_id": inner_decision["id"],
        "decided_at": inner_decision["decided_at"],
        "authority_details": authority_details,
    }
    if inner_decision.get("receipt_ref") is not None:
        akouo_ext["receipt_ref"] = inner_decision["receipt_ref"]
    if inner_decision.get("count") is not None:
        akouo_ext["count"] = inner_decision["count"]
    if route_meta is not None:
        akouo_ext.update(route_meta)

    layer: dict[str, Any] = {
        "schema": AUDITUM_LAYER_SCHEMA,
        "kind": "governance",
        "subtype": "route_decision",
        "parent_ids": validated_parents,
        "created_at": resolved_created_at,
        "authority": resolved_authority,
        "gate": gate,
        "outcome": outcome,
        "subject": subject,
        "reason": reason,
        "content_included": False,
        "ext": {AKOUO_AUDITUM_PROFILE_ID: akouo_ext},
    }

    if inferred_mode_chain is not None:
        valid_modes = set(list_listening_modes(manifest_path=manifest_path))
        if isinstance(inferred_mode_chain, (str, bytes)) or not isinstance(inferred_mode_chain, Sequence):
            raise ValueError("mode_chain: expected non-empty sequence of AKOÚŌ listening modes")
        chain_list = list(inferred_mode_chain)
        if not chain_list:
            raise ValueError("mode_chain: must contain at least one listening mode")
        for idx, mode_id in enumerate(chain_list):
            if not isinstance(mode_id, str) or mode_id not in valid_modes:
                raise ValueError(f"mode_chain[{idx}]: unknown AKOÚŌ listening mode {mode_id!r}")
        layer["mode_chain"] = chain_list

    if inferred_claim_perms is not None:
        layer["claim_permissions"] = _validate_claim_permissions_dict(inferred_claim_perms)

    if policy_sha256 is not None:
        layer["policy_sha256"] = _check_sha256_hex(policy_sha256, "policy_sha256")
    if policy_layer_id is not None:
        layer["policy_layer_id"] = _check_sha256_ref(policy_layer_id, "policy_layer_id")
    if control_ids is not None:
        layer["control_ids"] = _check_unique_str_list(control_ids, "control_ids", min_len=1, max_len=128)
    if rules_applied is not None:
        layer["rules_applied"] = _check_unique_str_list(
            rules_applied, "rules_applied", min_len=1, max_len=256
        )
    raw_note = inner_decision.get("note")
    if isinstance(raw_note, str) and raw_note:
        layer["note"] = _check_str(raw_note, "decision.note", min_len=1, max_len=2048)

    _validate_with_optional_auditum(layer)
    return layer


# ---------------------------------------------------------------------------
# Tier 2 auditum.acoulogy/1 bridge (plural_listening vs. ear_swarm)
# ---------------------------------------------------------------------------

def _infer_influence_relation(effect: str, default_relation: str) -> str:
    low = effect.strip().lower()
    if low in _VALID_INFLUENCE_RELATIONS:
        return low
    if any(tok in low for tok in ("re-listen", "relisten", "re_listen", "revisit", "second pass")):
        return "re_listened_by"
    if any(tok in low for tok in ("critiq", "contest", "disput", "challeng", "corrected", "corrects", "correcting")):
        return "critiqued_by"
    if any(tok in low for tok in ("calibrat", "tun", "apertur", "align", "band")):
        return "calibrated_by"
    if any(tok in low for tok in ("rout", "dispatch", "handoff", "redirect", "gate")):
        return "routed_to"
    if any(tok in low for tok in ("inform", "context", "prior", "memory", "lineage")):
        return "informed_by"
    return default_relation


def _validate_acoulogy_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("acoulogy: expected object")
    if nonfinite(payload):
        raise ValueError("acoulogy: numbers must be finite")
    unknown = set(payload) - _VALID_ACOULOGY_TOP_KEYS
    if unknown:
        raise ValueError("acoulogy: unsupported keys: " + ", ".join(sorted(unknown)))
    if "schema" in payload and payload["schema"] != AUDITUM_ACOULOGY_SCHEMA:
        raise ValueError(f"acoulogy.schema: expected {AUDITUM_ACOULOGY_SCHEMA!r}")

    if "clocks" in payload:
        clocks = payload["clocks"]
        if not isinstance(clocks, list):
            raise ValueError("acoulogy.clocks: expected list")
        for idx, clk in enumerate(clocks):
            if (
                not isinstance(clk, dict)
                or set(clk) - {"clock_id", "domain", "rate_hz", "resolution_ms", "source", "drift_note"}
                or "clock_id" not in clk
                or "domain" not in clk
            ):
                raise ValueError(f"acoulogy.clocks[{idx}]: invalid clock object")
            _check_str(clk["clock_id"], f"acoulogy.clocks[{idx}].clock_id", min_len=1, max_len=128)
            if clk["domain"] not in _VALID_ACOULOGY_CLOCK_DOMAINS:
                raise ValueError(f"acoulogy.clocks[{idx}].domain: invalid domain {clk['domain']!r}")
            for nk in ("rate_hz", "resolution_ms"):
                if nk in clk and (not _is_number(clk[nk]) or clk[nk] <= 0):
                    raise ValueError(f"acoulogy.clocks[{idx}].{nk}: expected > 0")
            if "source" in clk:
                _check_str(clk["source"], f"acoulogy.clocks[{idx}].source", min_len=1, max_len=256)
            if "drift_note" in clk:
                _check_str(clk["drift_note"], f"acoulogy.clocks[{idx}].drift_note", min_len=0, max_len=1024)

    if "apertures" in payload:
        aps = payload["apertures"]
        if not isinstance(aps, list):
            raise ValueError("acoulogy.apertures: expected list")
        for idx, ap in enumerate(aps):
            if (
                not isinstance(ap, dict)
                or set(ap)
                - {"aperture_id", "kind", "range_hz", "window_ms", "dynamic_range_db", "description", "blind_spots"}
                or "kind" not in ap
            ):
                raise ValueError(f"acoulogy.apertures[{idx}]: invalid aperture object")
            if ap["kind"] not in _VALID_APERTURE_KINDS:
                raise ValueError(f"acoulogy.apertures[{idx}].kind: invalid kind {ap['kind']!r}")
            if "aperture_id" in ap:
                _check_str(ap["aperture_id"], f"acoulogy.apertures[{idx}].aperture_id", min_len=1, max_len=128)
            if "range_hz" in ap:
                _check_number_pair(ap["range_hz"], f"acoulogy.apertures[{idx}].range_hz", nonnegative=True)
            if "window_ms" in ap:
                _check_number_pair(ap["window_ms"], f"acoulogy.apertures[{idx}].window_ms", nonnegative=True)
            if "dynamic_range_db" in ap:
                _check_number_pair(
                    ap["dynamic_range_db"], f"acoulogy.apertures[{idx}].dynamic_range_db", nonnegative=False
                )
            if "description" in ap:
                _check_str(ap["description"], f"acoulogy.apertures[{idx}].description", min_len=0, max_len=1024)
            if "blind_spots" in ap:
                _check_unique_str_list(ap["blind_spots"], f"acoulogy.apertures[{idx}].blind_spots", min_len=1, max_len=512)

    if "mediations" in payload:
        med = payload["mediations"]
        if not isinstance(med, dict) or (set(med) - _VALID_MEDIATION_AXES):
            raise ValueError("acoulogy.mediations: expected object with valid 6-axis mediation keys")
        for axis, text in med.items():
            _check_str(text, f"acoulogy.mediations.{axis}", min_len=1, max_len=1024)

    if "risks" in payload:
        risks = payload["risks"]
        if not isinstance(risks, dict) or (set(risks) - _VALID_RISK_AXES):
            raise ValueError("acoulogy.risks: expected object with valid 6-axis risk keys")
        for axis, rval in risks.items():
            if not isinstance(rval, dict) or (set(rval) - {"level", "note"}) or "level" not in rval:
                raise ValueError(f"acoulogy.risks.{axis}: invalid riskAssessment object")
            if rval["level"] not in _VALID_RISK_LEVELS:
                raise ValueError(f"acoulogy.risks.{axis}.level: invalid level {rval['level']!r}")
            if "note" in rval:
                _check_str(rval["note"], f"acoulogy.risks.{axis}.note", min_len=0, max_len=1024)

    if "alternative_readings" in payload:
        ars = payload["alternative_readings"]
        if not isinstance(ars, list):
            raise ValueError("acoulogy.alternative_readings: expected list")
        for idx, ar in enumerate(ars):
            if (
                not isinstance(ar, dict)
                or set(ar) - {"reading_id", "summary", "basis", "mode_id", "confidence", "layer_id"}
                or "summary" not in ar
            ):
                raise ValueError(f"acoulogy.alternative_readings[{idx}]: invalid reading object")
            _check_str(ar["summary"], f"acoulogy.alternative_readings[{idx}].summary", min_len=1, max_len=2048)
            if "reading_id" in ar:
                _check_str(ar["reading_id"], f"acoulogy.alternative_readings[{idx}].reading_id", min_len=1, max_len=128)
            if "basis" in ar and ar["basis"] not in _VALID_READING_BASES:
                raise ValueError(f"acoulogy.alternative_readings[{idx}].basis: invalid basis")
            if "mode_id" in ar:
                _check_str(ar["mode_id"], f"acoulogy.alternative_readings[{idx}].mode_id", min_len=1, max_len=128)
            if "confidence" in ar and (not _is_number(ar["confidence"]) or not (0 <= ar["confidence"] <= 1)):
                raise ValueError(f"acoulogy.alternative_readings[{idx}].confidence: expected 0..1")
            if "layer_id" in ar:
                _check_sha256_ref(ar["layer_id"], f"acoulogy.alternative_readings[{idx}].layer_id")

    if "morphology" in payload:
        morph = payload["morphology"]
        m_keys = {
            "mass",
            "dynamic_profile",
            "harmonic_timbre",
            "grain",
            "allure",
            "motion_growth",
            "spectral_space",
            "onset_continuant_termination",
            "notes",
        }
        if not isinstance(morph, dict) or (set(morph) - m_keys):
            raise ValueError("acoulogy.morphology: invalid morphology object")
        if "mass" in morph and morph["mass"] not in _VALID_MORPHOLOGY_MASSES:
            raise ValueError(f"acoulogy.morphology.mass: invalid mass {morph['mass']!r}")
        for mk, lim in (
            ("dynamic_profile", 128),
            ("harmonic_timbre", 256),
            ("grain", 128),
            ("allure", 128),
            ("motion_growth", 256),
            ("spectral_space", 256),
        ):
            if mk in morph:
                _check_str(morph[mk], f"acoulogy.morphology.{mk}", min_len=1, max_len=lim)
        if "notes" in morph:
            _check_str(morph["notes"], "acoulogy.morphology.notes", min_len=0, max_len=2048)
        if "onset_continuant_termination" in morph:
            oct_obj = morph["onset_continuant_termination"]
            if not isinstance(oct_obj, dict) or (set(oct_obj) - {"onset", "continuant", "termination"}):
                raise ValueError("acoulogy.morphology.onset_continuant_termination: invalid object")
            for ok, ov in oct_obj.items():
                _check_str(ov, f"acoulogy.morphology.onset_continuant_termination.{ok}", min_len=0, max_len=256)

    if "figurative" in payload:
        fig = payload["figurative"]
        if not isinstance(fig, dict) or (
            set(fig) - {"present", "figure_ground", "rhetorical_codes", "visual_association", "notes"}
        ):
            raise ValueError("acoulogy.figurative: invalid object")
        if "present" in fig and not isinstance(fig["present"], bool):
            raise ValueError("acoulogy.figurative.present: expected boolean")
        if "rhetorical_codes" in fig:
            _check_unique_str_list(fig["rhetorical_codes"], "acoulogy.figurative.rhetorical_codes", min_len=1, max_len=128)
        for fk, lim in (("figure_ground", 512), ("visual_association", 512), ("notes", 2048)):
            if fk in fig:
                _check_str(fig[fk], f"acoulogy.figurative.{fk}", min_len=0, max_len=lim)

    if "ergo_auditory" in payload:
        ergo = payload["ergo_auditory"]
        if not isinstance(ergo, dict) or (
            set(ergo) - {"feedback_loop", "coupled_action", "instrument_body_link", "latency_ms", "notes"}
        ):
            raise ValueError("acoulogy.ergo_auditory: invalid object")
        if "feedback_loop" in ergo and not isinstance(ergo["feedback_loop"], bool):
            raise ValueError("acoulogy.ergo_auditory.feedback_loop: expected boolean")
        if "latency_ms" in ergo and (not _is_number(ergo["latency_ms"]) or ergo["latency_ms"] < 0):
            raise ValueError("acoulogy.ergo_auditory.latency_ms: expected >= 0")
        for ek, lim in (("coupled_action", 512), ("instrument_body_link", 512), ("notes", 2048)):
            if ek in ergo:
                _check_str(ergo[ek], f"acoulogy.ergo_auditory.{ek}", min_len=0, max_len=lim)

    if "ensemble" in payload:
        ens = payload["ensemble"]
        e_keys = {
            "kind",
            "participant_layer_ids",
            "influence_edges",
            "permissions_preserved",
            "disagreements_preserved",
            "dissolution_rule",
        }
        if not isinstance(ens, dict) or (set(ens) - e_keys):
            raise ValueError("acoulogy.ensemble: invalid object")
        if ens.get("kind") not in ("plural_listening", "ear_swarm"):
            raise ValueError("acoulogy.ensemble.kind: expected 'plural_listening' or 'ear_swarm'")
        _check_sha256_ref_list(
            ens.get("participant_layer_ids"), "acoulogy.ensemble.participant_layer_ids", min_items=1
        )
        if not isinstance(ens.get("permissions_preserved"), bool):
            raise ValueError("acoulogy.ensemble.permissions_preserved: expected boolean")
        if not isinstance(ens.get("disagreements_preserved"), bool):
            raise ValueError("acoulogy.ensemble.disagreements_preserved: expected boolean")
        if "dissolution_rule" in ens:
            _check_str(ens["dissolution_rule"], "acoulogy.ensemble.dissolution_rule", min_len=1, max_len=1024)
        edges = ens.get("influence_edges")
        if ens["kind"] == "ear_swarm":
            if not isinstance(edges, list) or len(edges) < 1:
                raise ValueError("acoulogy.ensemble: ear_swarm requires at least one influence_edge")
        if edges is not None:
            if not isinstance(edges, list):
                raise ValueError("acoulogy.ensemble.influence_edges: expected list")
            for idx, edge in enumerate(edges):
                if (
                    not isinstance(edge, dict)
                    or set(edge) - {"from_layer_id", "to_layer_id", "relation", "note"}
                    or not {"from_layer_id", "to_layer_id", "relation"} <= set(edge)
                ):
                    raise ValueError(f"acoulogy.ensemble.influence_edges[{idx}]: invalid edge")
                src = _check_sha256_ref(edge["from_layer_id"], f"influence_edges[{idx}].from_layer_id")
                dst = _check_sha256_ref(edge["to_layer_id"], f"influence_edges[{idx}].to_layer_id")
                if src == dst:
                    raise ValueError(f"acoulogy.ensemble.influence_edges[{idx}]: cannot self-reference")
                if edge["relation"] not in _VALID_INFLUENCE_RELATIONS:
                    raise ValueError(
                        f"acoulogy.ensemble.influence_edges[{idx}].relation: invalid {edge['relation']!r}"
                    )
                if "note" in edge:
                    _check_str(edge["note"], f"influence_edges[{idx}].note", min_len=0, max_len=1024)

    if "cross_scale_relations" in payload:
        rels = payload["cross_scale_relations"]
        if not isinstance(rels, list):
            raise ValueError("acoulogy.cross_scale_relations: expected list")
        for idx, rel in enumerate(rels):
            if (
                not isinstance(rel, dict)
                or set(rel) - {"from_scale", "to_scale", "relation", "from_tier", "to_tier", "time_range_ms", "note"}
                or not {"from_scale", "to_scale", "relation"} <= set(rel)
            ):
                raise ValueError(f"acoulogy.cross_scale_relations[{idx}]: invalid relation")
            if rel["from_scale"] not in _VALID_AUDITORY_SCALES or rel["to_scale"] not in _VALID_AUDITORY_SCALES:
                raise ValueError(f"acoulogy.cross_scale_relations[{idx}]: invalid auditory scale")
            _check_str(rel["relation"], f"acoulogy.cross_scale_relations[{idx}].relation", min_len=1, max_len=128)
            for tk in ("from_tier", "to_tier"):
                if tk in rel:
                    _check_str(rel[tk], f"acoulogy.cross_scale_relations[{idx}].{tk}", min_len=1, max_len=128)
            if "time_range_ms" in rel:
                _check_number_pair(
                    rel["time_range_ms"], f"acoulogy.cross_scale_relations[{idx}].time_range_ms", nonnegative=True
                )
            if "note" in rel:
                _check_str(rel["note"], f"acoulogy.cross_scale_relations[{idx}].note", min_len=0, max_len=1024)

    if "human_projections" in payload:
        hps = payload["human_projections"]
        if not isinstance(hps, list):
            raise ValueError("acoulogy.human_projections: expected list")
        for idx, hp in enumerate(hps):
            if (
                not isinstance(hp, dict)
                or set(hp)
                - {"kind", "source_feature_sha256", "transform_description", "losses", "not_direct_human_hearing", "note"}
                or not {"kind", "transform_description"} <= set(hp)
            ):
                raise ValueError(f"acoulogy.human_projections[{idx}]: invalid projection")
            if hp["kind"] not in _VALID_HUMAN_PROJECTION_KINDS:
                raise ValueError(f"acoulogy.human_projections[{idx}].kind: invalid kind")
            _check_str(
                hp["transform_description"],
                f"acoulogy.human_projections[{idx}].transform_description",
                min_len=1,
                max_len=1024,
            )
            if "source_feature_sha256" in hp:
                _check_sha256_hex(
                    hp["source_feature_sha256"],
                    f"acoulogy.human_projections[{idx}].source_feature_sha256",
                )
            if "losses" in hp:
                if not isinstance(hp["losses"], list):
                    raise ValueError(f"acoulogy.human_projections[{idx}].losses: expected list")
                for lidx, loss in enumerate(hp["losses"]):
                    _check_str(loss, f"acoulogy.human_projections[{idx}].losses[{lidx}]", min_len=1, max_len=256)
            if "not_direct_human_hearing" in hp and hp["not_direct_human_hearing"] is not True:
                raise ValueError(f"acoulogy.human_projections[{idx}].not_direct_human_hearing: must be True")
            if "note" in hp:
                _check_str(hp["note"], f"acoulogy.human_projections[{idx}].note", min_len=0, max_len=1024)

    _validate_acoulogy_with_optional_auditum(payload)
    return payload


def ensemble_to_acoulogy_extension(
    ensemble: Mapping[str, Any],
    *,
    pass_layer_ids: Mapping[str, str],
    relation_map: Mapping[tuple[str, str], str] | None = None,
    default_relation: str = "informed_by",
    clocks: Sequence[dict[str, Any]] | None = None,
    apertures: Sequence[dict[str, Any]] | None = None,
    mediations: Mapping[str, str] | None = None,
    risks: Mapping[str, Mapping[str, Any]] | None = None,
    alternative_readings: Sequence[dict[str, Any]] | None = None,
    morphology: Mapping[str, Any] | None = None,
    figurative: Mapping[str, Any] | None = None,
    ergo_auditory: Mapping[str, Any] | None = None,
    cross_scale_relations: Sequence[dict[str, Any]] | None = None,
    human_projections: Sequence[dict[str, Any]] | None = None,
    schemas_dir: Path | None = None,
) -> dict[str, Any]:
    """Map a validated AKOÚŌ ``ensemble`` into a schema-valid ``auditum.acoulogy/1`` payload."""
    if not isinstance(ensemble, Mapping):
        raise ValueError("ensemble: expected AKOÚŌ ensemble object")
    ens_dict = dict(ensemble)
    ens_errors = contract_errors("ensemble", ens_dict, schemas_dir=schemas_dir)
    if ens_errors:
        raise ValueError("ensemble: " + "; ".join(ens_errors))

    if not isinstance(pass_layer_ids, Mapping):
        raise ValueError("pass_layer_ids: expected mapping from listening_pass_id to sha256:<hex> layer ID")
    if default_relation not in _VALID_INFLUENCE_RELATIONS:
        raise ValueError(f"default_relation: unsupported influence relation {default_relation!r}")

    pass_ids = list(ens_dict["listening_pass_ids"])
    participant_layer_ids: list[str] = []
    seen_layer_ids: set[str] = set()
    resolved_pass_layers: dict[str, str] = {}
    for pass_id in pass_ids:
        if pass_id not in pass_layer_ids:
            raise ValueError(f"pass_layer_ids: missing layer mapping for listening_pass_id {pass_id!r}")
        lid = _check_sha256_ref(pass_layer_ids[pass_id], f"pass_layer_ids[{pass_id!r}]")
        if lid in seen_layer_ids:
            raise ValueError(
                f"pass_layer_ids: distinct listening passes cannot alias the same layer_id {lid!r}"
            )
        seen_layer_ids.add(lid)
        resolved_pass_layers[pass_id] = lid
        participant_layer_ids.append(lid)

    mapped_edges: list[dict[str, Any]] = []
    for idx, edge in enumerate(ens_dict["influence_edges"]):
        src_pass = edge["from_pass_id"]
        dst_pass = edge["to_pass_id"]
        if src_pass not in resolved_pass_layers:
            raise ValueError(
                f"ensemble.influence_edges[{idx}].from_pass_id: {src_pass!r} not in listening_pass_ids"
            )
        if dst_pass not in resolved_pass_layers:
            raise ValueError(
                f"ensemble.influence_edges[{idx}].to_pass_id: {dst_pass!r} not in listening_pass_ids"
            )
        if src_pass == dst_pass:
            raise ValueError(f"ensemble.influence_edges[{idx}]: self-referencing pass {src_pass!r}")
        effect = _check_str(edge["effect"], f"ensemble.influence_edges[{idx}].effect", min_len=1, max_len=1024)
        if relation_map is not None and (src_pass, dst_pass) in relation_map:
            relation = relation_map[(src_pass, dst_pass)]
            if relation not in _VALID_INFLUENCE_RELATIONS:
                raise ValueError(f"relation_map[({src_pass!r}, {dst_pass!r})]: invalid relation {relation!r}")
        else:
            relation = _infer_influence_relation(effect, default_relation)
        mapped_edges.append(
            {
                "from_layer_id": resolved_pass_layers[src_pass],
                "to_layer_id": resolved_pass_layers[dst_pass],
                "relation": relation,
                "note": effect,
            }
        )

    acoulogy_ensemble: dict[str, Any] = {
        "kind": ens_dict["kind"],
        "participant_layer_ids": participant_layer_ids,
        "permissions_preserved": bool(ens_dict["permissions_preserved"]),
        "disagreements_preserved": bool(ens_dict["disagreements_preserved"]),
        "dissolution_rule": _check_str(
            ens_dict["dissolution_rule"], "ensemble.dissolution_rule", min_len=1, max_len=1024
        ),
    }
    if mapped_edges:
        acoulogy_ensemble["influence_edges"] = mapped_edges

    payload: dict[str, Any] = {
        "schema": AUDITUM_ACOULOGY_SCHEMA,
        "ensemble": acoulogy_ensemble,
    }
    if clocks is not None:
        payload["clocks"] = deepcopy(list(clocks))
    if apertures is not None:
        payload["apertures"] = deepcopy(list(apertures))
    if mediations is not None:
        payload["mediations"] = deepcopy(dict(mediations))
    if risks is not None:
        payload["risks"] = deepcopy({k: dict(v) for k, v in risks.items()})
    if alternative_readings is not None:
        payload["alternative_readings"] = deepcopy(list(alternative_readings))
    if morphology is not None:
        payload["morphology"] = deepcopy(dict(morphology))
    if figurative is not None:
        payload["figurative"] = deepcopy(dict(figurative))
    if ergo_auditory is not None:
        payload["ergo_auditory"] = deepcopy(dict(ergo_auditory))
    if cross_scale_relations is not None:
        payload["cross_scale_relations"] = deepcopy(list(cross_scale_relations))
    if human_projections is not None:
        proj_list: list[dict[str, Any]] = []
        for hp in human_projections:
            hp_copy = deepcopy(dict(hp))
            hp_copy.setdefault("not_direct_human_hearing", True)
            proj_list.append(hp_copy)
        payload["human_projections"] = proj_list

    return _validate_acoulogy_payload(payload)


# ---------------------------------------------------------------------------
# Route validation & observation layer bridge
# ---------------------------------------------------------------------------

def _validate_route(route: Any, *, schemas_dir: Path | None = None) -> tuple[str, dict[str, Any]]:
    if not isinstance(route, dict):
        raise ValueError("route: expected route result object")
    contract = route.get("contract")
    if contract == "akouo/agent-route/v0.1":
        errors = contract_errors("agent-route-result", route, schemas_dir=schemas_dir)
    elif contract == "akouo/representation-route/v1":
        errors = contract_errors("representation-route-result", route, schemas_dir=schemas_dir)
    else:
        raise ValueError(f"route: unsupported route contract {contract!r}")
    if errors:
        raise ValueError("route: " + "; ".join(errors))
    if route["decision"]["outcome"] != "proceed":
        raise ValueError("route: decision outcome is not 'proceed'")
    return contract, route


def agent_report_to_observation_layer(
    report: dict[str, Any],
    *,
    parent_ids: Sequence[str],
    created_at: str,
    listening_mode: str | None = None,
    mode_frame: Mapping[str, Any] | None = None,
    mode_role: str | None = None,
    media_ref: str | None = None,
    time_basis: str = "unanchored",
    sonic_register: str | None = None,
    auditory_scales: Sequence[str] | None = None,
    clock_domain: str | None = None,
    evidence_level: str | None = None,
    orientation_sha256: str | None = None,
    policy_layer_ids: Sequence[str] | None = None,
    must_include_undetermined: bool | None = None,
    tier_categories: Mapping[str, str] | None = None,
    route: dict[str, Any] | None = None,
    context_policy: str | None = None,
    context_layer_ids: Sequence[str] | None = None,
    report_of_layer_ids: Sequence[str] | None = None,
    input_rendition: dict[str, Any] | None = None,
    apparatus: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    listening_profile: dict[str, Any] | None = None,
    reading_convention: dict[str, Any] | None = None,
    measurement_refs: Sequence[str] | None = None,
    listener_type: str = "model",
    listener_label: str | None = None,
    listener_role: str | None = None,
    summary: str | None = None,
    acoulogy_ext: Mapping[str, Any] | None = None,
    schemas_dir: Path | None = None,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Convert a validated ``akouo/agent-report/v0.1`` into an ``auditum.layer/1`` observation layer."""
    report_errors = agent_report_errors(report, schemas_dir=schemas_dir)
    if report_errors:
        raise ValueError("; ".join(report_errors))

    validated_parents = _check_sha256_ref_list(parent_ids, "parent_ids", min_items=1)
    validated_created_at = _check_rfc3339_utc(created_at, "created_at")

    if time_basis not in _VALID_TIME_BASES:
        raise ValueError(f"time_basis: unsupported value {time_basis!r}")
    if media_ref is not None:
        if not isinstance(media_ref, str) or not _MEDIA_REF_RE.fullmatch(media_ref):
            raise ValueError(f"media_ref: invalid Auditum media reference {media_ref!r}")
    elif time_basis in ("media_offset_ms", "media_sample"):
        raise ValueError(f"media_ref is required when time_basis is {time_basis!r}")

    if listener_type not in _VALID_LISTENER_TYPES:
        raise ValueError(f"listener_type: unsupported actor type {listener_type!r}")
    listener: dict[str, Any] = {
        "type": listener_type,
        "id": _check_str(report["listener_id"], "listener_id", min_len=1, max_len=512),
    }
    if listener_label is not None:
        listener["label"] = _check_str(listener_label, "listener_label", min_len=1, max_len=256)
    if listener_role is not None:
        listener["role"] = _check_str(listener_role, "listener_role", min_len=1, max_len=128)

    validated_measurement_refs: list[str] | None = None
    if measurement_refs is not None:
        if (
            isinstance(measurement_refs, (str, bytes))
            or not isinstance(measurement_refs, Sequence)
            or any(not isinstance(ref, str) or not ref for ref in measurement_refs)
        ):
            raise ValueError("measurement_refs: expected a sequence of nonempty strings")
        validated_measurement_refs = list(measurement_refs)

    route_contract: str | None = None
    validated_route: dict[str, Any] | None = None
    if route is not None:
        route_contract, validated_route = _validate_route(route, schemas_dir=schemas_dir)
        if route_contract == "akouo/agent-route/v0.1":
            binding_errors = agent_route_report_errors(
                report,
                validated_route,
                measurement_refs=validated_measurement_refs,
                schemas_dir=schemas_dir,
            )
            if binding_errors:
                raise ValueError("route binding: " + "; ".join(binding_errors))

    valid_modes = set(list_listening_modes(manifest_path=manifest_path))
    effective_mode = listening_mode
    if effective_mode is None and route_contract == "akouo/representation-route/v1" and validated_route is not None:
        effective_mode = validated_route["request"]["mode"]
    if effective_mode is not None:
        if not isinstance(effective_mode, str) or effective_mode not in valid_modes:
            raise ValueError(f"listening_mode: unknown AKOÚŌ listening mode {effective_mode!r}")

    # Resolve structured mode_frame alongside listening_mode.
    resolved_mode_frame: dict[str, Any] | None = None
    if mode_frame is not None:
        resolved_mode_frame = _validate_mode_frame(mode_frame)
        if effective_mode is not None:
            expected_family = MODE_TO_ACOULOGICAL_FAMILY[effective_mode]
            if resolved_mode_frame["family"] != expected_family:
                raise ValueError(
                    f"mode_frame.family {resolved_mode_frame['family']!r} conflicts with "
                    f"listening_mode {effective_mode!r} (expected {expected_family!r})"
                )
            if "mode_id" in resolved_mode_frame and resolved_mode_frame["mode_id"] != effective_mode:
                raise ValueError(
                    f"mode_frame.mode_id {resolved_mode_frame['mode_id']!r} conflicts with "
                    f"listening_mode {effective_mode!r}"
                )
            resolved_mode_frame.setdefault("mode_id", effective_mode)
            resolved_mode_frame.setdefault("skill_ref", f"{CONTRACT}/skills/{effective_mode}")
            if mode_role is not None:
                if mode_role not in _VALID_MODE_FRAME_ROLES:
                    raise ValueError(f"mode_role: unsupported role {mode_role!r}")
                resolved_mode_frame["role"] = mode_role
            elif "role" not in resolved_mode_frame:
                resolved_mode_frame["role"] = _infer_mode_role(
                    effective_mode,
                    route_contract=route_contract,
                    validated_route=validated_route,
                )
    elif effective_mode is not None:
        resolved_role = (
            mode_role
            if mode_role is not None
            else _infer_mode_role(
                effective_mode,
                route_contract=route_contract,
                validated_route=validated_route,
            )
        )
        resolved_mode_frame = listening_mode_to_mode_frame(
            effective_mode,
            role=resolved_role,
            manifest_path=manifest_path,
        )
    elif mode_role is not None:
        raise ValueError("mode_role requires listening_mode or mode_frame")

    # Enforce claim permissions; akouo/agent-report/v0.1 never permits heard claims.
    if must_include_undetermined is not None and not isinstance(must_include_undetermined, bool):
        raise ValueError("must_include_undetermined: expected boolean")

    if validated_route is not None:
        route_perms = validated_route["claim_permissions"]
        claim_permissions: dict[str, bool] = {
            key: bool(route_perms[key]) for key in _CLAIM_PERMISSION_KEYS
        }
        claim_permissions["heard_allowed"] = False
        effective_must_undetermined = (
            bool(route_perms["must_include_undetermined"])
            if must_include_undetermined is None
            else (bool(route_perms["must_include_undetermined"]) or must_include_undetermined)
        )
        claim_permissions["must_include_undetermined"] = effective_must_undetermined
    else:
        claim_permissions = {"heard_allowed": False}
        effective_must_undetermined = bool(must_include_undetermined) if must_include_undetermined is not None else False
        if must_include_undetermined is not None:
            claim_permissions["must_include_undetermined"] = effective_must_undetermined

    # Resolve second-report targets and target_kind consistently.
    validated_report_of_layers: list[str] = []
    if report_of_layer_ids is not None:
        validated_report_of_layers = _check_sha256_ref_list(
            report_of_layer_ids, "report_of_layer_ids", min_items=0
        )
    has_report_of_refs = bool(report["report_of_refs"])
    is_second_report_route = (
        route_contract == "akouo/agent-route/v0.1"
        and validated_route is not None
        and validated_route["request"]["profile"] == "second_report"
    )
    if route_contract == "akouo/representation-route/v1":
        if validated_report_of_layers:
            raise ValueError(
                "report_of_layer_ids is not permitted for an akouo/representation-route/v1 route"
            )
        if has_report_of_refs:
            raise ValueError(
                "report_of_refs must be empty for an akouo/representation-route/v1 route"
            )
        target_kind = "representation"
    elif has_report_of_refs or is_second_report_route:
        if not validated_report_of_layers:
            raise ValueError(
                "report_of_layer_ids is required when report_of_refs is non-empty or route profile is 'second_report'"
            )
        target_kind = "layer"
    else:
        if validated_report_of_layers:
            raise ValueError(
                "report_of_layer_ids requires non-empty report_of_refs on the agent report"
            )
        target_kind = "media"

    # Resolve context_policy and context_layer_ids.
    validated_context_layers: list[str] = []
    if context_layer_ids is not None:
        validated_context_layers = _check_sha256_ref_list(
            context_layer_ids, "context_layer_ids", min_items=0
        )
    if context_policy is not None:
        if context_policy not in _VALID_CONTEXT_POLICIES:
            raise ValueError(f"context_policy: unsupported value {context_policy!r}")
        if context_policy == "independent" and validated_context_layers:
            raise ValueError("context_layer_ids must be empty when context_policy is 'independent'")
        if context_policy == "informed" and not validated_context_layers:
            raise ValueError("context_layer_ids must be non-empty when context_policy is 'informed'")

    # Resolve optional policy_layer_ids (Merklized ancestor policy proofs).
    validated_policy_layers: list[str] = []
    if policy_layer_ids is not None:
        validated_policy_layers = _check_sha256_ref_list(
            policy_layer_ids, "policy_layer_ids", min_items=0
        )

    # Resolve digest-only orientation metadata without inlining prose.
    profile_orientation: dict[str, Any] | None = None
    if listening_profile is not None:
        profile_orientation = _coerce_listening_profile(listening_profile, schemas_dir=schemas_dir)
    resolved_orientation_sha256: str | None = None
    if orientation_sha256 is not None:
        resolved_orientation_sha256 = _check_sha256_hex(orientation_sha256, "orientation_sha256")
        if (
            profile_orientation is not None
            and profile_orientation["orientation_sha256"] != resolved_orientation_sha256
        ):
            raise ValueError("orientation_sha256 conflicts with listening_profile document_sha256")
    elif profile_orientation is not None:
        resolved_orientation_sha256 = profile_orientation["orientation_sha256"]

    # Resolve reading_convention (explicit or unambiguous single convention on representation-route/v1).
    resolved_convention: dict[str, str] | None = None
    if reading_convention is not None:
        resolved_convention = _validate_reading_convention(reading_convention)
    elif route_contract == "akouo/representation-route/v1" and validated_route is not None:
        conventions = validated_route["capabilities"]["conventions"]
        if len(conventions) == 1:
            resolved_convention = _validate_reading_convention(conventions[0])

    # Validate optional input_rendition / apparatus / telemetry early so inferences use validated objects.
    validated_rendition = _validate_input_rendition(input_rendition) if input_rendition is not None else None
    validated_apparatus = _validate_apparatus(apparatus) if apparatus is not None else None
    validated_telemetry = _validate_telemetry(telemetry) if telemetry is not None else None

    # Resolve v1.0-draft3 sonic_register, auditory_scales, clock_domain, and evidence_level.
    if sonic_register is not None:
        if not isinstance(sonic_register, str) or sonic_register not in _VALID_SONIC_REGISTERS:
            raise ValueError(f"sonic_register: unsupported value {sonic_register!r}")
        resolved_sonic_register = sonic_register
    else:
        resolved_sonic_register = _infer_sonic_register(
            target_kind=target_kind,
            effective_mode=effective_mode,
            input_rendition=validated_rendition,
            report=report,
        )

    if auditory_scales is not None:
        resolved_auditory_scales = _check_unique_str_list(
            auditory_scales,
            "auditory_scales",
            min_items=1,
            allowed=_VALID_AUDITORY_SCALES,
        )
    else:
        resolved_auditory_scales = _infer_auditory_scales(
            target_kind=target_kind,
            effective_mode=effective_mode,
            input_rendition=validated_rendition,
            report=report,
        )

    resolved_clock_domain: str | None = None
    if clock_domain is not None:
        if not isinstance(clock_domain, str) or clock_domain not in _VALID_CLOCK_DOMAINS:
            raise ValueError(f"clock_domain: unsupported value {clock_domain!r}")
        resolved_clock_domain = clock_domain

    if evidence_level is not None:
        if not isinstance(evidence_level, str) or evidence_level not in _VALID_EVIDENCE_LEVELS:
            raise ValueError(f"evidence_level: unsupported value {evidence_level!r}")
        if evidence_level == "direct_perceptual":
            raise ValueError(
                "evidence_level: 'direct_perceptual' is not permitted for akouo/agent-report/v0.1 (heard_allowed is False)"
            )
        resolved_evidence_level = evidence_level
    else:
        resolved_evidence_level = _infer_evidence_level(target_kind=target_kind, report=report)

    validated_tier_category_overrides: dict[str, str] = {}
    if tier_categories is not None:
        if not isinstance(tier_categories, Mapping):
            raise ValueError("tier_categories: expected mapping from tier name to canonical category")
        for tname, tcat in tier_categories.items():
            _check_str(tname, "tier_categories key", min_len=1, max_len=128)
            if not isinstance(tcat, str) or tcat not in _VALID_TIER_CATEGORIES:
                raise ValueError(f"tier_categories[{tname!r}]: unsupported tier category {tcat!r}")
            validated_tier_category_overrides[tname] = tcat

    # Map features into namespace-grouped, categorized Auditum tiers.
    tiers_by_name: dict[str, list[dict[str, Any]]] = {}
    feature_claims: list[dict[str, Any]] = []
    for feature in report["features"]:
        category = feature["category"]
        if category != "undetermined" and claim_permissions.get(f"{category}_allowed") is False:
            raise ValueError(
                f"features/{feature['feature_id']}: category {category!r} disallowed by claim_permissions"
            )
        tier_name = _check_str(feature["namespace"], "feature.namespace", min_len=1, max_len=128)
        label = _check_str(feature["name"], "feature.name", min_len=1, max_len=1024)
        claim = feature["claim"]
        fval = feature["value"]
        vstatus = fval["status"]

        event: dict[str, Any] = {
            "label": label,
            "value_status": vstatus,
            "confidence_kind": "not_provided",
            "basis": category,
        }
        if vstatus == "known":
            event["value"] = deepcopy(fval["value"])
            event["unit"] = _check_str(fval["unit"], "feature.value.unit", min_len=1, max_len=64)
        elif vstatus in _ABSENT_VALUE_STATUSES:
            event["absence_reason"] = _check_str(
                fval["reason"], "feature.value.reason", min_len=1, max_len=1024
            )
        else:
            raise ValueError(f"feature.value.status: unsupported value {vstatus!r}")

        window = claim.get("time_range")
        if window is not None and time_basis == "media_offset_ms":
            start_ms = _seconds_to_ms(window["start_s"])
            end_ms = _seconds_to_ms(window["end_s"])
            if start_ms > end_ms:
                raise ValueError(f"features/{feature['feature_id']}: time_range end precedes start")
            event["start_ms"] = start_ms
            event["end_ms"] = end_ms

        statement = claim.get("statement")
        if isinstance(statement, str) and statement:
            event["notes"] = _check_str(statement, "feature.claim.statement", min_len=1, max_len=4096)

        tiers_by_name.setdefault(tier_name, []).append(event)

        claim_meta: dict[str, Any] = {
            "feature_id": feature["feature_id"],
            "namespace": tier_name,
            "name": label,
            "claim_id": claim["claim_id"],
            "confidence": claim["confidence"],
            "source": claim["source"],
            "evidence_refs": list(claim["evidence_refs"]),
        }
        if window is not None:
            claim_meta["time_range"] = {"start_s": window["start_s"], "end_s": window["end_s"]}
        feature_claims.append(claim_meta)

    limits = [
        _check_str(item, f"limitations[{idx}]", min_len=1, max_len=1024)
        for idx, item in enumerate(report["limitations"])
    ]

    tiers: list[dict[str, Any]] = []
    for name, events in tiers_by_name.items():
        if effective_must_undetermined:
            non_undet = [ev for ev in events if ev.get("basis") != "undetermined"]
            undet = [ev for ev in events if ev.get("basis") == "undetermined"]
            if non_undet and undet:
                primary_cat = validated_tier_category_overrides.get(
                    name,
                    _classify_tier_category(name, non_undet, effective_mode=effective_mode),
                )
                tiers.append({"name": name, "category": primary_cat, "events": non_undet})
                undet_name = f"{name}.undetermined"
                if len(undet_name) > 128:
                    undet_name = f"{name[:115]}.undetermined"
                tiers.append({"name": undet_name, "category": "undetermined_limits", "events": undet})
                continue
            if undet and not non_undet:
                cat = validated_tier_category_overrides.get(name, "undetermined_limits")
                tiers.append({"name": name, "category": cat, "events": undet})
                continue
        tier_cat = validated_tier_category_overrides.get(
            name,
            _classify_tier_category(name, events, effective_mode=effective_mode),
        )
        tiers.append({"name": name, "category": tier_cat, "events": events})

    if effective_must_undetermined and not any(t.get("category") == "undetermined_limits" for t in tiers):
        tiers.append(
            {
                "name": "akouo.undetermined_limits",
                "category": "undetermined_limits",
                "events": [
                    {
                        "label": f"declared-limitation-{idx + 1}",
                        "value_status": "unknown",
                        "absence_reason": limit_text,
                        "confidence_kind": "not_provided",
                        "basis": "undetermined",
                    }
                    for idx, limit_text in enumerate(limits)
                ],
            }
        )

    akouo_ext: dict[str, Any] = {
        "contract": report["contract"],
        "report_id": report["report_id"],
        "listening_pass_id": report["listening_pass_id"],
        "subject_ref": report["subject_ref"],
        "input_refs": list(report["input_refs"]),
        "apparatus_ref": report["apparatus_ref"],
        "recipients": deepcopy(report["recipients"]),
        "report_of_refs": list(report["report_of_refs"]),
        "feature_claims": feature_claims,
    }
    if profile_orientation is not None:
        akouo_ext["listening_profile"] = profile_orientation
    if validated_route is not None and route_contract is not None:
        route_meta: dict[str, Any] = {
            "contract": route_contract,
            "decision_id": validated_route["decision"]["id"],
            "outcome": validated_route["decision"]["outcome"],
            "must_include_undetermined": bool(
                validated_route["claim_permissions"]["must_include_undetermined"]
            ),
        }
        if route_contract == "akouo/agent-route/v0.1":
            route_meta["profile"] = validated_route["request"]["profile"]
            route_meta["mode_chain"] = list(validated_route["mode_chain"])
        else:
            route_meta["intent"] = validated_route["request"]["intent"]
            route_meta["output_kind"] = validated_route["request"]["output_kind"]
            route_meta["record_ref"] = validated_route["record_ref"]
        akouo_ext["route"] = route_meta

    ext_map: dict[str, Any] = {AKOUO_AUDITUM_PROFILE_ID: akouo_ext}
    if acoulogy_ext is not None:
        ext_map[AUDITUM_ACOULOGY_PROFILE_ID] = _validate_acoulogy_payload(deepcopy(dict(acoulogy_ext)))

    layer: dict[str, Any] = {
        "schema": AUDITUM_LAYER_SCHEMA,
        "kind": "observation",
        "parent_ids": validated_parents,
        "created_at": validated_created_at,
        "listener": listener,
        "time_basis": time_basis,
        "sonic_register": resolved_sonic_register,
        "auditory_scales": resolved_auditory_scales,
        "evidence_level": resolved_evidence_level,
        "target_kind": target_kind,
        "claim_permissions": claim_permissions,
        "tiers": tiers,
        "limits": limits,
        "ext": ext_map,
    }
    if media_ref is not None:
        layer["media_ref"] = media_ref
    if effective_mode is not None:
        layer["listening_mode"] = effective_mode
    if resolved_mode_frame is not None:
        layer["mode_frame"] = resolved_mode_frame
    if resolved_clock_domain is not None:
        layer["clock_domain"] = resolved_clock_domain
    if resolved_convention is not None:
        layer["reading_convention"] = resolved_convention
    if resolved_orientation_sha256 is not None:
        layer["orientation_sha256"] = resolved_orientation_sha256
    if validated_policy_layers:
        layer["policy_layer_ids"] = validated_policy_layers
    if validated_report_of_layers:
        layer["report_of_layer_ids"] = validated_report_of_layers
    if context_policy is not None:
        layer["context_policy"] = context_policy
    if validated_context_layers:
        layer["context_layer_ids"] = validated_context_layers
    if validated_rendition is not None:
        layer["input_rendition"] = validated_rendition
    if validated_apparatus is not None:
        layer["apparatus"] = validated_apparatus
    if validated_telemetry is not None:
        layer["telemetry"] = validated_telemetry
    if summary is not None:
        layer["summary"] = _check_str(summary, "summary", min_len=0, max_len=8192)

    _validate_with_optional_auditum(layer)
    return layer


def observation_layer_to_akouo_summary(layer: dict[str, Any]) -> dict[str, Any]:
    """Extract structured AKOÚŌ mode, mode_frame, permissions, lineage, orientation, and feature statuses."""
    if not isinstance(layer, dict):
        raise ValueError("layer: expected Auditum layer object")
    if layer.get("schema") != AUDITUM_LAYER_SCHEMA:
        raise ValueError(f"layer.schema: expected {AUDITUM_LAYER_SCHEMA!r}")
    if layer.get("kind") != "observation":
        raise ValueError("layer.kind: expected 'observation'")
    tiers = layer.get("tiers")
    if not isinstance(tiers, list):
        raise ValueError("layer.tiers: expected list")

    ext_map = layer.get("ext")
    if ext_map is not None and not isinstance(ext_map, dict):
        raise ValueError("layer.ext: expected object")
    raw_akouo_ext = ext_map.get(AKOUO_AUDITUM_PROFILE_ID) if isinstance(ext_map, dict) else None
    if raw_akouo_ext is not None and not isinstance(raw_akouo_ext, dict):
        raise ValueError(f"layer.ext[{AKOUO_AUDITUM_PROFILE_ID!r}]: expected object")
    akouo_ext = raw_akouo_ext or {}

    listening_profile = akouo_ext.get("listening_profile")
    profile_copy = deepcopy(listening_profile) if isinstance(listening_profile, dict) else None
    orientation_sha256 = layer.get("orientation_sha256")
    if orientation_sha256 is None and profile_copy is not None:
        orientation_sha256 = profile_copy.get("orientation_sha256")

    raw_report_layers = layer.get("report_of_layer_ids", [])
    if not isinstance(raw_report_layers, list):
        raise ValueError("layer.report_of_layer_ids: expected list")
    report_of_layer_ids = list(raw_report_layers)

    raw_report_refs = akouo_ext.get("report_of_refs", [])
    if not isinstance(raw_report_refs, list):
        raise ValueError("ext.report_of_refs: expected list")
    report_of_refs = list(raw_report_refs)

    raw_context_layers = layer.get("context_layer_ids", [])
    if not isinstance(raw_context_layers, list):
        raise ValueError("layer.context_layer_ids: expected list")

    raw_policy_layers = layer.get("policy_layer_ids", [])
    if not isinstance(raw_policy_layers, list):
        raise ValueError("layer.policy_layer_ids: expected list")

    raw_limits = layer.get("limits", [])
    if not isinstance(raw_limits, list):
        raise ValueError("layer.limits: expected list")

    raw_mode_frame = layer.get("mode_frame")
    if raw_mode_frame is not None and not isinstance(raw_mode_frame, dict):
        raise ValueError("layer.mode_frame: expected object")
    mode_frame_copy = deepcopy(raw_mode_frame) if isinstance(raw_mode_frame, dict) else None

    raw_scales = layer.get("auditory_scales", [])
    if not isinstance(raw_scales, list):
        raise ValueError("layer.auditory_scales: expected list")

    feature_statuses: list[dict[str, Any]] = []
    status_counts: dict[str, int] = {}
    tier_categories: dict[str, str | None] = {}
    for tier in tiers:
        if not isinstance(tier, dict) or not isinstance(tier.get("events"), list):
            raise ValueError("layer.tiers: invalid tier structure")
        tier_name = tier.get("name")
        tier_cat = tier.get("category")
        if isinstance(tier_name, str):
            tier_categories[tier_name] = tier_cat
        for event in tier["events"]:
            if not isinstance(event, dict) or "label" not in event:
                raise ValueError("layer.tiers: invalid tierEvent structure")
            vstatus = event.get("value_status")
            if isinstance(vstatus, str):
                status_counts[vstatus] = status_counts.get(vstatus, 0) + 1
            feature_statuses.append({
                "tier": tier_name,
                "tier_category": tier_cat,
                "label": event["label"],
                "basis": event.get("basis"),
                "value_status": vstatus,
                "has_value": "value" in event,
                "unit": event.get("unit"),
                "absence_reason": event.get("absence_reason"),
            })

    raw_perms = layer.get("claim_permissions")
    if raw_perms is not None and not isinstance(raw_perms, dict):
        raise ValueError("layer.claim_permissions: expected object")
    claim_permissions = deepcopy(raw_perms) if isinstance(raw_perms, dict) else {}
    raw_conv = layer.get("reading_convention")
    if raw_conv is not None and not isinstance(raw_conv, dict):
        raise ValueError("layer.reading_convention: expected object")
    reading_convention = deepcopy(raw_conv) if isinstance(raw_conv, dict) else None

    return {
        "profile_id": AKOUO_AUDITUM_PROFILE_ID if akouo_ext else None,
        "contract": akouo_ext.get("contract"),
        "report_id": akouo_ext.get("report_id"),
        "listening_pass_id": akouo_ext.get("listening_pass_id"),
        "subject_ref": akouo_ext.get("subject_ref"),
        "apparatus_ref": akouo_ext.get("apparatus_ref"),
        "listening_mode": layer.get("listening_mode"),
        "mode_frame": mode_frame_copy,
        "acoulogical_family": mode_frame_copy.get("family") if mode_frame_copy is not None else None,
        "sonic_register": layer.get("sonic_register"),
        "auditory_scales": list(raw_scales),
        "evidence_level": layer.get("evidence_level"),
        "target_kind": layer.get("target_kind"),
        "time_basis": layer.get("time_basis"),
        "reading_convention": reading_convention,
        "claim_permissions": claim_permissions,
        "is_second_report": bool(
            layer.get("target_kind") == "layer" or report_of_layer_ids or report_of_refs
        ),
        "report_of_layer_ids": report_of_layer_ids,
        "report_of_refs": report_of_refs,
        "context_policy": layer.get("context_policy"),
        "context_layer_ids": list(raw_context_layers),
        "policy_layer_ids": list(raw_policy_layers),
        "orientation_sha256": orientation_sha256,
        "listening_profile": profile_copy,
        "tier_categories": tier_categories,
        "feature_statuses": feature_statuses,
        "feature_status_counts": status_counts,
        "limits": list(raw_limits),
    }


__all__ = [
    "ACOULOGICAL_FAMILIES",
    "AKOUO_AUDITUM_PROFILE_ID",
    "AUDITUM_ACOULOGY_PROFILE_ID",
    "AUDITUM_ACOULOGY_SCHEMA",
    "AUDITUM_LAYER_SCHEMA",
    "AUDITUM_POLICY_SCHEMA",
    "CANONICAL_TIER_CATEGORIES",
    "MODE_TO_ACOULOGICAL_FAMILY",
    "agent_report_to_observation_layer",
    "ensemble_to_acoulogy_extension",
    "list_listening_modes",
    "listening_mode_to_mode_frame",
    "listening_profile_orientation",
    "listening_profile_to_auditum_policy",
    "observation_layer_to_akouo_summary",
    "route_decision_to_governance_layer",
]
