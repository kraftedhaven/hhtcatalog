"""Grouped garment photo analysis: tag OCR, specifics, condition issues, and photo attribution.

Designed to run through HHTCatalog's existing worker and hosted vision providers
with zero runtime dependency on a permanent Brev GPU.
"""
from __future__ import annotations

import base64
import html
from io import BytesIO
import json
import re
from typing import Any

from PIL import Image, ImageEnhance, ImageOps, UnidentifiedImageError

from .evidence import CONFIDENCE_LEVELS, has_confirmed_value
from .schema import _normalize_category, is_bag_listing, is_shoe_listing

_NON_VALUE_SET = frozenset({"", "not visible", "unknown", "n/a", "none", "n/a - bag", "n/a - footwear"})
_NON_APPLICABLE_BAG_FIELDS = frozenset({"size", "slv", "nk", "st"})
_NON_APPLICABLE_SHOE_FIELDS = frozenset({"slv", "nk"})
_SMALL_TITLE_WORDS = frozenset({"and", "or", "with", "in", "on", "of", "to", "the", "a", "an", "&"})
_CONCRETE_FLAW_RE = re.compile(
    r"\b(dirt|mud|stain\w*|hole\w*|tear\w*|ripp?\w*|scuff\w*|pill\w*|snag\w*|fad\w*|"
    r"crack\w*|fray\w*|broken|missing|scratch\w*|discolor\w*|spot\w*|mark\w*|grime)\b",
    re.I,
)
_HANG_TAG_SIGNAL_RE = re.compile(r"\b(hang[_\s-]?tag|retail[_\s-]?tag|price[_\s-]?tag|tag attached|pack pre-?chilled)\b", re.I)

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

_FIBER_STOP = (
    r"(?:Made|Hecho|Fabriq\w*|RN|CA|WPL|Style|Size|Tag|Wash|Care|Machine|Hand|Dry|Do|"
    r"Exclusive|Imported|USA|China|Italy|Mexico|Vietnam|Bangladesh|Macau|India)"
)
_FIBER_ITEM = (
    r"\d{1,3}%\s*(?:Organic\s+|Recycled\s+|Virgin\s+|Merino\s+|Pima\s+|Supima\s+|Combed\s+|Faux\s+|Genuine\s+)?"
    rf"(?!{_FIBER_STOP}\b)[A-Za-z]{{3,16}}(?:-[A-Za-z]{{2,14}})?"
    rf"(?:\s+(?!{_FIBER_STOP}\b)(?:Wool|Cotton|Silk|Leather|Down|Linen|Nylon|Rayon|Blend))?"
)
_FIBER_RE = re.compile(rf"\b{_FIBER_ITEM}(?:\s*/\s*{_FIBER_ITEM})*\b", re.I)
_MADE_IN_RE = re.compile(
    r"\b(?:Made\s+in|Hecho\s+en|Fabriq[uü]e?\s+en)\s+([A-Z][A-Za-z.\s-]{1,24}?)"
    r"(?=[,;.\n]|$|\s+(?:RN|CA|WPL|Style|Size|Tag|Wash|Care|Machine|Hand|Dry|Exclusive|US|UK|FR|JP|CHN|EVN|ART|100%|\d+%))",
    re.I,
)
_RN_CA_RE = re.compile(
    r"\b((?:RN|CA|WPL)\s*#?\s*\d{4,7}|ART\s+[A-Z0-9-]{4,12}|BAP-[A-Z0-9/-]{6,24})\b",
    re.I,
)
_SIZE_TOKEN_BODY = (
    r"XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|NB|0-3M|3-6M|6-9M|12M|18M|24M|"
    r"[2-5]T|One\s*Size|\d{1,2}(?:\.\d|[½⅓⅔¼¾])?(?:\s*[Ww]\s*x\s*\d{1,2}\s*[Ll])?"
)
_EXPLICIT_SIZE_RE = re.compile(
    rf"(?:\b(?:Size|Tag\s*Size)\s*[:#-]?\s*|\bUS\s+UK\b[^\n]*?\b|-\s*)({_SIZE_TOKEN_BODY})(?:\s*-|\b)",
    re.I,
)
_SHOE_SIZE_NUM = r"\d{1,2}(?:\.\d|\s+\d/\d|[½⅓⅔¼¾])?"
_SHOE_SIZE_LINE_RE = re.compile(
    rf"(?:\bUS\s+UK\s+(?:FR|EU)\b[^0-9\n]*({_SHOE_SIZE_NUM})\b|\bUS\s*[:#-]?\s*({_SHOE_SIZE_NUM})\s+(?:UK|FR|EUR?|JP|CHN)\b)",
    re.I,
)
_BARE_SIZE_TOKEN_RE = re.compile(r"\b(XXS|XS|S|M|L|XL|XXL|2XL|3XL|2T|3T|4T|5T|One\s*Size)\b")


def _clean_text(value: Any, limit: int = 240) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _is_usable_value(value: Any) -> bool:
    return has_confirmed_value(value) and _clean_text(value).casefold() not in _NON_VALUE_SET


def _non_applicable_fields_for_listing(listing: dict[str, Any] | None) -> frozenset[str]:
    if is_bag_listing(listing):
        return _NON_APPLICABLE_BAG_FIELDS
    if is_shoe_listing(listing):
        return _NON_APPLICABLE_SHOE_FIELDS
    return frozenset()


def _clean_cnote_text(value: Any) -> str:
    text = _clean_text(value, 400)
    if not text:
        return ""
    text = re.sub(r"\s*Ships from [^.]+\.(?:\s*30-day returns accepted\.?)?", "", text, flags=re.I).strip()
    text = re.sub(r"\s*Seller location(?:\s+for\s+description)?:\s*[^.\n]+\.?", "", text, flags=re.I).strip()
    lowered = text.rstrip(".").casefold()
    if (
        lowered in {"", "not visible", "unknown", "n/a", "none", "kettering, ohio", "kettering oh"}
        or "kettering, ohio" in lowered
        or "seller location" in lowered
        or lowered.startswith("needs seller review")
        or lowered.startswith("ships from ")
    ):
        return ""
    return text


def _smart_title_case(text: str) -> str:
    tokens = text.split()
    out: list[str] = []
    for idx, token in enumerate(tokens):
        low = token.casefold()
        if idx > 0 and low in _SMALL_TITLE_WORDS:
            out.append(low)
        elif token.upper() in {"USA", "US", "UK", "NWT", "NWOT", "Y2K"}:
            out.append(token.upper())
        elif re.match(r"^\d+%", token):
            out.append(token)
        else:
            out.append(token[:1].upper() + token[1:].lower())
    return " ".join(out)


def _normalize_attribute_casing(field: str, value: Any) -> str:
    text = _clean_text(value, 140)
    if not text or text.casefold() in {"n/a - bag", "n/a - footwear"} or not _is_usable_value(text):
        return text
    if field == "mat":
        return re.sub(
            r"\b([A-Z]{4,})\b",
            lambda m: m.group(1).title() if m.group(1) not in {"USA", "EVA", "TPU", "PVC"} else m.group(1),
            text,
        )
    if field == "madeIn":
        if text.isupper() and text not in {"USA", "UK"}:
            return text.title()
        return text
    if field == "brand":
        if text == text.lower() and any(ch.isalpha() for ch in text):
            return _smart_title_case(text)
        return text
    if field in {"color", "type", "style", "pat", "occ", "theme"}:
        if (text == text.lower() or (len(text) > 3 and text == text.upper())) and any(ch.isalpha() for ch in text):
            return _smart_title_case(text)
    return text


def _tag_extracted_us_size(tag_readings: list[dict[str, Any]]) -> str:
    for tr in tag_readings or []:
        if not isinstance(tr, dict):
            continue
        ext_size = _clean_text((tr.get("extractedFields") or {}).get("size") or "", 40)
        if re.match(r"^US\s+\d", ext_size, re.I):
            return ext_size
    return ""


def _normalize_shoe_size(raw_size: Any, tag_readings: list[dict[str, Any]], listing: dict[str, Any]) -> str:
    text = _clean_text(raw_size, 80)
    if not text or not is_shoe_listing(listing):
        return text
    tag_size = _tag_extracted_us_size(tag_readings)
    if tag_size:
        return tag_size
    tokens = re.findall(r"\d+(?:\.\d+|\s*[½⅓⅔¼¾]|\s+\d/\d)?", text)
    is_multi_scale = len(tokens) >= 3 or bool(re.search(r"\b(?:UK|FR|EUR?|JP|CHN)\b", text, re.I))
    if not is_multi_scale:
        return text
    first_match = re.match(r"^(?:US\s*)?(\d{1,2}(?:\.\d|\s+\d/\d|[½])?)\b", text, re.I)
    if first_match:
        return f"US {first_match.group(1)}"
    return text


def _normalize_title_casing(title: str, raw_size: str = "", clean_size: str = "", raw_brand: str = "", clean_brand: str = "") -> str:
    cleaned = _clean_text(title, 120)
    if not cleaned:
        return ""
    if raw_size and clean_size and raw_size != clean_size and raw_size in cleaned:
        cleaned = cleaned.replace(raw_size, clean_size)
    if raw_brand and clean_brand and raw_brand != clean_brand and cleaned.startswith(raw_brand):
        cleaned = f"{clean_brand}{cleaned[len(raw_brand):]}"
    return re.sub(
        r"\b(\d{1,3}%)\s+(COTTON|POLYESTER|NYLON|WOOL|SILK|LINEN|RAYON|SPANDEX|ELASTANE)\b",
        lambda m: f"{m.group(1)} {m.group(2).title()}",
        cleaned,
    )


def _same_field_value(field: str, val_a: Any, val_b: Any) -> bool:
    norm_a = re.sub(r"\s+", " ", str(val_a or "").strip()).casefold()
    norm_b = re.sub(r"\s+", " ", str(val_b or "").strip()).casefold()
    if field == "madeIn":
        norm_a = re.sub(r"^made\s+in\s+", "", norm_a)
        norm_b = re.sub(r"^made\s+in\s+", "", norm_b)
    if field == "cat":
        a_is_id = bool(re.fullmatch(r"\d{4,10}", norm_a))
        b_is_id = bool(re.fullmatch(r"\d{4,10}", norm_b))
        if a_is_id and not b_is_id:
            mapped_b = _normalize_category("", str(val_b or ""))
            return mapped_b == norm_a or not mapped_b
        if b_is_id and not a_is_id:
            mapped_a = _normalize_category("", str(val_a or ""))
            return mapped_a == norm_b or not mapped_a
    return norm_a == norm_b


def _is_concrete_condition_flaw(issue: dict[str, Any]) -> bool:
    combined = f"{issue.get('issue') or ''} {issue.get('evidence') or ''} {issue.get('category') or ''}"
    return bool(_CONCRETE_FLAW_RE.search(combined))


def _has_hang_tag_signal(
    tag_readings: list[dict[str, Any]],
    photo_roles: list[dict[str, Any]],
    raw: dict[str, Any],
) -> bool:
    for tr in tag_readings or []:
        if not isinstance(tr, dict):
            continue
        blob = f"{tr.get('tagType') or ''} {tr.get('rawText') or ''}"
        if _HANG_TAG_SIGNAL_RE.search(blob) or re.search(r"\bBAP-[A-Z0-9/-]+", blob, re.I):
            return True
    for role in photo_roles or []:
        if isinstance(role, dict) and _HANG_TAG_SIGNAL_RE.search(f"{role.get('role') or ''} {role.get('summary') or ''}"):
            return True
    return bool(_HANG_TAG_SIGNAL_RE.search(str(raw.get("cnote") or "")))


def _preferred_style_serial(tag_readings: list[dict[str, Any]], current_serial: Any) -> str:
    cur = _clean_text(current_serial, 80)
    explicit_in_cur = re.search(r"\b(ART\s+[A-Z0-9-]{4,12}|BAP-[A-Z0-9/-]{6,24})\b", cur, re.I)
    if explicit_in_cur and ("#" in cur or len(cur) > len(explicit_in_cur.group(1)) + 3):
        return re.sub(r"\s+", " ", explicit_in_cur.group(1).upper()).strip()
    is_bare_po = bool(re.fullmatch(r"#?\d{6,12}", cur))
    candidates: list[str] = []
    for tr in tag_readings or []:
        if not isinstance(tr, dict):
            continue
        ext = tr.get("extractedFields") or {}
        for key in ("styleCode", "serialNumber"):
            val = _clean_text(ext.get(key) or "", 80)
            if val and not re.fullmatch(r"#?\d{6,12}", val):
                candidates.append(val)
    if not cur or is_bare_po:
        for cand in candidates:
            if re.search(r"ART\s+[A-Z0-9-]+|BAP-[A-Z0-9/-]+|[A-Z]{2}\d{4}", cand, re.I):
                return cand
        if candidates and not cur:
            return candidates[0]
    return cur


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

    tag_readings = fp.get("tagReadings") if isinstance(fp.get("tagReadings"), list) else []
    has_readable_tags = bool(tag_readings or str(fp.get("labelOcr") or "").strip())
    has_uncertain_tag = any(
        isinstance(t, dict)
        and (
            bool(t.get("uncertain"))
            or str(t.get("readability") or "").casefold() in {"partial", "blurry", "unreadable"}
        )
        for t in tag_readings
    )
    missing_core = (not _is_usable_value(fp.get("brand"))) or (
        not is_bag_listing(fp) and not _is_usable_value(fp.get("size"))
    )
    if not skipped_zero and has_readable_tags and not has_uncertain_tag and not missing_core:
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
        "- photoRoles: [{photoIndex, role ('front_full'|'full_item'|'back'|'detail'|'tag_label'|'condition_detail'|'measurement'), summary}]\n"
        "- suggestedCoverPhotoIndex: integer 1-based photoIndex of the clearest full-item shot best as the main eBay search thumbnail (prefer front_full/full_item over close-up tag photos)\n"
        "- suggestedCoverReason: brief reason for suggestedCoverPhotoIndex\n"
        "- tagReadings: [{photoIndex, tagType, rawText, extractedFields, readability, confidence, uncertain}]\n"
        "- fieldEvidence: {<fieldName>: {value, photoIndex, sourceType ('tag_text'|'observed_visual'|'inferred'), confidence ('high'|'medium'|'low'), uncertain, evidence}}\n"
        "- conditionIssues: [{issue, category, location, severity ('minor'|'moderate'|'major'), photoIndex, evidence, confidence, uncertain}]\n"
        "- uncertainFields: [{field, value, photoIndex, reason}]\n"
        "Strict grounding rules: cite ONLY valid 1-based photoIndex numbers listed above (1..N) for every tag, detail, or flaw. "
        "Transcribe readable tag text verbatim (distinguish B vs 8 and 0 vs O in codes like ART FZ3275 or BAP-HO-013/012024/B01); "
        "put style/article/RN codes (NOT factory/PO # digits) in serialNumber; never invent model suffixes like GTX unless visibly printed. "
        "Put seller location ONLY in desc, NEVER in cnote. Omit fieldEvidence entries that are Not visible; mark uncertain values uncertain=true. "
        "Set cid='1000' with crisp summary and conditionIssues=[] when a clean retail paper/cardboard hang tag is attached and the item looks unused — never invent speculative hardware or fabric wear. "
        "Otherwise set cid='3000' and list concrete visible dirt, stains, scuffs, holes, or pilling in conditionIssues."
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
        "Prioritize reading neck/brand/size/care/RN/hang tags verbatim (style codes like ART FZ3275 or BAP-..., fiber %, Made In country), "
        "verifying construction details, and noting ONLY clearly visible condition issues (stains, dirt, holes, snags, pilling, scuffs, torn seams). "
        "If an attached crisp retail hang tag is visible and the item appears clean/unused, leave conditionIssues empty and do not invent minor wear.\n"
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

    fibers = [
        m.group(0).strip().title() if m.group(0).strip().isupper() else m.group(0).strip()
        for m in _FIBER_RE.finditer(text)
    ]
    if fibers:
        found["mat"] = ", ".join(dict.fromkeys(fibers))[:100]

    made_match = _MADE_IN_RE.search(text)
    if made_match:
        country = _clean_text(made_match.group(1), limit=40).rstrip(".,;:")
        if country:
            if country.isupper() and country != "USA":
                country = country.title()
            found["madeIn"] = f"Made in {country}" if not country.lower().startswith("made in") else country

    rn_matches = [re.sub(r"\s+", " ", m.group(1).upper()).replace("RN#", "RN#") for m in _RN_CA_RE.finditer(text)]
    if rn_matches:
        found["serialNumber"] = ", ".join(dict.fromkeys(rn_matches))[:60]

    if re.search(r"\bMALE/M[ÂA]LE\b", text, re.I):
        found["dept"] = "Men"
    elif re.search(r"\bgirls?\b", text, re.I):
        found["dept"] = "Girls"

    shoe_match = _SHOE_SIZE_LINE_RE.search(text)
    size_match = _EXPLICIT_SIZE_RE.search(text)
    if shoe_match:
        shoe_num = shoe_match.group(1) or shoe_match.group(2)
        found["size"] = f"US {shoe_num.strip()}"
    elif size_match:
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
    cleaned_existing = _clean_cnote_text(existing_cnote)
    if not condition_issues:
        return cleaned_existing
    issue_bits = []
    for issue in condition_issues[:5]:
        loc = f" ({issue['location']})" if issue.get("location") else ""
        src = f" [Photo #{issue['sourcePhotoIndex']}]" if issue.get("sourcePhotoIndex") else ""
        snippet = f"{issue['severity'].title()}: {issue['issue']}{loc}{src}"
        if snippet.casefold() not in cleaned_existing.casefold():
            issue_bits.append(snippet)
    if not issue_bits:
        return cleaned_existing
    prefix = cleaned_existing.strip()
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
    non_applicable = _non_applicable_fields_for_listing(listing)

    if isinstance(raw_uncertain, list):
        for item in raw_uncertain[:12]:
            if not isinstance(item, dict):
                continue
            fkey = _FIELD_ALIASES.get(re.sub(r"[^a-z0-9]", "", str(item.get("field") or "").casefold()), str(item.get("field") or "").strip())
            if not fkey or fkey in non_applicable:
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
        if fkey in seen_fields or fkey in non_applicable or not (fe.get("uncertain") or fe.get("confidence") == "low"):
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


def recommend_cover_photo(
    manifest: list[dict[str, Any]],
    photo_roles: list[dict[str, Any]],
    tag_readings: list[dict[str, Any]],
    condition_issues: list[dict[str, Any]],
    raw_suggested_idx: Any = None,
    raw_reason: Any = "",
) -> dict[str, Any]:
    """Recommend the best full-item cover photo, avoiding zoomed-in tag or flaw close-ups."""
    if not manifest:
        return {}
    by_idx = {int(m["photoIndex"]): m for m in manifest if m.get("photoIndex")}
    role_by_idx = {
        int(r["photoIndex"]): str(r.get("role") or "").casefold()
        for r in (photo_roles or [])
        if isinstance(r, dict) and r.get("photoIndex")
    }
    tag_indices = {
        int(t["sourcePhotoIndex"])
        for t in (tag_readings or [])
        if isinstance(t, dict) and t.get("sourcePhotoIndex")
    }
    issue_indices = {
        int(i["sourcePhotoIndex"])
        for i in (condition_issues or [])
        if isinstance(i, dict) and i.get("sourcePhotoIndex")
    }
    model_idx = _parse_photo_index(raw_suggested_idx, max(by_idx, default=0))
    hero_roles = {"front_full", "full_item", "cover", "hero", "front"}
    tag_or_close_roles = {"tag_label", "condition_detail", "measurement", "label", "tag"}

    def _score(idx: int) -> tuple[float, int]:
        meta = by_idx[idx]
        explicit_role = role_by_idx.get(idx, "")
        hint = str(meta.get("roleHint") or "").casefold()
        score = 0.0
        if explicit_role:
            if explicit_role in hero_roles:
                score += 60.0
            elif explicit_role == "overview":
                score += 35.0
            elif explicit_role in {"back", "side", "detail"}:
                score += 10.0
            elif explicit_role in tag_or_close_roles:
                score -= 70.0
            else:
                score += 15.0
        else:
            if hint in tag_or_close_roles:
                score -= 50.0
            elif hint == "front" and idx not in tag_indices:
                score += 25.0
            else:
                score += 20.0
        if idx in tag_indices and explicit_role not in hero_roles:
            score -= 45.0
        if idx in issue_indices and explicit_role not in hero_roles:
            score -= 20.0
        if model_idx == idx:
            score += 20.0 if (idx not in tag_indices and explicit_role not in tag_or_close_roles) else 5.0
        return (score, -idx)

    best_idx = max(by_idx, key=_score)
    winner = by_idx[best_idx]
    cleaned_reason = _clean_text(raw_reason, 180)
    if not cleaned_reason or (model_idx and model_idx != best_idx):
        if len(by_idx) > 1 and any(i in tag_indices or role_by_idx.get(i) in tag_or_close_roles for i in by_idx if i != best_idx):
            cleaned_reason = f"Photo #{best_idx} shows the best full-item view for the main eBay thumbnail."
        else:
            cleaned_reason = f"Photo #{best_idx} selected as clearest cover view."
    return {
        "photoIndex": best_idx,
        "photoId": winner.get("photoId") or "",
        "filename": winner.get("filename") or f"photo_{best_idx}.jpg",
        "reason": cleaned_reason,
    }


_BLANKABLE_ATTRIBUTE_FIELDS = frozenset({
    "brand", "model", "size", "color", "dept", "type", "style", "theme",
    "mat", "pat", "slv", "nk", "sea", "occ", "st", "vin", "madeIn", "serialNumber", "measurements",
})
_SENTINEL_KEEP_VALUES = frozenset({"n/a - bag", "n/a - footwear"})


def blank_uncertain_fields(
    listing: dict[str, Any],
    field_evidence: dict[str, dict[str, Any]],
    uncertain_fields: list[dict[str, Any]],
    confirmed: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Leave uncertain unconfirmed attribute fields blank while keeping 1-tap suggestedValue chips."""
    confirmed_set = set(confirmed or ())
    non_applicable = _non_applicable_fields_for_listing(listing)
    uncertain_by_field: dict[str, dict[str, Any]] = {}
    for entry in uncertain_fields or []:
        if not isinstance(entry, dict) or not entry.get("field"):
            continue
        f_key = str(entry["field"])
        if f_key not in confirmed_set and f_key not in non_applicable:
            uncertain_by_field[f_key] = dict(entry)

    has_grouped_context = bool(
        field_evidence
        or uncertain_by_field
        or listing.get("photoAnalysisSummary")
        or listing.get("photoRoles")
        or listing.get("tagReadings")
    )
    if not has_grouped_context:
        return []

    for key in _BLANKABLE_ATTRIBUTE_FIELDS:
        if key in confirmed_set or key in non_applicable:
            continue
        raw_val = _clean_text(listing.get(key) or "", 140)
        if raw_val.casefold() in {"not visible", "unknown", "n/a", "none"}:
            listing[key] = ""
            raw_val = ""
        elif raw_val.casefold() in _SENTINEL_KEEP_VALUES:
            continue
        fe = field_evidence.get(key) if isinstance(field_evidence.get(key), dict) else None
        is_unc = bool(
            (fe and (fe.get("uncertain") or fe.get("confidence") == "low"))
            or key in uncertain_by_field
        )
        if not is_unc:
            continue
        suggested = _clean_text(
            (fe.get("suggestedValue") if fe else "")
            or (fe.get("value") if fe else "")
            or (uncertain_by_field.get(key, {}).get("suggestedValue"))
            or (uncertain_by_field.get(key, {}).get("value"))
            or raw_val,
            140,
        )
        alt_val = _clean_text((fe.get("alternativeValue") if fe else "") or (uncertain_by_field.get(key, {}).get("alternativeValue") or ""), 140)
        if suggested.casefold() in _NON_VALUE_SET:
            suggested = ""
        if fe is not None:
            if suggested:
                fe["suggestedValue"] = suggested
            fe["value"] = ""
            fe["uncertain"] = True
            fe["needsConfirmation"] = True
        listing[key] = ""
        if key in uncertain_by_field:
            if suggested:
                uncertain_by_field[key]["suggestedValue"] = suggested
            if alt_val:
                uncertain_by_field[key]["alternativeValue"] = alt_val
            uncertain_by_field[key]["value"] = ""
        elif suggested or fe:
            uncertain_by_field[key] = {
                "field": key,
                "value": "",
                **({"suggestedValue": suggested} if suggested else {}),
                **({"alternativeValue": alt_val} if alt_val else {}),
                "sourcePhotoIndex": fe.get("sourcePhotoIndex") if fe else None,
                "sourcePhotoId": (fe.get("sourcePhotoId") or "") if fe else "",
                "sourcePhotoFilename": (fe.get("sourcePhotoFilename") or "") if fe else "",
                "reason": str((fe or {}).get("evidence") or f"Confirm {key} against grouped photos."),
            }

    return list(uncertain_by_field.values())


_CONDITION_LABELS = {
    "1000": "New with tags",
    "1500": "New without tags",
    "3000": "Pre-owned",
    "4000": "Pre-owned (Very Good)",
    "5000": "Pre-owned (Good)",
    "6000": "Pre-owned (Acceptable)",
}


def build_structured_description(listing: dict[str, Any], seller_location: str = "Kettering, Ohio") -> str:
    """Build clean, factual eBay HTML description with explicit visible condition callouts."""
    title = _clean_text(listing.get("title") or "Resale Item", 120)
    cid = str(listing.get("cid") or "3000").strip()
    cond_label = _CONDITION_LABELS.get(cid, "Pre-owned")
    issues = listing.get("conditionIssues") if isinstance(listing.get("conditionIssues"), list) else []
    cnote = _clean_text(listing.get("cnote") or "", 400)

    detail_rows = [
        ("Brand", listing.get("brand")),
        ("Model / Style", listing.get("model")),
        ("Department", listing.get("dept")),
        ("Type", listing.get("type")),
        ("Style", listing.get("style")),
        ("Size", listing.get("size")),
        ("Color", listing.get("color")),
        ("Material", listing.get("mat")),
        ("Pattern", listing.get("pat")),
        ("Sleeve Length", listing.get("slv")),
        ("Neckline", listing.get("nk")),
        ("Season", listing.get("sea")),
        ("Origin", listing.get("madeIn")),
        ("Tag / Style Code", listing.get("serialNumber")),
        ("Measurements", listing.get("measurements")),
    ]
    spec_items = "".join(
        f"<li><strong>{html.escape(label)}:</strong> {html.escape(_clean_text(val, 140))}</li>"
        for label, val in detail_rows
        if _is_usable_value(val) and _clean_text(val, 140).casefold() not in _SENTINEL_KEEP_VALUES
    )

    if issues:
        issue_bullets = "".join(
            f"<li><strong>{html.escape(str(iss.get('severity') or 'minor').title())}"
            + (f" ({html.escape(str(iss['location']))})" if iss.get("location") else "")
            + f":</strong> {html.escape(_clean_text(iss.get('issue'), 180))}</li>"
            for iss in issues[:6]
            if isinstance(iss, dict) and iss.get("issue")
        )
        cond_block = (
            f"<p><strong>Condition ({html.escape(cond_label)}):</strong> Please review noted visible wear:</p>"
            f"<ul>{issue_bullets}</ul>"
        )
    elif cnote and not cnote.lower().startswith("needs seller review"):
        cond_block = f"<p><strong>Condition ({html.escape(cond_label)}):</strong> {html.escape(cnote)}</p>"
    elif cid == "1000":
        cond_block = "<p><strong>Condition (New with tags):</strong> Retail tag attached; no visible wear or flaws observed in photos.</p>"
    else:
        cond_block = "<p><strong>Condition (Pre-owned):</strong> Clean overall with no major flaws noted in photos; please inspect all photos closely.</p>"

    specs_block = f"<ul>{spec_items}</ul>" if spec_items else ""
    loc = _clean_text(seller_location or "Kettering, Ohio", 80)
    return (
        f"<p><strong>{html.escape(title)}</strong></p>"
        f"{cond_block}"
        f"{specs_block}"
        f"<p>Ships from {html.escape(loc)}. 30-day returns accepted.</p>"
    )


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

    has_hang_tag = _has_hang_tag_signal(tag_readings, photo_roles, raw)
    concrete_issues = [iss for iss in condition_issues if _is_concrete_condition_flaw(iss)]
    nwt_override = has_hang_tag and not concrete_issues
    if nwt_override:
        condition_issues = []

    field_evidence = _normalize_field_evidence(raw.get("fieldEvidence"), raw, by_idx, tag_readings)

    filled_fields: dict[str, Any] = {}
    for fkey, fe in field_evidence.items():
        if not _is_usable_value(raw.get(fkey)) and _is_usable_value(fe.get("value")):
            filled_fields[fkey] = fe["value"]

    combined = {**raw, **filled_fields}
    raw_brand = _clean_text(combined.get("brand") or "", 140)
    for attr_key in ("brand", "madeIn", "mat", "color", "type", "style", "pat", "occ", "theme"):
        cur_attr = combined.get(attr_key)
        norm_attr = _normalize_attribute_casing(attr_key, cur_attr)
        if norm_attr and norm_attr != _clean_text(cur_attr, 140):
            filled_fields[attr_key] = norm_attr
            combined[attr_key] = norm_attr
            if attr_key in field_evidence:
                field_evidence[attr_key]["value"] = norm_attr

    raw_size_str = _clean_text(combined.get("size") or "", 80)
    clean_size = _normalize_shoe_size(raw_size_str, tag_readings, combined)
    if clean_size and clean_size != raw_size_str:
        filled_fields["size"] = clean_size
        combined["size"] = clean_size
        if "size" in field_evidence:
            field_evidence["size"]["value"] = clean_size

    clean_brand = _clean_text(combined.get("brand") or "", 140)
    clean_title = _normalize_title_casing(
        combined.get("title") or "",
        raw_size=raw_size_str,
        clean_size=clean_size,
        raw_brand=raw_brand,
        clean_brand=clean_brand,
    )
    if clean_title and clean_title != _clean_text(raw.get("title") or "", 120):
        filled_fields["title"] = clean_title
        combined["title"] = clean_title

    best_serial = _preferred_style_serial(tag_readings, combined.get("serialNumber"))
    if best_serial and best_serial != _clean_text(combined.get("serialNumber") or "", 80):
        filled_fields["serialNumber"] = best_serial
        combined["serialNumber"] = best_serial

    cleaned_raw_cnote = _clean_cnote_text(raw.get("cnote"))
    if nwt_override:
        filled_fields["cid"] = "1000"
        combined["cid"] = "1000"
        cnote = "New with retail hang tag attached; no visible wear or flaws observed in photos."
    elif str(raw.get("cid") or "").strip() == "1000" and not condition_issues:
        filled_fields["cid"] = "1000"
        combined["cid"] = "1000"
        cnote = cleaned_raw_cnote or "New with retail hang tag attached; no visible wear or flaws observed in photos."
    else:
        cnote = _format_condition_note(cleaned_raw_cnote, condition_issues)

    label_ocr = _clean_text(raw.get("labelOcr") or _format_label_ocr(tag_readings), 600)
    uncertain_fields, needs_review = collect_uncertainty_flags(
        combined, field_evidence, tag_readings, condition_issues, raw.get("uncertainFields")
    )
    specs = align_garment_item_specifics(combined)
    cover_rec = recommend_cover_photo(
        manifest,
        photo_roles,
        tag_readings,
        condition_issues,
        raw_suggested_idx=raw.get("suggestedCoverPhotoIndex"),
        raw_reason=raw.get("suggestedCoverReason"),
    )
    summary = build_photo_analysis_summary(
        manifest, tag_readings, condition_issues, uncertain_fields, analyzed_indices=analyzed_indices
    )
    return {
        **filled_fields,
        **({"labelOcr": label_ocr} if label_ocr else {}),
        "cnote": cnote,
        **({"itemSpecifics": specs} if specs else {}),
        **({"suggestedCoverPhotoIndex": cover_rec["photoIndex"]} if cover_rec.get("photoIndex") else {}),
        **({"suggestedCoverPhotoId": cover_rec["photoId"]} if cover_rec.get("photoId") else {}),
        **({"suggestedCoverReason": cover_rec["reason"]} if cover_rec.get("reason") else {}),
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
            norm_built = _normalize_attribute_casing(key, built["value"])
            listing[key] = norm_built
            built["value"] = norm_built
            field_ev[key] = built
            if isinstance(provenance, dict):
                provenance[key] = "Known from image" if built["sourceType"] in {"tag_text", "observed_visual"} else "Inferred"
        elif not _same_field_value(key, current_val, built["value"]):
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
        elif built.get("sourcePhotoIndex") and (
            not (field_ev.get(key) or {}).get("sourcePhotoIndex")
            or ((field_ev.get(key) or {}).get("uncertain") and not built.get("uncertain"))
        ):
            field_ev[key] = {**(field_ev.get(key) or {}), **built, "uncertain": False, "confidence": "high"}

    listing["fieldEvidence"] = field_ev
    raw_brand = _clean_text(listing.get("brand") or "", 140)
    for attr_key in ("brand", "madeIn", "mat", "color", "type", "style", "pat", "occ", "theme"):
        if _is_usable_value(listing.get(attr_key)):
            listing[attr_key] = _normalize_attribute_casing(attr_key, listing[attr_key])
    raw_size_str = _clean_text(listing.get("size") or "", 80)
    clean_size = _normalize_shoe_size(raw_size_str, listing["tagReadings"], listing)
    if clean_size:
        listing["size"] = clean_size
    if listing.get("title"):
        listing["title"] = _normalize_title_casing(
            listing["title"],
            raw_size=raw_size_str,
            clean_size=clean_size,
            raw_brand=raw_brand,
            clean_brand=_clean_text(listing.get("brand") or "", 140),
        )
    best_serial = _preferred_style_serial(listing["tagReadings"], listing.get("serialNumber"))
    if best_serial:
        listing["serialNumber"] = best_serial
    if listing["tagReadings"]:
        listing["labelOcr"] = _clean_text(_format_label_ocr(listing["tagReadings"]), 600)
    concrete_issues = [iss for iss in listing["conditionIssues"] if _is_concrete_condition_flaw(iss)]
    if _has_hang_tag_signal(listing["tagReadings"], listing["photoRoles"], listing) and not concrete_issues:
        listing["conditionIssues"] = []
        listing["cid"] = "1000"
        listing["cnote"] = "New with retail hang tag attached; no visible wear or flaws observed in photos."
    elif new_issues or _clean_cnote_text(listing.get("cnote")) != _clean_text(listing.get("cnote"), 400):
        listing["cnote"] = _format_condition_note(str(listing.get("cnote") or ""), listing["conditionIssues"])
    listing["itemSpecifics"] = align_garment_item_specifics(listing)

    uncertain_fields, extra_review = collect_uncertainty_flags(
        listing, field_ev, listing["tagReadings"], listing["conditionIssues"], focus_parsed.get("uncertainFields")
    )
    non_applicable = _non_applicable_fields_for_listing(listing)
    resolved_fields = {
        k for k, fe in field_ev.items()
        if isinstance(fe, dict) and fe.get("uncertain") is False and fe.get("confidence") in {"high", "medium"}
    }
    prior_unc = [
        u for u in (listing.get("uncertainFields") or [])
        if isinstance(u, dict) and u.get("field") not in non_applicable and u.get("field") not in resolved_fields
    ]
    listing["uncertainFields"] = _dedup_dicts(prior_unc, uncertain_fields, ("field",))
    filtered_needs = [
        nr for nr in needs_review
        if not (isinstance(nr, dict) and nr.get("field") in (non_applicable | resolved_fields))
    ]
    listing["needsReview"] = _dedup_dicts(filtered_needs, extra_review, ("field", "reason"))

    prev_summary = listing.get("photoAnalysisSummary") if isinstance(listing.get("photoAnalysisSummary"), dict) else {}
    prev_indices = list(prev_summary.get("analyzedPhotoIndices") or [])
    merged_indices = sorted(set(prev_indices) | set(focus_indices or [m["photoIndex"] for m in manifest]))
    passes = list(dict.fromkeys([*(prev_summary.get("passesRun") or ["primary_grouped_pass"]), pass_name]))
    cover_rec = recommend_cover_photo(
        manifest,
        listing["photoRoles"],
        listing["tagReadings"],
        listing["conditionIssues"],
        raw_suggested_idx=focus_parsed.get("suggestedCoverPhotoIndex") or listing.get("suggestedCoverPhotoIndex"),
        raw_reason=focus_parsed.get("suggestedCoverReason") or listing.get("suggestedCoverReason"),
    )
    if cover_rec.get("photoIndex"):
        listing["suggestedCoverPhotoIndex"] = cover_rec["photoIndex"]
    if cover_rec.get("photoId"):
        listing["suggestedCoverPhotoId"] = cover_rec["photoId"]
    if cover_rec.get("reason"):
        listing["suggestedCoverReason"] = cover_rec["reason"]
    listing["photoAnalysisSummary"] = build_photo_analysis_summary(
        manifest,
        listing["tagReadings"],
        listing["conditionIssues"],
        listing["uncertainFields"],
        analyzed_indices=merged_indices,
        passes_run=passes,
    )
    return listing
