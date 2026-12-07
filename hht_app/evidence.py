"""Normalized attribute evidence used for human review and safe recommendations."""
from __future__ import annotations
from typing import Any

CONFIDENCE_LEVELS = {"low", "medium", "high"}
ATTRIBUTE_KEYS = (
    "brand",
    "model",
    "material",
    "madeIn",
    "style",
    "theme",
    "vintage",
    "size",
    "color",
    "type",
    "pattern",
    "measurements",
    "serialNumber",
)
ATTRIBUTE_ALIASES = {"material": "mat", "vintage": "vin", "pattern": "pat"}
UNCONFIRMED_VALUES = {"", "not visible", "unknown", "n/a", "n/a - bag", "n/a - footwear", "none"}


def has_confirmed_value(value: Any) -> bool:
    return str(value or "").strip().casefold() not in UNCONFIRMED_VALUES

def _extract_photo_metadata(meta_source: Any) -> dict[str, Any]:
    if not isinstance(meta_source, dict):
        return {}
    extra: dict[str, Any] = {}
    for key in (
        "sourcePhotoId",
        "sourcePhotoIndex",
        "sourcePhotoFilename",
        "sourceType",
        "alternativeValue",
    ):
        val = meta_source.get(key)
        if val not in (None, ""):
            extra[key] = val
    if meta_source.get("sourcePhotoIndex") is None and meta_source.get("photoIndex") is not None:
        extra["sourcePhotoIndex"] = meta_source["photoIndex"]
    if "uncertain" in meta_source:
        extra["uncertain"] = bool(meta_source["uncertain"])
    if "needsConfirmation" in meta_source:
        extra["needsConfirmation"] = bool(meta_source["needsConfirmation"])
    return extra


def _evidence_entry(
    key: str,
    raw_value: Any,
    value: Any,
    *,
    source: str,
    default_evidence: str,
    field_meta: Any = None,
) -> dict[str, Any]:
    meta_dict = field_meta if isinstance(field_meta, dict) else {}
    raw_dict = raw_value if isinstance(raw_value, dict) else {}
    confidence = str(raw_dict.get("confidence") or meta_dict.get("confidence") or "medium")
    if confidence not in CONFIDENCE_LEVELS:
        confidence = "medium"
    evidence = raw_dict.get("evidence") or meta_dict.get("evidence") or default_evidence
    reviewed = bool(raw_dict.get("reviewed", meta_dict.get("reviewed", False)))
    entry: dict[str, Any] = {
        "value": str(value).strip(),
        "confidence": confidence,
        "source": source,
        "evidence": str(evidence)[:300],
        "reviewed": reviewed,
    }
    entry.update(_extract_photo_metadata(meta_dict))
    entry.update(_extract_photo_metadata(raw_dict))
    if not entry.get("evidence") and key:
        entry["evidence"] = default_evidence
    return entry


def normalize_evidence(
    raw: Any,
    *,
    source: str = "unknown",
    default_evidence: str = "",
    field_evidence: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return result
    fe_map = field_evidence if isinstance(field_evidence, dict) else {}
    for key in ATTRIBUTE_KEYS:
        alias = ATTRIBUTE_ALIASES.get(key, key)
        raw_key = key if key in raw else alias
        raw_value = raw.get(raw_key)
        value = raw_value.get("value") if isinstance(raw_value, dict) else raw_value
        if not has_confirmed_value(value):
            continue
        field_meta = fe_map.get(key) or fe_map.get(alias)
        result[key] = _evidence_entry(
            key,
            raw_value,
            value,
            source=source,
            default_evidence=default_evidence,
            field_meta=field_meta,
        )
    return result

def evidence_for_listing(item: dict[str, Any]) -> dict[str, dict[str, Any]]:
    stored = item.get("attributeEvidence")
    if isinstance(stored, dict) and stored:
        return stored
    result = {}
    for key in ATTRIBUTE_KEYS:
        value = item.get(key) or item.get(ATTRIBUTE_ALIASES.get(key, key))
        if has_confirmed_value(value):
            result[key] = {
                "value": str(value),
                "confidence": "medium",
                "source": item.get("evidenceSource", "import"),
                "evidence": "Imported listing field; seller confirmation recommended.",
                "reviewed": False,
            }
    return result

def evidence_summary(item: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"field": key, **value} for key, value in evidence_for_listing(item).items()]
