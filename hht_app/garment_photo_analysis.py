"""Grouped garment photo analysis: tag OCR, specifics, condition issues, and photo attribution.

Designed to run through HHTCatalog's existing worker and hosted vision providers
with zero runtime dependency on a permanent Brev GPU.
"""
from __future__ import annotations

import base64
from io import BytesIO
import json
import re
from typing import Any

from PIL import Image, ImageEnhance, ImageOps, UnidentifiedImageError

from .evidence import CONFIDENCE_LEVELS, has_confirmed_value

_NON_VALUE_SET = frozenset({"", "not visible", "unknown", "n/a", "none", "n/a - bag", "n/a - footwear"})

_ROLE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("tag_label", ("tag", "label", "care", "size", "rn", "fabric", "content", "collar", "neck", "wash", "inside")),
    ("condition_detail", ("flaw", "stain", "hole", "defect", "wear", "scuff", "tear", "damage", "pill", "fade", "rip", "mark")),
    ("measurement", ("measure", "ruler", "tape", "pit", "chest", "inseam", "waist", "length", "sleeve")),
    ("back", ("back", "rear")),
    ("front", ("front", "cover", "main")),
    ("detail", ("detail", "closeup", "close_up", "pocket", "cuff", "hem", "zipper", "button", "hardware", "logo", "crest")),
)

_SPECIFIC_ASPECT_PAIRS: tuple[tuple[str, str], ...] = (
    ("brand", "Brand"),
    ("model", "Model"),
    ("type", "Type"),
    ("style", "Style"),
    ("theme", "Theme"),
    ("dept", "Department"),
    ("size", "Size"),
    ("color", "Color"),
    ("mat", "Material"),
    ("pat", "Pattern"),
    ("slv", "Sleeve Length"),
    ("nk", "Neckline"),
    ("sea", "Season"),
    ("occ", "Occasion"),
    ("st", "Size Type"),
    ("vin", "Vintage"),
    ("madeIn", "Country/Region of Manufacture"),
)

_FIELD_ALIASES: dict[str, str] = {
    "brand": "brand",
    "model": "model",
    "size": "size",
    "color": "color",
    "department": "dept",
    "dept": "dept",
    "type": "type",
    "style": "style",
    "theme": "theme",
    "material": "mat",
    "mat": "mat",
    "fabric": "mat",
    "pattern": "pat",
    "pat": "pat",
    "sleevelength": "slv",
    "slv": "slv",
    "neckline": "nk",
    "nk": "nk",
    "season": "sea",
    "sea": "sea",
    "occasion": "occ",
    "occ": "occ",
    "sizetype": "st",
    "st": "st",
    "vintage": "vin",
    "vin": "vin",
    "madein": "madeIn",
    "countryoforigin": "madeIn",
    "countryregionofmanufacture": "madeIn",
    "serialnumber": "serialNumber",
    "rn": "serialNumber",
    "measurements": "measurements",
    "condition": "cnote",
    "conditionnote": "cnote",
    "cnote": "cnote",
    "category": "cat",
    "cat": "cat",
}

_KEY_UNCERTAINTY_FIELDS = frozenset({"brand", "model", "size", "mat", "madeIn", "vin", "cid", "cat"})
_VALID_SOURCE_TYPES = frozenset({"tag_text", "observed_visual", "inferred"})
_VALID_SEVERITIES = frozenset({"minor", "moderate", "major"})

_FIBER_STOP = r"(?:Made|Hecho|Fabriq\w*|RN|CA|WPL|Size|Style|Tag|Wash|Care|Machine|Hand|Dry|Do|Imported|USA|China|Italy|Mexico|Vietnam|Bangladesh)"
_FIBER_ITEM = (
    r"\d{1,3}%\s*(?:Organic\s+|Recycled\s+|Virgin\s+|Merino\s+|Pima\s+|Supima\s+|Combed\s+|Faux\s+|Genuine\s+)?"
    rf"(?!{_FIBER_STOP}\b)[A-Za-z]{{3,16}}(?:-[A-Za-z]{{2,14}})?"
    rf"(?:\s+(?!{_FIBER_STOP}\b)(?:Wool|Cotton|Silk|Leather|Down|Linen|Nylon|Rayon|Blend))?"
)
_FIBER_RE = re.compile(rf"\b{_FIBER_ITEM}(?:\s*/\s*{_FIBER_ITEM})*\b", re.I)
_MADE_IN_RE = re.compile(
    r"\b(?:Made\s+in|Hecho\s+en|Fabriq[uü]e?\s+en)\s+([A-Z][A-Za-z.\s-]{1,24}?)"
    r"(?=[,;.\n]|$|\s+(?:RN|CA|WPL|Style|Size|Tag|Wash|Care|Machine|Hand|Dry|100%|\d+%))",
    re.I,
)
_RN_CA_RE = re.compile(r"\b((?:RN|CA|WPL)\s*#?\s*\d{4,7})\b", re.I)
_EXPLICIT_SIZE_RE = re.compile(
    r"\b(?:Size|Tag\s*Size)\s*[:#-]?\s*(XS|S|M|L|XL|XXL|2XL|3XL|4XL|One\s*Size|\d{1,2}(?:\.\d)?(?:\s*[Ww]\s*x\s*\d{1,2}\s*[Ll])?)\b",
    re.I,
)
_BARE_SIZE_TOKEN_RE = re.compile(r"\b(XXS|XS|S|M|L|XL|XXL|2XL|3XL|One\s*Size)\b")


def _clean_text(value: Any, limit: int = 240) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _is_usable_value(value: Any) -> bool:
    return has_confirmed_value(value) and _clean_text(value).casefold() not in _NON_VALUE_SET


def _infer_filename_role(filename: str, *, is_cover: bool = False, position: int = 0) -> str:
    lowered = str(filename or "").casefold()
    for role, keywords in _ROLE_KEYWORDS:
        if any(token in lowered for token in keywords):
            return role
    if is_cover or position == 0:
        return "front"
    return "overview"


def _image_meta(image: Any, idx: int) -> dict[str, Any]:
    if isinstance(image, dict):
        filename = str(image.get("filename") or image.get("originalFilename") or f"photo_{idx + 1}.jpg")
        photo_id = str(image.get("photoId") or image.get("id") or "")
        position = int(image.get("position") if image.get("position") is not None else idx)
        is_cover = bool(image.get("isCover", idx == 0))
    else:
        filename = str(getattr(image, "filename", "") or f"photo_{idx + 1}.jpg")
        photo_id = str(getattr(image, "photo_id", "") or "")
        pos_val = getattr(image, "position", None)
        position = int(pos_val if pos_val is not None else idx)
        is_cover = bool(getattr(image, "is_cover", idx == 0))
    return {
        "photoIndex": idx + 1,
        "photoId": photo_id,
        "filename": filename[:180],
        "position": position,
        "isCover": is_cover,
        "roleHint": _infer_filename_role(filename, is_cover=is_cover, position=position),
    }


def build_photo_manifest(images: list[Any]) -> list[dict[str, Any]]:
    """Build a 1-based canonical manifest describing all grouped photos in an item."""
    return [_image_meta(image, idx) for idx, image in enumerate(images or [])]


def select_photos_for_primary_pass(
    images: list[Any], max_images: int
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Select up to max_images prioritizing cover + tag/label + condition/detail photos."""
    manifest = build_photo_manifest(images)
    if len(images) <= max_images or max_images <= 0:
        return list(images), manifest

    chosen: list[int] = []
    cover_idx = next((i for i, m in enumerate(manifest) if m["isCover"]), 0)
    chosen.append(cover_idx)

    for preferred_role in ("tag_label", "condition_detail", "measurement", "back", "detail"):
        if len(chosen) >= max_images:
            break
        match = next((i for i, m in enumerate(manifest) if i not in chosen and m["roleHint"] == preferred_role), None)
        if match is not None:
            chosen.append(match)

    for i in range(len(images)):
        if len(chosen) >= max_images:
            break
        if i not in chosen:
            chosen.append(i)

    chosen.sort()
    return [images[i] for i in chosen], [manifest[i] for i in chosen]


def _tag_or_detail_indices(manifest: list[dict[str, Any]], first_pass: dict[str, Any]) -> list[int]:
    indices: list[int] = []
    for role_entry in (first_pass.get("photoRoles") or []):
        if not isinstance(role_entry, dict):
            continue
        role = str(role_entry.get("role") or "").casefold()
        if role in {"tag_label", "condition_detail", "measurement", "detail"}:
            pidx = _parse_photo_index(role_entry.get("photoIndex"), len(manifest))
            if pidx and (pidx - 1) not in indices:
                indices.append(pidx - 1)
    for i, entry in enumerate(manifest):
        if entry["roleHint"] in {"tag_label", "condition_detail", "measurement", "detail"} and i not in indices:
            indices.append(i)
    return indices


def select_photos_for_focus_pass(
    images: list[Any],
    first_pass: dict[str, Any] | None = None,
    *,
    max_images: int = 3,
    already_indices: set[int] | None = None,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Pick unanalyzed or tag/condition focus photos when Pass 1 leaves gaps or >3 photos."""
    if not images:
        return [], []
    manifest = build_photo_manifest(images)
    fp = first_pass if isinstance(first_pass, dict) else {}
    seen_one_based = set(already_indices or ())
    skipped_zero = [i for i in range(len(images)) if (i + 1) not in seen_one_based]

    missing_key = any(not _is_usable_value(fp.get(k)) for k in ("brand", "size", "mat", "madeIn"))
    lacks_tags = not bool(fp.get("tagReadings") or str(fp.get("labelOcr") or "").strip())
    has_uncertainty = bool(fp.get("uncertainFields"))
    if not skipped_zero and not (missing_key or lacks_tags or has_uncertainty):
        return [], []

    chosen: list[int] = []
    for idx in skipped_zero:
        if len(chosen) < max_images and idx not in chosen:
            chosen.append(idx)
    for idx in _tag_or_detail_indices(manifest, fp):
        if len(chosen) < max_images and idx not in chosen:
            chosen.append(idx)
    if not chosen and len(images) > 1:
        chosen = [len(images) - 1][:max_images]
    elif not chosen:
        chosen = [0]

    chosen.sort()
    return [images[i] for i in chosen], [manifest[i] for i in chosen]


def prepare_focus_image_data_url(image: Any, max_edge: int = 1280, quality: int = 85) -> str:
    """Encode an image at higher tag-readable detail with mild contrast/sharpness boost."""
    raw_bytes = getattr(image, "data", b"") if not isinstance(image, dict) else image.get("data", b"")
    fallback_url = getattr(image, "data_url", "") if not isinstance(image, dict) else ""
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        return fallback_url
    try:
        with Image.open(BytesIO(raw_bytes)) as src:
            img = ImageOps.exif_transpose(src)
            if img.mode not in {"RGB", "L"}:
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            img = ImageOps.autocontrast(img, cutoff=0.5)
            img = ImageEnhance.Sharpness(img).enhance(1.3)
            for edge, q in ((max_edge, quality), (960, 76), (768, 68)):
                copy = img.copy()
                copy.thumbnail((edge, edge))
                buf = BytesIO()
                copy.save(buf, format="JPEG", quality=q, optimize=True)
                data = buf.getvalue()
                if len(data) <= 850_000 or edge == 768:
                    return f"data:image/jpeg;base64,{base64.b64encode(data).decode('ascii')}"
    except (UnidentifiedImageError, OSError, ValueError):
        pass
    return fallback_url


def format_photo_manifest_prompt(manifest: list[dict[str, Any]]) -> str:
    lines = []
    for entry in manifest:
        flags = ["cover"] if entry.get("isCover") else []
        if entry.get("roleHint") and entry["roleHint"] != "overview":
            flags.append(f"hint={entry['roleHint']}")
        suffix = f" ({', '.join(flags)})" if flags else ""
        lines.append(f"- Photo #{entry['photoIndex']}: {entry['filename']}{suffix}")
    return "Grouped photos:\n" + "\n".join(lines)


def _compact_photo_list(manifest: list[dict[str, Any]]) -> str:
    items = [f"#{entry['photoIndex']}:{_clean_text(entry.get('filename') or '', 24)}" for entry in manifest[:5]]
    return "Photos: " + ", ".join(items)


def build_grouped_garment_prompt(
    base_prompt: str,
    manifest: list[dict[str, Any]],
    *,
    extra_instructions: str = "",
    compact: bool = False,
) -> str:
    if compact:
        addendum = (
            f"\n{_compact_photo_list(manifest)}\n"
            "When observed, optionally include tagReadings, conditionIssues, fieldEvidence, uncertainFields "
            "(cite 1-based photoIndex; set uncertain=true if unclear; never invent flaws)."
        )
        prefix = f"{base_prompt}\n{extra_instructions}" if extra_instructions else base_prompt
        return f"{prefix}{addendum}"

    manifest_text = format_photo_manifest_prompt(manifest)
    addendum = (
        "\nAdditional photo-grounded analysis requirements:\n"
        f"{manifest_text}\n"
        "Also include these optional structured keys in the same JSON object when observed:\n"
        "- photoRoles: [{photoIndex, role, summary}]\n"
        "- tagReadings: [{photoIndex, tagType, rawText, extractedFields, readability, confidence, uncertain}]\n"
        "- fieldEvidence: {<fieldName>: {value, photoIndex, sourceType ('tag_text'|'observed_visual'|'inferred'), confidence ('high'|'medium'|'low'), uncertain, evidence}}\n"
        "- conditionIssues: [{issue, category, location, severity ('minor'|'moderate'|'major'), photoIndex, evidence, confidence, uncertain}]\n"
        "- uncertainFields: [{field, value, photoIndex, reason}]\n"
        "Strict grounding rules: cite the exact 1-based photoIndex above for every tag, detail, or flaw. "
        "Transcribe readable tag text verbatim; mark partially readable or guessed values uncertain=true. "
        "Report visible wear/stains/holes/pilling/fading only if clearly seen; never invent flaws or hidden facts."
    )
    if extra_instructions:
        return f"{base_prompt}\n{extra_instructions}{addendum}"
    return f"{base_prompt}{addendum}"


def build_tag_condition_focus_prompt(
    manifest: list[dict[str, Any]], first_pass: dict[str, Any]
) -> str:
    summary = {
        key: first_pass.get(key)
        for key in ("brand", "model", "size", "color", "mat", "madeIn", "serialNumber", "cnote", "cat")
        if first_pass.get(key)
    }
    return (
        "Perform a focused second-pass garment inspection on these grouped photos. "
        "Prioritize reading neck/brand/size/care/RN tags verbatim, verifying garment construction/details "
        "(collar, sleeve, closure, knit/weave, pattern, measurements if ruler shown), and spotting visible "
        "condition issues (stains, holes, snags, pilling, fading, cracked prints, seam/zipper wear).\n"
        f"{format_photo_manifest_prompt(manifest)}\n"
        f"First-pass summary to verify or refine: {json.dumps(summary, ensure_ascii=True, default=str)[:1500]}\n"
        "Return JSON only with keys: "
        "observations ([{field, value, photoIndex, sourceType, confidence, uncertain, evidence}]), "
        "tagReadings ([{photoIndex, tagType, rawText, extractedFields, readability, confidence, uncertain}]), "
        "conditionIssues ([{issue, category, location, severity, photoIndex, evidence, confidence, uncertain}]), "
        "uncertainFields ([{field, value, photoIndex, reason}]), "
        "photoRoles ([{photoIndex, role, summary}]). "
        "Do not guess unreadable text or fabricate flaws."
    )


def extract_tag_signals_from_text(raw_text: str, tag_type: str = "") -> dict[str, str]:
    """Deterministically parse verbatim tag OCR text for fabric, origin, RN/CA, and size."""
    text = _clean_text(raw_text, limit=400)
    if not text:
        return {}
    found: dict[str, str] = {}

    fibers = [m.group(0).strip() for m in _FIBER_RE.finditer(text)]
    if fibers:
        found["mat"] = ", ".join(dict.fromkeys(fibers))[:100]

    made_match = _MADE_IN_RE.search(text)
    if made_match:
        country = _clean_text(made_match.group(1), limit=40).rstrip(".,;:")
        if country:
            found["madeIn"] = f"Made in {country}" if not country.lower().startswith("made in") else country

    rn_matches = [re.sub(r"\s+", " ", m.group(1).upper()) for m in _RN_CA_RE.finditer(text)]
    if rn_matches:
        found["serialNumber"] = ", ".join(dict.fromkeys(rn_matches))[:60]

    size_match = _EXPLICIT_SIZE_RE.search(text)
    if size_match:
        found["size"] = re.sub(r"\s+", " ", size_match.group(1)).strip().upper()
    elif tag_type.casefold() in {"size", "brand_size", "neck_tag"}:
        bare = _BARE_SIZE_TOKEN_RE.search(text)
        if bare:
            found["size"] = bare.group(1).strip()

    return found


def _parse_photo_index(raw_idx: Any, total_photos: int) -> int | None:
    if raw_idx is None or isinstance(raw_idx, bool):
        return None
    text = str(raw_idx).strip().lstrip("#")
    if not text.isdigit():
        return None
    idx = int(text)
    return idx if 1 <= idx <= total_photos else None


def _resolve_photo_ref(raw_idx: Any, by_idx: dict[int, dict[str, Any]]) -> dict[str, Any]:
    pidx = _parse_photo_index(raw_idx, max(by_idx, default=0))
    if not pidx or pidx not in by_idx:
        return {}
    meta = by_idx[pidx]
    return {
        "photoIndex": pidx,
        "sourcePhotoIndex": pidx,
        "sourcePhotoId": meta.get("photoId") or "",
        "sourcePhotoFilename": meta.get("filename") or f"photo_{pidx}.jpg",
    }


def _norm_conf(value: Any, *, default: str = "medium") -> str:
    text = str(value or "").strip().casefold()
    return text if text in CONFIDENCE_LEVELS else default


def _normalize_photo_roles(raw_roles: Any, by_idx: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if not isinstance(raw_roles, list):
        return normalized
    for entry in raw_roles[:12]:
        if not isinstance(entry, dict):
            continue
        ref = _resolve_photo_ref(entry.get("photoIndex") or entry.get("index"), by_idx)
        if not ref:
            continue
        normalized.append({
            **ref,
            "role": _clean_text(entry.get("role") or "overview", 40) or "overview",
            "summary": _clean_text(entry.get("summary") or "", 180),
        })
    return normalized


def _normalize_tag_readings(raw_tags: Any, by_idx: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    readings: list[dict[str, Any]] = []
    if not isinstance(raw_tags, list):
        return readings
    for entry in raw_tags[:12]:
        if isinstance(entry, str) and entry.strip():
            raw_text = _clean_text(entry, 300)
            readings.append({
                "tagType": "label",
                "rawText": raw_text,
                "extractedFields": extract_tag_signals_from_text(raw_text),
                "readability": "partial",
                "confidence": "medium",
                "uncertain": True,
            })
            continue
        if not isinstance(entry, dict):
            continue
        raw_text = _clean_text(entry.get("rawText") or entry.get("text") or "", 350)
        if not raw_text:
            continue
        tag_type = _clean_text(entry.get("tagType") or "label", 40) or "label"
        parsed_fields = extract_tag_signals_from_text(raw_text, tag_type)
        raw_ext = entry.get("extractedFields") if isinstance(entry.get("extractedFields"), dict) else {}
        for k, v in raw_ext.items():
            canonical = _FIELD_ALIASES.get(re.sub(r"[^a-z0-9]", "", str(k).casefold()), str(k))
            if _is_usable_value(v):
                parsed_fields.setdefault(canonical, _clean_text(v, 100))
        readability = _clean_text(entry.get("readability") or "clear", 24).casefold()
        conf = _norm_conf(entry.get("confidence"), default="high" if readability == "clear" else "low")
        uncertain = bool(entry.get("uncertain", readability in {"partial", "blurry", "unreadable"} or conf == "low"))
        ref = _resolve_photo_ref(entry.get("photoIndex") or entry.get("sourcePhotoIndex"), by_idx)
        readings.append({
            **ref,
            "tagType": tag_type,
            "rawText": raw_text,
            "extractedFields": parsed_fields,
            "readability": readability or "clear",
            "confidence": conf,
            "uncertain": uncertain,
        })
    return readings


def _normalize_condition_issues(raw_issues: Any, by_idx: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if not isinstance(raw_issues, list):
        return issues
    for entry in raw_issues[:15]:
        if isinstance(entry, str):
            text = _clean_text(entry, 220)
            if text and text.casefold() not in {"none", "no flaws", "no visible flaws", "none visible"}:
                issues.append({
                    "issue": text,
                    "category": "wear",
                    "location": "",
                    "severity": "minor",
                    "evidence": text,
                    "confidence": "medium",
                    "uncertain": True,
                })
            continue
        if not isinstance(entry, dict):
            continue
        issue_text = _clean_text(entry.get("issue") or entry.get("description") or entry.get("evidence"), 220)
        if not issue_text or issue_text.casefold() in {"none", "no flaws", "no visible flaws"}:
            continue
        severity = _clean_text(entry.get("severity") or "minor", 20).casefold()
        if severity not in _VALID_SEVERITIES:
            severity = "minor"
        conf = _norm_conf(entry.get("confidence"), default="medium")
        uncertain = bool(entry.get("uncertain", conf == "low"))
        ref = _resolve_photo_ref(entry.get("photoIndex") or entry.get("sourcePhotoIndex"), by_idx)
        issues.append({
            **ref,
            "issue": issue_text,
            "category": _clean_text(entry.get("category") or "wear", 40) or "wear",
            "location": _clean_text(entry.get("location") or "", 80),
            "severity": severity,
            "evidence": _clean_text(entry.get("evidence") or issue_text, 240),
            "confidence": conf,
            "uncertain": uncertain,
        })
    return issues


def _build_field_evidence_entry(
    field_key: str, raw_entry: Any, by_idx: dict[int, dict[str, Any]], default_source: str = "observed_visual"
) -> dict[str, Any] | None:
    if isinstance(raw_entry, dict):
        val = _clean_text(raw_entry.get("value"), 240)
        if not _is_usable_value(val):
            return None
        source_type = _clean_text(raw_entry.get("sourceType") or default_source, 30).casefold()
        if source_type not in _VALID_SOURCE_TYPES:
            source_type = "tag_text" if "tag" in str(raw_entry.get("evidence") or "").casefold() else "observed_visual"
        conf = _norm_conf(raw_entry.get("confidence"), default="high" if source_type == "tag_text" else "medium")
        uncertain = bool(raw_entry.get("uncertain", conf == "low" or (source_type == "inferred" and field_key in _KEY_UNCERTAINTY_FIELDS)))
        ref = _resolve_photo_ref(raw_entry.get("photoIndex") or raw_entry.get("sourcePhotoIndex"), by_idx)
        ev_text = _clean_text(raw_entry.get("evidence") or f"Observed on photo for {field_key}.", 260)
        return {
            **ref,
            "value": val,
            "sourceType": source_type,
            "confidence": conf,
            "uncertain": uncertain,
            "needsConfirmation": bool(raw_entry.get("needsConfirmation", uncertain)),
            "evidence": ev_text,
        }
    val = _clean_text(raw_entry, 240)
    if not _is_usable_value(val):
        return None
    return {
        "value": val,
        "sourceType": default_source,
        "confidence": "medium",
        "uncertain": field_key in _KEY_UNCERTAINTY_FIELDS,
        "needsConfirmation": field_key in _KEY_UNCERTAINTY_FIELDS,
        "evidence": f"Extracted {field_key} from grouped item photos; verify before approval.",
    }


def _normalize_field_evidence(
    raw_fe: Any,
    parsed: dict[str, Any],
    by_idx: dict[int, dict[str, Any]],
    tag_readings: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    if isinstance(raw_fe, dict):
        for raw_k, raw_v in raw_fe.items():
            key = _FIELD_ALIASES.get(re.sub(r"[^a-z0-9]", "", str(raw_k).casefold()), str(raw_k))
            built = _build_field_evidence_entry(key, raw_v, by_idx)
            if built:
                result[key] = built

    for tr in tag_readings:
        for t_field, t_val in (tr.get("extractedFields") or {}).items():
            if t_field not in result and _is_usable_value(t_val):
                pidx = tr.get("sourcePhotoIndex")
                ref = _resolve_photo_ref(pidx, by_idx)
                loc = f"Photo #{pidx} ({tr.get('tagType', 'tag')})" if pidx else "Item tag"
                result[t_field] = {
                    **ref,
                    "value": str(t_val),
                    "sourceType": "tag_text",
                    "confidence": tr.get("confidence", "high"),
                    "uncertain": bool(tr.get("uncertain")),
                    "needsConfirmation": bool(tr.get("uncertain")),
                    "evidence": f"Read from {loc}: {tr.get('rawText', '')}"[:260],
                }

    for key in ("brand", "model", "size", "color", "dept", "type", "style", "mat", "pat", "slv", "nk", "madeIn", "serialNumber"):
        if key not in result and _is_usable_value(parsed.get(key)):
            default_src = "inferred" if key in {"brand", "model", "style"} else "observed_visual"
            built = _build_field_evidence_entry(key, parsed.get(key), by_idx, default_source=default_src)
            if built:
                result[key] = built
    return result


def align_garment_item_specifics(listing: dict[str, Any]) -> dict[str, Any]:
    """Ensure eBay itemSpecifics stay synced with confirmed/observed garment attributes."""
    raw_specs = listing.get("itemSpecifics")
    specs: dict[str, Any] = dict(raw_specs) if isinstance(raw_specs, dict) else {}
    lower_lookup = {str(k).casefold(): str(k) for k in specs}
    for field_key, aspect_name in _SPECIFIC_ASPECT_PAIRS:
        val = listing.get(field_key)
        if not _is_usable_value(val):
            continue
        existing_key = lower_lookup.get(aspect_name.casefold())
        if existing_key and _is_usable_value(specs.get(existing_key)):
            continue
        specs[existing_key or aspect_name] = _clean_text(val, 65)
        lower_lookup[aspect_name.casefold()] = existing_key or aspect_name
    return {k: v for k, v in specs.items() if _is_usable_value(v)}


def _format_label_ocr(tag_readings: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for entry in tag_readings:
        text = str(entry.get("rawText") or "").strip()
        if not text:
            continue
        prefix = f"Photo #{entry['sourcePhotoIndex']}" if entry.get("sourcePhotoIndex") else str(entry.get("tagType") or "Tag")
        line = f"[{prefix}] {text}"
        if line not in parts:
            parts.append(line)
    return " | ".join(parts)[:600]


def _format_condition_note(existing_cnote: str, condition_issues: list[dict[str, Any]]) -> str:
    if not condition_issues:
        return existing_cnote
    issue_bits = []
    for issue in condition_issues[:5]:
        loc = f" ({issue['location']})" if issue.get("location") else ""
        src = f" [Photo #{issue['sourcePhotoIndex']}]" if issue.get("sourcePhotoIndex") else ""
        snippet = f"{issue['severity'].title()}: {issue['issue']}{loc}{src}"
        if snippet.casefold() not in existing_cnote.casefold():
            issue_bits.append(snippet)
    if not issue_bits:
        return existing_cnote
    prefix = existing_cnote.strip()
    if prefix and not prefix.endswith("."):
        prefix += "."
    joined = "; ".join(issue_bits)
    return f"{prefix} Visible issues: {joined}".strip()[:700]


def collect_uncertainty_flags(
    listing: dict[str, Any],
    field_evidence: dict[str, dict[str, Any]],
    tag_readings: list[dict[str, Any]],
    condition_issues: list[dict[str, Any]],
    raw_uncertain: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    uncertain_fields: list[dict[str, Any]] = []
    seen_fields: set[str] = set()

    if isinstance(raw_uncertain, list):
        for item in raw_uncertain[:12]:
            if not isinstance(item, dict):
                continue
            fkey = _FIELD_ALIASES.get(re.sub(r"[^a-z0-9]", "", str(item.get("field") or "").casefold()), str(item.get("field") or "").strip())
            if not fkey:
                continue
            fe = field_evidence.get(fkey) or {}
            uncertain_fields.append({
                "field": fkey,
                "value": _clean_text(item.get("value") or listing.get(fkey) or "", 140),
                "sourcePhotoIndex": fe.get("sourcePhotoIndex") or item.get("photoIndex"),
                "sourcePhotoId": fe.get("sourcePhotoId") or "",
                "sourcePhotoFilename": fe.get("sourcePhotoFilename") or "",
                "reason": _clean_text(item.get("reason") or "Model marked field uncertain; verify against photo.", 200),
            })
            seen_fields.add(fkey)

    for fkey, fe in field_evidence.items():
        if fkey in seen_fields or not (fe.get("uncertain") or fe.get("confidence") == "low"):
            continue
        uncertain_fields.append({
            "field": fkey,
            "value": str(fe.get("value") or ""),
            "sourcePhotoIndex": fe.get("sourcePhotoIndex"),
            "sourcePhotoId": fe.get("sourcePhotoId") or "",
            "sourcePhotoFilename": fe.get("sourcePhotoFilename") or "",
            "reason": str(fe.get("evidence") or "Low-confidence or inferred attribute; confirm before listing."),
        })
        seen_fields.add(fkey)

    needs_review: list[dict[str, Any]] = [
        {"field": u["field"], "reason": u["reason"], **{k: u[k] for k in ("sourcePhotoIndex", "sourcePhotoId", "sourcePhotoFilename") if u.get(k)}}
        for u in uncertain_fields
    ]
    for tr in tag_readings:
        if tr.get("uncertain"):
            needs_review.append({
                "field": "labelOcr",
                "reason": f"Partial tag text ({tr.get('tagType', 'tag')}): confirm wording '{tr.get('rawText', '')[:80]}'.",
                **{k: tr[k] for k in ("sourcePhotoIndex", "sourcePhotoId", "sourcePhotoFilename") if tr.get(k)},
            })
    for issue in condition_issues:
        needs_review.append({
            "field": "condition",
            "reason": f"Visible {issue.get('severity', 'minor')} condition issue: {issue.get('issue', '')}",
            **{k: issue[k] for k in ("sourcePhotoIndex", "sourcePhotoId", "sourcePhotoFilename") if issue.get(k)},
        })
    return uncertain_fields, needs_review


def build_photo_analysis_summary(
    manifest: list[dict[str, Any]],
    tag_readings: list[dict[str, Any]],
    condition_issues: list[dict[str, Any]],
    uncertain_fields: list[dict[str, Any]],
    *,
    analyzed_indices: list[int] | None = None,
    passes_run: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "photoCount": len(manifest),
        "analyzedPhotoIndices": analyzed_indices or [m["photoIndex"] for m in manifest],
        "tagPhotosDetected": sorted({
            int(tr["sourcePhotoIndex"]) for tr in tag_readings if tr.get("sourcePhotoIndex")
        } | {int(m["photoIndex"]) for m in manifest if m.get("roleHint") == "tag_label"}),
        "readableTagCount": len(tag_readings),
        "conditionIssueCount": len(condition_issues),
        "uncertainFieldCount": len(uncertain_fields),
        "passesRun": passes_run or ["primary_grouped_pass"],
    }


def normalize_grouped_photo_analysis(
    parsed: dict[str, Any],
    images: list[Any],
    *,
    analyzed_indices: list[int] | None = None,
) -> dict[str, Any]:
    """Normalize grouped photo analysis output cleanly onto parsed attribute data."""
    manifest = build_photo_manifest(images)
    by_idx = {m["photoIndex"]: m for m in manifest}
    raw = parsed if isinstance(parsed, dict) else {}

    photo_roles = _normalize_photo_roles(raw.get("photoRoles"), by_idx)
    tag_readings = _normalize_tag_readings(raw.get("tagReadings") or raw.get("tagText"), by_idx)
    condition_issues = _normalize_condition_issues(raw.get("conditionIssues") or raw.get("visibleFlaws"), by_idx)
    field_evidence = _normalize_field_evidence(raw.get("fieldEvidence"), raw, by_idx, tag_readings)

    filled_fields: dict[str, Any] = {}
    for fkey, fe in field_evidence.items():
        if not _is_usable_value(raw.get(fkey)) and _is_usable_value(fe.get("value")):
            filled_fields[fkey] = fe["value"]

    combined = {**raw, **filled_fields}
    label_ocr = _clean_text(raw.get("labelOcr") or _format_label_ocr(tag_readings), 600)
    uncertain_fields, needs_review = collect_uncertainty_flags(
        combined, field_evidence, tag_readings, condition_issues, raw.get("uncertainFields")
    )
    cnote = _format_condition_note(str(raw.get("cnote") or ""), condition_issues)
    specs = align_garment_item_specifics(combined)
    summary = build_photo_analysis_summary(
        manifest, tag_readings, condition_issues, uncertain_fields, analyzed_indices=analyzed_indices
    )
    return {
        **filled_fields,
        **({"labelOcr": label_ocr} if label_ocr else {}),
        **({"cnote": cnote} if cnote else {}),
        **({"itemSpecifics": specs} if specs else {}),
        "photoRoles": photo_roles,
        "tagReadings": tag_readings,
        "conditionIssues": condition_issues,
        "fieldEvidence": field_evidence,
        "uncertainFields": uncertain_fields,
        "needsReview": needs_review,
        "photoAnalysisSummary": summary,
    }


def _dedup_dicts(existing: list[dict[str, Any]], incoming: list[dict[str, Any]], key_fields: tuple[str, ...]) -> list[dict[str, Any]]:
    merged = [dict(x) for x in existing if isinstance(x, dict)]
    seen = {tuple(str(entry.get(k) or "").casefold() for k in key_fields) for entry in merged}
    for entry in incoming:
        if not isinstance(entry, dict):
            continue
        sig = tuple(str(entry.get(k) or "").casefold() for k in key_fields)
        if sig not in seen:
            seen.add(sig)
            merged.append(entry)
    return merged


def merge_focus_pass_into_listing(
    listing: dict[str, Any],
    focus_parsed: dict[str, Any],
    images: list[Any],
    *,
    pass_name: str = "tag_condition_focus",
    focus_indices: list[int] | None = None,
) -> dict[str, Any]:
    """Merge a second/focus pass cleanly into a first-pass listing without hiding conflicts."""
    if not isinstance(listing, dict) or not isinstance(focus_parsed, dict):
        return listing
    manifest = build_photo_manifest(images)
    by_idx = {m["photoIndex"]: m for m in manifest}

    new_roles = _normalize_photo_roles(focus_parsed.get("photoRoles"), by_idx)
    new_tags = _normalize_tag_readings(focus_parsed.get("tagReadings") or focus_parsed.get("tagText"), by_idx)
    new_issues = _normalize_condition_issues(focus_parsed.get("conditionIssues") or focus_parsed.get("visibleFlaws"), by_idx)

    listing["photoRoles"] = _dedup_dicts(listing.get("photoRoles") or [], new_roles, ("photoIndex", "role"))
    listing["tagReadings"] = _dedup_dicts(listing.get("tagReadings") or [], new_tags, ("rawText", "sourcePhotoIndex"))
    listing["conditionIssues"] = _dedup_dicts(listing.get("conditionIssues") or [], new_issues, ("issue", "sourcePhotoIndex"))

    field_ev: dict[str, dict[str, Any]] = dict(listing.get("fieldEvidence") or {})
    provenance = listing.setdefault("provenance", {})
    needs_review: list[dict[str, Any]] = list(listing.get("needsReview") or [])

    raw_obs = focus_parsed.get("observations") if isinstance(focus_parsed.get("observations"), list) else []
    tag_field_entries: list[dict[str, Any]] = []
    for tr in new_tags:
        for tf, tv in (tr.get("extractedFields") or {}).items():
            tag_field_entries.append({
                "field": tf,
                "value": tv,
                "photoIndex": tr.get("sourcePhotoIndex"),
                "sourceType": "tag_text",
                "confidence": tr.get("confidence", "high"),
                "uncertain": tr.get("uncertain", False),
                "evidence": f"Tag reading: {tr.get('rawText', '')}"[:240],
            })

    for obs in [*raw_obs, *tag_field_entries]:
        if not isinstance(obs, dict):
            continue
        raw_field = str(obs.get("field") or "").strip()
        key = _FIELD_ALIASES.get(re.sub(r"[^a-z0-9]", "", raw_field.casefold()))
        if not key:
            continue
        built = _build_field_evidence_entry(key, obs, by_idx, default_source=str(obs.get("sourceType") or "observed_visual"))
        if not built:
            continue
        current_val = listing.get(key)
        if not _is_usable_value(current_val):
            listing[key] = built["value"]
            field_ev[key] = built
            if isinstance(provenance, dict):
                provenance[key] = "Known from image" if built["sourceType"] in {"tag_text", "observed_visual"} else "Inferred"
        elif str(current_val).strip().casefold() != built["value"].casefold():
            prior_ev = field_ev.get(key) or {}
            conflict_msg = (
                f"Conflict on {key}: '{current_val}' vs '{built['value']}' "
                f"(Photo #{built.get('sourcePhotoIndex') or '?'})."
            )
            field_ev[key] = {
                **prior_ev,
                **built,
                "value": str(current_val),
                "alternativeValue": built["value"],
                "confidence": "low",
                "uncertain": True,
                "needsConfirmation": True,
                "evidence": conflict_msg,
            }
            needs_review.append({
                "field": key,
                "reason": conflict_msg,
                "firstPassValue": str(current_val),
                "observedValue": built["value"],
                **{k: built[k] for k in ("sourcePhotoIndex", "sourcePhotoId", "sourcePhotoFilename") if built.get(k)},
            })
        elif built.get("sourcePhotoIndex") and not (field_ev.get(key) or {}).get("sourcePhotoIndex"):
            field_ev[key] = {**(field_ev.get(key) or {}), **built, "uncertain": False, "confidence": "high"}

    listing["fieldEvidence"] = field_ev
    if listing["tagReadings"]:
        listing["labelOcr"] = _clean_text(_format_label_ocr(listing["tagReadings"]), 600)
    if new_issues:
        listing["cnote"] = _format_condition_note(str(listing.get("cnote") or ""), new_issues)
    listing["itemSpecifics"] = align_garment_item_specifics(listing)

    uncertain_fields, extra_review = collect_uncertainty_flags(
        listing, field_ev, listing["tagReadings"], listing["conditionIssues"], focus_parsed.get("uncertainFields")
    )
    listing["uncertainFields"] = _dedup_dicts(listing.get("uncertainFields") or [], uncertain_fields, ("field",))
    listing["needsReview"] = _dedup_dicts(needs_review, extra_review, ("field", "reason"))

    prev_summary = listing.get("photoAnalysisSummary") if isinstance(listing.get("photoAnalysisSummary"), dict) else {}
    prev_indices = list(prev_summary.get("analyzedPhotoIndices") or [])
    merged_indices = sorted(set(prev_indices) | set(focus_indices or [m["photoIndex"] for m in manifest]))
    passes = list(dict.fromkeys([*(prev_summary.get("passesRun") or ["primary_grouped_pass"]), pass_name]))
    listing["photoAnalysisSummary"] = build_photo_analysis_summary(
        manifest,
        listing["tagReadings"],
        listing["conditionIssues"],
        listing["uncertainFields"],
        analyzed_indices=merged_indices,
        passes_run=passes,
    )
    return listing
