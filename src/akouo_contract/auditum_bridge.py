"""Bridge between AKOÚŌ structured listening contracts and Auditum Record v1 layers.

Translates validated ``akouo/agent-report/v0.1`` reports, optional route plans,
and ``akouo/listening-profile/v1`` digests into schema-valid ``auditum.layer/1``
``observation`` layers under the ``org.sonicfieldlabs.akouo/1`` profile.

This module validates AKOÚŌ inputs offline against bundled schemas and keeps
``auditum`` optional at runtime. It performs no model execution and never
inlines raw ``LISTENING.md`` prose.
"""
from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
import re
from typing import Any

from . import load_manifest
from .agent_report import agent_report_errors
from .agent_routes import agent_route_report_errors
from .validation import contract_errors, nonfinite

AKOUO_AUDITUM_PROFILE_ID = "org.sonicfieldlabs.akouo/1"
AUDITUM_LAYER_SCHEMA = "auditum.layer/1"

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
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

_MAX_SAFE_INT = 9007199254740991
_VALID_TIME_BASES = frozenset({"media_offset_ms", "utc_iso", "unanchored"})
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
_APPARATUS_ALLOWED_KEYS = frozenset(_APPARATUS_STRING_LIMITS) | _APPARATUS_SHA256_KEYS | {"aperture_hz"}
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


def _check_sha256_hex(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
        raise ValueError(f"{name}: expected 64-character lowercase hex SHA-256 digest")
    return value


def _check_profile_ref(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_REF_RE.fullmatch(value):
        raise ValueError(f"{name}: expected sha256:<64 lowercase hex> profile digest reference")
    return value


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


def _seconds_to_ms(seconds: int | float) -> int | float:
    ms = round(float(seconds) * 1000.0, 6)
    return int(ms) if ms.is_integer() else ms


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


def list_listening_modes(*, manifest_path: Path | None = None) -> list[str]:
    """Return the canonical list of AKOÚŌ listening mode skill IDs from akouo.manifest.json."""
    if manifest_path is not None:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    else:
        manifest = load_manifest()
    return [skill["id"] for skill in manifest["skills"] if skill.get("kind") == "mode"]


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
    media_ref: str | None = None,
    time_basis: str = "unanchored",
    orientation_sha256: str | None = None,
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
    summary: str | None = None,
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
    elif time_basis == "media_offset_ms":
        raise ValueError("media_ref is required when time_basis is 'media_offset_ms'")

    if listener_type not in _VALID_LISTENER_TYPES:
        raise ValueError(f"listener_type: unsupported actor type {listener_type!r}")
    listener: dict[str, Any] = {
        "type": listener_type,
        "id": _check_str(report["listener_id"], "listener_id", min_len=1, max_len=512),
    }
    if listener_label is not None:
        listener["label"] = _check_str(listener_label, "listener_label", min_len=1, max_len=256)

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

    # Enforce claim permissions; akouo/agent-report/v0.1 never permits heard claims.
    if validated_route is not None:
        route_perms = validated_route["claim_permissions"]
        claim_permissions: dict[str, bool] = {
            key: bool(route_perms[key]) for key in _CLAIM_PERMISSION_KEYS
        }
        claim_permissions["heard_allowed"] = False
    else:
        claim_permissions = {"heard_allowed": False}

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

    # Map features into namespace-grouped Auditum tiers.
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

    tiers = [{"name": name, "events": events} for name, events in tiers_by_name.items()]
    limits = [
        _check_str(item, f"limitations[{idx}]", min_len=1, max_len=1024)
        for idx, item in enumerate(report["limitations"])
    ]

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

    layer: dict[str, Any] = {
        "schema": AUDITUM_LAYER_SCHEMA,
        "kind": "observation",
        "parent_ids": validated_parents,
        "created_at": validated_created_at,
        "listener": listener,
        "time_basis": time_basis,
        "target_kind": target_kind,
        "claim_permissions": claim_permissions,
        "tiers": tiers,
        "limits": limits,
        "ext": {AKOUO_AUDITUM_PROFILE_ID: akouo_ext},
    }
    if media_ref is not None:
        layer["media_ref"] = media_ref
    if effective_mode is not None:
        layer["listening_mode"] = effective_mode
    if resolved_convention is not None:
        layer["reading_convention"] = resolved_convention
    if resolved_orientation_sha256 is not None:
        layer["orientation_sha256"] = resolved_orientation_sha256
    if validated_report_of_layers:
        layer["report_of_layer_ids"] = validated_report_of_layers
    if context_policy is not None:
        layer["context_policy"] = context_policy
    if validated_context_layers:
        layer["context_layer_ids"] = validated_context_layers
    if input_rendition is not None:
        layer["input_rendition"] = _validate_input_rendition(input_rendition)
    if apparatus is not None:
        layer["apparatus"] = _validate_apparatus(apparatus)
    if telemetry is not None:
        layer["telemetry"] = _validate_telemetry(telemetry)
    if summary is not None:
        layer["summary"] = _check_str(summary, "summary", min_len=0, max_len=8192)

    _validate_with_optional_auditum(layer)
    return layer


def observation_layer_to_akouo_summary(layer: dict[str, Any]) -> dict[str, Any]:
    """Extract structured AKOÚŌ mode, permissions, lineage, orientation, and feature statuses."""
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

    raw_limits = layer.get("limits", [])
    if not isinstance(raw_limits, list):
        raise ValueError("layer.limits: expected list")

    feature_statuses: list[dict[str, Any]] = []
    status_counts: dict[str, int] = {}
    for tier in tiers:
        if not isinstance(tier, dict) or not isinstance(tier.get("events"), list):
            raise ValueError("layer.tiers: invalid tier structure")
        tier_name = tier.get("name")
        for event in tier["events"]:
            if not isinstance(event, dict) or "label" not in event:
                raise ValueError("layer.tiers: invalid tierEvent structure")
            vstatus = event.get("value_status")
            if isinstance(vstatus, str):
                status_counts[vstatus] = status_counts.get(vstatus, 0) + 1
            feature_statuses.append({
                "tier": tier_name,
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
        "orientation_sha256": orientation_sha256,
        "listening_profile": profile_copy,
        "feature_statuses": feature_statuses,
        "feature_status_counts": status_counts,
        "limits": list(raw_limits),
    }


__all__ = [
    "AKOUO_AUDITUM_PROFILE_ID",
    "AUDITUM_LAYER_SCHEMA",
    "agent_report_to_observation_layer",
    "list_listening_modes",
    "listening_profile_orientation",
    "observation_layer_to_akouo_summary",
]
