import base64
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

import requests
from PIL import Image, UnidentifiedImageError

from .ebay_pricing import enrich_with_ebay_active_pricing
from .evidence import has_confirmed_value, normalize_evidence
from .garment_photo_analysis import (
    build_grouped_garment_prompt,
    build_photo_manifest,
    build_tag_condition_focus_prompt,
    merge_focus_pass_into_listing,
    normalize_grouped_photo_analysis,
    prepare_focus_image_data_url,
    select_photos_for_focus_pass,
    select_photos_for_primary_pass,
)
from .schema import normalize_listing, parse_model_json
from .title_optimizer import optimize_title


def _register_heic_support() -> bool:
    try:
        from pillow_heif import register_heif_opener
    except ImportError:
        return False
    register_heif_opener()
    return True


HEIC_SUPPORT_ENABLED = _register_heic_support()


ZAI_DEFAULT_BASE_URL = "https://api.z.ai/api/paas/v4/"
ZAI_DEFAULT_MODEL = "glm-4.6v-flash"
# Current Groq multimodal model documented for image inputs and JSON mode.
# Existing deployments may still have the former Llama 4 IDs in GROQ_MODEL;
# _groq_model() maps those stale values to this supported model.
GROQ_DEFAULT_MODEL = "qwen/qwen3.8-27b"
GROQ_FALLBACK_MODEL = "qwen/qwen3.8-27b"
NVIDIA_DEFAULT_VISION_MODEL = "z-ai/glm-5.3-flash"
NVIDIA_FAST_FALLBACK_VISION_MODEL = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
MAX_PROVIDER_IMAGES = 5
MAX_ZAI_IMAGES = 3
MAX_ZAI_REQUEST_BYTES = 7 * 1024 * 1024
MAX_GROQ_IMAGES = 3
MAX_GROQ_REQUEST_BYTES = 4 * 1024 * 1024
TRANSIENT_STATUS_CODES = {429, 502, 503}
# Keep time for Flask to serialize a structured response before Heroku's
# routing limit. The cap applies even when an old Config Var requests longer.
DEFAULT_ANALYZE_DEADLINE_SECONDS = 22.0
MAX_ANALYZE_DEADLINE_SECONDS = 22.0
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 8.0
MAX_WORKER_PROVIDER_TIMEOUT_SECONDS = 40.0
MAX_PROVIDER_RETRY_DELAY_SECONDS = 3.0
ZAI_IMAGE_MAX_EDGE = 896
ZAI_IMAGE_RETRY_MAX_EDGE = 640
ZAI_IMAGE_QUALITY = 72
ZAI_IMAGE_RETRY_QUALITY = 64
ZAI_REQUEST_LOCK = threading.Lock()
# Hosted providers are attempted only when selected explicitly or through the
# one-shot alternate action. Z.AI stays opt-in while its account limits settle.
DEFAULT_HOSTED_PROVIDER_ORDER = ("groq", "openrouter", "nvidia")
PROVIDER_CALLERS = frozenset({"zai", "openrouter", "groq", "nvidia"})
DEFAULT_PROVIDER_COOLDOWN_SECONDS = 90
PROVIDER_COOLDOWNS: dict[str, float] = {}
VISION_RESULT_CACHE_TTL_SECONDS = 900
RATE_LIMIT_CODES = frozenset({"1305", "rate_limit", "rate_limited", "rate_limit_exceeded"})
UNAVAILABLE_HINTS = ("rate limit", "rate_limit", "temporarily unavailable", "capacity", "overloaded", "service unavailable")

PROMPT = """You are an eBay listing assistant. Inspect every supplied clothing, shoe, or bag photo.
Return one concise JSON object only with these keys:
title, price, cid, cnote, cat, brand, model, size, color, dept, type, style, theme, mat, pat,
slv, nk, sea, occ, st, vin, desc, notes, madeIn, serialNumber, measurements.
Use Not visible when evidence is missing. Do not guess brand, size, material,
country, serial number, measurements, condition, category, authenticity, or vintage.
Use only these category IDs when confident: women's tops 15724; dresses 63861;
women's jeans/pants 63867; women's sweaters/cardigans 11484; jackets/coats 57988;
skirts 63866; activewear pants/leggings 185100; men's T-shirts 15687; men's jeans
11483; men's casual shirts/polos 57990; men's sweaters/hoodies 11484; men's
sweatshirts/hoodies 155183; men's casual/boat/loafers 93427; men's athletic, trail running, and hiking shoes/sneakers
15709; women's athletic shoes 95672; girls' tops 51581; baby/toddler tops (2T-5T) 175525;
handbags/totes/cooler bags 169291; backpacks 169284. Bags need sleeve length,
neckline, size, and size type as N/A - bag. Shoes need sleeve length and neckline as
N/A - footwear. Never claim luxury authentication."""

ZAI_PROMPT = """Inspect the resale item photos and return one JSON object only.
Keys: title, price, cid, cnote, cat, brand, model, size, color, dept, type, style, theme, mat,
pat, slv, nk, sea, occ, st, vin, desc, notes, madeIn, serialNumber,
measurements. Read visible labels/tags; use Not visible when missing. Price is a
conservative Buy It Now estimate only, not sold comps. Never claim luxury
authentication."""


class ProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        status_code: int = 502,
        failures: list[dict[str, Any]] | None = None,
        *,
        provider: str | None = None,
        model: str | None = None,
        category: str | None = None,
        retryable: bool = False,
        safe_message: str | None = None,
        retry_after_seconds: int | None = None,
        can_try_alternate: bool = False,
        alternate_provider: str | None = None,
        all_providers_unavailable: bool = False,
        upstream_error: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.failures = failures or []
        self.provider = provider
        self.model = model
        self.category = category or _category_for_status(status_code)
        self.retryable = retryable
        self.safe_message = safe_message
        self.retry_after_seconds = retry_after_seconds
        self.can_try_alternate = can_try_alternate
        self.alternate_provider = alternate_provider
        self.all_providers_unavailable = all_providers_unavailable
        self.upstream_error = upstream_error or {}


@dataclass
class UploadedImage:
    data: bytes
    mime_type: str
    filename: str = "image.jpg"
    photo_id: str = ""
    position: int = 0
    is_cover: bool = False

    @property
    def data_url(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{encoded}"


def configured_providers() -> dict[str, bool]:
    return {
        "zai": bool(os.environ.get("ZAI_API_KEY")),
        "openrouter": bool(os.environ.get("OPENROUTER_API_KEY")),
        "groq": bool(os.environ.get("GROQ_API_KEY")),
        "nvidia": bool(os.environ.get("NVIDIA_NIM_BASE_URL") and os.environ.get("NVIDIA_NIM_API_KEY") and os.environ.get("NVIDIA_CATEGORY_MODEL")),
    }


def demo_mode() -> bool:
    return os.environ.get("DEMO_MODE", "false").lower() in {"1", "true", "yes", "on"}


def analyze_images(images: list[UploadedImage], context: dict[str, Any] | None = None) -> dict[str, Any]:
    if not images:
        raise ProviderError("At least one image is required.", 400)
    if len(images) > MAX_PROVIDER_IMAGES:
        raise ProviderError("Upload one to five images.", 400, category="invalid_request")
    context = context or {}
    context.setdefault("deadline", time.monotonic() + _analysis_deadline_seconds())
    compact_images = images[:MAX_PROVIDER_IMAGES]
    # Recursive fallback calls preserve prior sanitized provider failures so a
    # successful alternate result can still explain why the first provider was
    # bypassed. Never store raw upstream responses or credentials here.
    failures = list(context.get("_prior_failures") or [])
    plan = _provider_plan(context)
    if not plan:
        if demo_mode():
            return _demo_listing()
        raise ProviderError(
            "Hosted analysis is not configured. Set PRIMARY_VISION_PROVIDER=groq with GROQ_API_KEY in Heroku Config Vars, or enable DEMO_MODE=true for development only.",
            503,
            category="configuration",
            retryable=False,
        )

    selected = plan["selected"]
    caller = plan["caller"]
    retry_after_from_cooldown = _cooldown_remaining_seconds(selected)
    if retry_after_from_cooldown > 0:
        failures.append(_failure(selected, _model_for_provider(selected), 429, "rate_limit", True))
        if not _has_remaining_alternate(plan, context):
            raise _rate_limited_error(plan, selected, retry_after_from_cooldown, failures)
    elif _remaining_seconds(context) < 5:
        failures.append(_failure(selected, _model_for_provider(selected), 504, "timeout", False))
    else:
        try:
            raw = caller(compact_images, context)
            try:
                parsed = parse_model_json(raw)
            except ValueError as exc:
                raise ProviderError(
                    "Provider returned malformed JSON.",
                    502,
                    provider=selected,
                    model=_model_for_provider(selected),
                    category="malformed_json",
                    retryable=False,
                ) from exc
            grouped = normalize_grouped_photo_analysis(
                parsed,
                compact_images,
                analyzed_indices=context.get("analyzed_photo_indices"),
            )
            merged_raw = _merge_grouped_raw_fields(parsed, grouped)
            normalized = normalize_listing(merged_raw)
            result = normalized if context.get("skip_active_pricing") else enrich_with_ebay_active_pricing(
                normalized, timeout=min(5.0, _request_timeout(context))
            )
            title_plan = optimize_title(result, category_name=str(result.get("categoryName") or ""))
            if title_plan.get("title"):
                result["titleOriginal"] = result.get("title")
                result["title"] = title_plan["title"]
                result["titleOptimized"] = True
            else:
                result["titleOptimized"] = False
            result["titleCandidates"] = title_plan.get("candidates", {})
            result["titleSeoMetadata"] = title_plan.get("seoMetadata", {})
            _attach_grouped_analysis_metadata(result, merged_raw, grouped, selected)
            hints = _analysis_hints(context)
            if hints:
                result["analysisHints"] = hints
                result["analysisHintFields"] = list(hints)
            result["provider"] = selected
            if selected == "nvidia" and context.get("nvidiaModelUsed"):
                result["providerModel"] = str(context["nvidiaModelUsed"])
            result["demo"] = False
            if failures:
                result["providerFailures"] = failures
            return result
        except ProviderError as exc:
            failures.append(_failure(
                selected,
                exc.model or _model_for_provider(selected),
                exc.status_code,
                exc.category,
                exc.retryable,
                exc.safe_message,
            ))
            _log_provider(selected, exc.status_code, exc.category, exc.retryable)
            if _should_trip_circuit(exc.status_code, exc.category, exc.upstream_error):
                cooldown_seconds = _set_provider_cooldown(selected, exc.retry_after_seconds)
                # A transient provider failure should not end the request when
                # another configured image provider can still run inside the
                # overall deadline. Preserve the circuit cooldown and continue.
                if not _has_remaining_alternate(plan, context):
                    raise _rate_limited_error(plan, selected, cooldown_seconds, failures) from exc
        except Exception:
            failures.append(_failure(selected, _model_for_provider(selected), 502, "provider_error", False))
            _log_provider(selected, 502, "provider_error", False)

    # If the first alternate is unavailable or times out, continue to the next
    # configured provider within the same request instead of returning a 502.
    # The frontend's one-click retry sets try_alternate; fallback_index prevents
    # loops while preserving the original request deadline.
    if plan.get("alternates"):
        fallback_index = int(context.get("fallback_index", -1 if not context.get("try_alternate") else 0))
        alternates = plan.get("alternates", [])
        if fallback_index + 1 < len(alternates) and _remaining_seconds(context) >= 5:
            next_context = dict(context)
            next_context["try_alternate"] = True
            next_context["fallback_index"] = fallback_index + 1
            next_context["_prior_failures"] = failures
            return analyze_images(compact_images, next_context)

    if demo_mode():
        demo = _demo_listing()
        demo["providerFailures"] = failures
        return demo
    raise ProviderError("Configured vision provider failed. No demo listing was generated.", 502, failures)


def _merge_grouped_raw_fields(parsed: dict[str, Any], grouped: dict[str, Any]) -> dict[str, Any]:
    merged = dict(parsed)
    for key in ("brand", "title", "cid", "cat", "dept", "color", "type", "style", "size", "mat", "madeIn", "serialNumber", "cnote"):
        gval = grouped.get(key)
        if gval in (None, ""):
            continue
        if key in {"brand", "title", "cid", "cnote", "mat", "color", "type", "style", "serialNumber", "dept", "cat", "size", "madeIn"} or not has_confirmed_value(merged.get(key)):
            merged[key] = gval
    if "cnote" in grouped and not grouped.get("cnote"):
        merged["cnote"] = ""
    raw_notes = str(merged.get("notes") or "").strip()
    if raw_notes.casefold() in {"not visible", "unknown", "n/a", "none"}:
        merged["notes"] = ""
    if isinstance(grouped.get("itemSpecifics"), dict) and grouped["itemSpecifics"]:
        existing_specs = merged.get("itemSpecifics") if isinstance(merged.get("itemSpecifics"), dict) else {}
        merged["itemSpecifics"] = {**existing_specs, **grouped["itemSpecifics"]}
    return merged


def _attach_grouped_analysis_metadata(
    result: dict[str, Any],
    merged_raw: dict[str, Any],
    grouped: dict[str, Any],
    selected: str,
) -> None:
    for key, default_val in (
        ("tagReadings", []),
        ("conditionIssues", []),
        ("photoRoles", []),
        ("fieldEvidence", {}),
        ("uncertainFields", []),
        ("needsReview", []),
        ("photoAnalysisSummary", {}),
    ):
        result[key] = grouped.get(key) or default_val
    for scalar_key in ("suggestedCoverPhotoIndex", "suggestedCoverPhotoId", "suggestedCoverReason"):
        if grouped.get(scalar_key) not in (None, ""):
            result[scalar_key] = grouped[scalar_key]
    if grouped.get("labelOcr"):
        result["labelOcr"] = grouped["labelOcr"]
    if grouped.get("cnote") and (
        not str(result.get("cnote") or "").strip()
        or str(result.get("cnote") or "").startswith("Needs seller review.")
    ):
        result["cnote"] = grouped["cnote"]
    if isinstance(grouped.get("itemSpecifics"), dict) and grouped["itemSpecifics"]:
        existing_specs = result.get("itemSpecifics") if isinstance(result.get("itemSpecifics"), dict) else {}
        result["itemSpecifics"] = {**grouped["itemSpecifics"], **existing_specs}
    result["attributeEvidence"] = normalize_evidence(
        merged_raw,
        source=f"vision:{selected}",
        default_evidence="Extracted from submitted listing images; seller confirmation required.",
        field_evidence=grouped.get("fieldEvidence"),
    )


def vision_result_cache_key(images: list[UploadedImage], context: dict[str, Any]) -> str:
    digest = hashlib.sha256()
    for image in images:
        digest.update(len(image.data).to_bytes(8, "big"))
        digest.update(image.data)
    cache_context = {
        "model": _groq_model(),
        "hints": _analysis_hints(context),
        "seller": context.get("seller_defaults") or {},
        "photos": [
            (image.photo_id, image.filename, image.position, image.is_cover)
            for image in images
        ],
        "promptVersion": 2,
    }
    digest.update(json.dumps(cache_context, sort_keys=True, default=str).encode("utf-8"))
    return digest.hexdigest()


def get_cached_vision_result(cache_key: str) -> dict[str, Any] | None:
    from .commerce_agent import connect, init_db, utc_now

    init_db()
    with connect() as db:
        row = db.execute("SELECT result_json, expires_at FROM vision_result_cache WHERE cache_key=?", (cache_key,)).fetchone()
        if not row:
            return None
        if str(row["expires_at"]) <= utc_now():
            db.execute("DELETE FROM vision_result_cache WHERE cache_key=?", (cache_key,))
            return None
        value = row["result_json"]
        return json.loads(value) if isinstance(value, str) else value


def cache_vision_result(cache_key: str, result: dict[str, Any]) -> None:
    from .commerce_agent import connect, init_db, utc_now

    init_db()
    now = datetime.now(timezone.utc)
    with connect() as db:
        db.execute(
            "INSERT INTO vision_result_cache(cache_key,result_json,expires_at,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(cache_key) DO UPDATE SET result_json=excluded.result_json,expires_at=excluded.expires_at,created_at=excluded.created_at",
            (cache_key, json.dumps(result, ensure_ascii=False), (now + timedelta(seconds=VISION_RESULT_CACHE_TTL_SECONDS)).isoformat(), utc_now()),
        )
        db.execute("DELETE FROM vision_result_cache WHERE expires_at<=?", (now.isoformat(),))


def audit_listing_with_nvidia(
    images: list[UploadedImage], listing: dict[str, Any] | None = None, timeout_seconds: int = 8
) -> dict[str, Any]:
    started_at = time.monotonic()
    selected_images, selected_manifest = select_photos_for_primary_pass(images, 2)
    manifest_text = "\n".join(
        f"- Photo #{m['photoIndex']}: {m['filename']} ({m['roleHint']})"
        for m in selected_manifest
    )
    prompt = (
        "Independently inspect the photos for additional listing evidence that a first-pass item listing may miss. "
        f"Supplied photos:\n{manifest_text}\n"
        "Return JSON only with exactly: "
        "observations (array of {field, value, photoIndex, sourceType, confidence, uncertain, evidence}), "
        "visibleFlaws (array of strings or {issue, severity, location, photoIndex, evidence}), "
        "tagText (array of strings or {photoIndex, tagType, rawText, readability, confidence, uncertain}). "
        "Cite the exact 1-based photoIndex above. Include only fields that are clearly visible and useful, "
        "readable tag/label wording, and visible wear or damage. Do not infer hidden facts, "
        "write a replacement listing, or repeat observations without specific image evidence. "
        + (f" Compare against this first-pass listing: {json.dumps(listing, ensure_ascii=True, default=str)[:5000]}" if listing else "")
    )
    deadline = time.monotonic() + max(3, timeout_seconds + 2)
    context = {
        "background_worker": True,
        "provider_timeout_seconds": max(3, timeout_seconds),
        "deadline": deadline,
        "audit_prompt": prompt,
        "nvidia_audit_only": True,
        "photo_manifest": selected_manifest,
    }
    parsed = parse_model_json(_nvidia(selected_images, context))
    return {
        "providerSeconds": round(time.monotonic() - started_at, 3),
        "observations": _audit_entries(parsed.get("observations"), ("field", "value", "evidence", "photoIndex", "sourceType", "confidence", "uncertain")),
        "visibleFlaws": _audit_strings(parsed.get("visibleFlaws")),
        "tagText": _audit_strings(parsed.get("tagText")),
        "rawVisibleFlaws": parsed.get("visibleFlaws") if isinstance(parsed.get("visibleFlaws"), list) else [],
        "rawTagText": parsed.get("tagText") if isinstance(parsed.get("tagText"), list) else [],
    }


def run_tag_and_condition_focus_pass(
    images: list[UploadedImage],
    first_pass_listing: dict[str, Any],
    context: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Run a second hosted-vision pass on skipped, tag, or detail photos when warranted."""
    if not images or not isinstance(first_pass_listing, dict):
        return None
    ctx = dict(context or {})
    if _remaining_seconds(ctx) < 6:
        return None
    summary = first_pass_listing.get("photoAnalysisSummary") if isinstance(first_pass_listing.get("photoAnalysisSummary"), dict) else {}
    already = {int(i) for i in (summary.get("analyzedPhotoIndices") or []) if str(i).isdigit()}
    focus_images, focus_manifest = select_photos_for_focus_pass(
        images, first_pass_listing, max_images=3, already_indices=already
    )
    if not focus_images:
        return None

    try:
        plan = _provider_plan(ctx)
    except ProviderError:
        return None
    if not plan:
        return None

    focus_ctx = {
        **ctx,
        "photo_manifest": focus_manifest,
        "custom_prompt": build_tag_condition_focus_prompt(focus_manifest, first_pass_listing),
        "use_focus_image_prep": True,
        "skip_primary_photo_reselect": True,
    }
    try:
        raw = plan["caller"](focus_images, focus_ctx)
        parsed = parse_model_json(raw)
    except Exception:
        return None

    merged = merge_focus_pass_into_listing(
        dict(first_pass_listing),
        parsed,
        images,
        pass_name=f"tag_condition_focus:{plan['selected']}",
        focus_indices=[m["photoIndex"] for m in focus_manifest],
    )
    merged["attributeEvidence"] = normalize_evidence(
        merged,
        source=f"vision:{plan['selected']}",
        default_evidence="Observed in focused tag & condition photo pass; verify before approval.",
        field_evidence=merged.get("fieldEvidence"),
    )
    return merged


def _audit_entries(value: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    entries: list[dict[str, Any]] = []
    for entry in value[:30]:
        if not isinstance(entry, dict) or not str(entry.get("field") or "").strip():
            continue
        item: dict[str, Any] = {}
        for key in keys:
            raw_val = entry.get(key)
            if raw_val in (None, ""):
                continue
            if isinstance(raw_val, (bool, int)):
                item[key] = raw_val
            else:
                item[key] = str(raw_val)[:300]
        for base_k in ("field", "value", "evidence"):
            item.setdefault(base_k, "")
        entries.append(item)
    return entries


def _audit_strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for entry in value:
        if isinstance(entry, dict):
            text = str(entry.get("rawText") or entry.get("issue") or entry.get("evidence") or "").strip()[:300]
        else:
            text = str(entry).strip()[:300]
        if text and text not in out:
            out.append(text)
        if len(out) >= 30:
            break
    return out


def _has_remaining_alternate(plan: dict[str, Any], context: dict[str, Any]) -> bool:
    alternates = plan.get("alternates", [])
    index = int(context.get("fallback_index", -1 if not context.get("try_alternate") else 0))
    next_index = index + 1 if index >= 0 else 0
    return bool(alternates) and next_index < len(alternates) and _remaining_seconds(context) >= 5


def _provider_plan(context: dict[str, Any] | None = None):
    context = context or {}
    try_alternate = bool(context.get("try_alternate"))
    selected = os.environ.get("PRIMARY_VISION_PROVIDER", "").strip().lower()
    callers = {
        "zai": ("ZAI_API_KEY", _zai),
        "openrouter": ("OPENROUTER_API_KEY", _openrouter),
        "groq": ("GROQ_API_KEY", _groq),
        "nvidia": ("NVIDIA_NIM_API_KEY", _nvidia),
    }
    if selected and selected not in callers:
        raise ProviderError(
            "Unsupported PRIMARY_VISION_PROVIDER. Use groq, openrouter, or nvidia.",
            503,
            category="configuration",
        )
    configured = _configured_provider_order(callers)
    # NVIDIA can legitimately require longer image inference than a Heroku web
    # request safely allows. Standard browser analysis therefore uses Groq and
    # OpenRouter; the dedicated NVIDIA worker route selects NVIDIA explicitly
    # and persists the request before any long-running inference begins.
    if context.get("web_request") and selected != "nvidia":
        configured = [name for name in configured if name != "nvidia"]
    if not configured:
        return None
    override = str(context.get("provider_override") or "").strip().lower()
    if override:
        if override not in configured:
            raise ProviderError(
                f"Requested analysis provider is not configured: {override}.",
                503,
                category="configuration",
                retryable=False,
            )
        primary = override
        fallback_order = [value.strip().lower() for value in os.environ.get("VISION_PROVIDER_FALLBACK_ORDER", "nvidia,openrouter,groq").split(",") if value.strip()]
        if context.get("web_request") and selected != "nvidia":
            fallback_order = [name for name in fallback_order if name != "nvidia"]
        alternates = [name for name in fallback_order if name in configured and name != primary]
        fallback_index = int(context.get("fallback_index", -1 if not try_alternate else 0))
        chosen = alternates[fallback_index] if try_alternate and fallback_index < len(alternates) else primary
        return {
            "selected": chosen,
            "caller": callers[chosen][1],
            "primary": primary,
            "alternate": alternates[0] if alternates else None,
            "alternates": alternates,
            "configured": configured,
            "try_alternate": try_alternate,
        }
    if selected and selected in configured:
        primary = selected
    elif selected and selected not in configured:
        missing_key = callers[selected][0]
        raise ProviderError(
            "Unsupported PRIMARY_VISION_PROVIDER. Set PRIMARY_VISION_PROVIDER=groq.",
            503,
            category="configuration",
            retryable=False,
        )
    else:
        primary = configured[0]
    # Prefer an explicitly configured image-capable provider over generic/free
    # OpenRouter routing. The free OpenRouter model may be text-only even when
    # its API key is present, which is not suitable for Analyze image uploads.
    configured_fallback_order = [value.strip().lower() for value in os.environ.get("VISION_PROVIDER_FALLBACK_ORDER", "nvidia,openrouter,groq").split(",") if value.strip()]
    if context.get("web_request") and selected != "nvidia":
        configured_fallback_order = [name for name in configured_fallback_order if name != "nvidia"]
    alternate_priority = tuple(configured_fallback_order)
    alternates = [name for name in alternate_priority if name in configured and name != primary]
    fallback_index = int(context.get("fallback_index", -1 if not try_alternate else 0))
    chosen = alternates[fallback_index] if (try_alternate and alternates and fallback_index < len(alternates)) else primary
    if try_alternate and not alternates:
        raise ProviderError(
            "No alternate hosted provider is configured. Configure the fallback providers in VISION_PROVIDER_FALLBACK_ORDER.",
            503,
            category="configuration",
            retryable=False,
        )
    return {
        "selected": chosen,
        "caller": callers[chosen][1],
        "primary": primary,
        "alternate": alternates[0] if alternates else None,
        "alternates": alternates,
        "configured": configured,
        "try_alternate": try_alternate,
    }


def _select_provider_photos(
    images: list[UploadedImage], max_images: int, context: dict[str, Any]
) -> list[UploadedImage]:
    if context.get("skip_primary_photo_reselect"):
        selected = images[:max_images]
        manifest = context.get("photo_manifest") or build_photo_manifest(selected)
    else:
        selected, manifest = select_photos_for_primary_pass(images, max_images)
        context["photo_manifest"] = manifest
    context["analyzed_photo_indices"] = [int(entry["photoIndex"]) for entry in manifest]
    return selected


def _encode_provider_image(
    image: UploadedImage,
    context: dict[str, Any],
    *,
    max_edge: int = ZAI_IMAGE_MAX_EDGE,
    quality: int = ZAI_IMAGE_QUALITY,
    allow_raw: bool = False,
) -> str:
    if context.get("use_focus_image_prep"):
        return prepare_focus_image_data_url(image, max_edge=1280, quality=85)
    if allow_raw:
        return image.data_url
    return _compressed_data_url(image, max_edge, quality)


def _zai(images: list[UploadedImage], context: dict[str, Any]) -> str:
    model = _zai_model()
    if not _looks_like_vision_model(model):
        raise ProviderError(
            "Configured Z.AI model does not appear to support vision.",
            400,
            provider="zai",
            model=model,
            category="non_vision_model",
            retryable=False,
        )
    images = _select_provider_photos(images, MAX_ZAI_IMAGES, context)
    acquired = ZAI_REQUEST_LOCK.acquire(timeout=_zai_lock_timeout(context))
    if not acquired:
        raise ProviderError(
            "Z.AI analysis is already running.",
            429,
            provider="zai",
            model=model,
            category="rate_limited",
            retryable=True,
            safe_message="Z.AI is already analyzing another item. Please retry shortly.",
        )
    try:
        try:
            return _zai_once(images, context, model, ZAI_IMAGE_MAX_EDGE, ZAI_IMAGE_QUALITY)
        except ProviderError as exc:
            if exc.category != "timeout" or _remaining_seconds(context) < 8:
                raise
            print(f"[provider] zai retrying timeout with smaller images model={model}")
            return _zai_once(images, context, model, ZAI_IMAGE_RETRY_MAX_EDGE, ZAI_IMAGE_RETRY_QUALITY)
    finally:
        ZAI_REQUEST_LOCK.release()


def _zai_once(images: list[UploadedImage], context: dict[str, Any], model: str, max_edge: int, quality: int) -> str:
    content = [{"type": "image_url", "image_url": {"url": _encode_provider_image(image, context, max_edge=max_edge, quality=quality)}} for image in images]
    content.append({"type": "text", "text": _zai_prompt(context)})
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.1,
        "max_tokens": 800,
        "stream": False,
    }
    _reject_oversized_zai_payload(content, model)
    return _post_openai_compatible("zai", model, _zai_chat_url(), os.environ["ZAI_API_KEY"], payload, context)


def _openrouter(images: list[UploadedImage], context: dict[str, Any]) -> str:
    configured_model = os.environ.get("OPENROUTER_MODEL", "").strip()
    # openrouter/free can resolve to a text-only model. Use a current free
    # multimodal model unless the operator has explicitly selected a model.
    model = configured_model or "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    if model == "openrouter/free":
        model = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    selected_images = _select_provider_photos(images, MAX_PROVIDER_IMAGES, context)
    content = [{"type": "text", "text": _prompt(context)}]
    content.extend({"type": "image_url", "image_url": {"url": _encode_provider_image(image, context, allow_raw=True)}} for image in selected_images)
    response = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://hht-catalog-b34ed1b32417.herokuapp.com/",
            "X-Title": "HHT Catalog",
        },
        json={
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.1,
            "max_tokens": 1400,
            "response_format": {"type": "json_object"},
        },
        timeout=_request_timeout(context),
    )
    return _chat_response(response)


def _groq(images: list[UploadedImage], context: dict[str, Any]) -> str:
    model = _groq_model()
    selected_images = _select_provider_photos(images, MAX_GROQ_IMAGES, context)
    content = [{"type": "text", "text": _groq_prompt(context)}]
    content.extend({"type": "image_url", "image_url": {"url": _encode_provider_image(image, context)}} for image in selected_images)
    try:
        return _groq_once(model, content, context)
    except ProviderError as exc:
        fallback = _groq_fallback_model()
        if exc.status_code != 404 or fallback == model or _remaining_seconds(context) < 5:
            raise
        print(f"[provider] groq model unavailable; retrying supported fallback model={fallback}")
        return _groq_once(fallback, content, context)


def _groq_once(model: str, content: list[dict[str, Any]], context: dict[str, Any]) -> str:
    is_worker = bool(context.get("background_worker"))
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.1,
        "max_completion_tokens": 2048 if is_worker else 900,
    }
    if is_worker:
        payload["response_format"] = {"type": "json_object"}
    _reject_oversized_payload("groq", model, content, MAX_GROQ_REQUEST_BYTES)
    return _post_openai_compatible("groq", model, "https://api.groq.com/openai/v1/chat/completions", os.environ["GROQ_API_KEY"], payload, context)


def _nvidia(images: list[UploadedImage], context: dict[str, Any]) -> str:
    models = _nvidia_models()
    if context.get("nvidia_audit_only"):
        models = models[:1]
    model = models[0] if models else ""
    base_url = (os.environ.get("NVIDIA_NIM_BASE_URL") or "https://integrate.api.nvidia.com/v1").rstrip("/")
    if not model:
        raise ProviderError("NVIDIA category model is not configured.", 503, provider="nvidia", category="configuration")
    selected_images = _select_provider_photos(images, 2, context)
    max_edge = 896 if context.get("background_worker") or context.get("nvidia_audit_only") else 640
    quality = 78 if context.get("background_worker") or context.get("nvidia_audit_only") else 70
    content = [{"type": "text", "text": str(context.get("audit_prompt") or _prompt(context))}]
    content.extend({"type": "image_url", "image_url": {"url": _encode_provider_image(image, context, max_edge=max_edge, quality=quality)}} for image in selected_images)
    last_error: ProviderError | None = None
    for index, model in enumerate(models):
        payload = _nvidia_payload(model, content)
        try:
            raw = _post_openai_compatible("nvidia", model, f"{base_url}/chat/completions", os.environ["NVIDIA_NIM_API_KEY"], payload, context)
            context["nvidiaModelUsed"] = model
            return raw
        except ProviderError as exc:
            last_error = exc
            if index + 1 >= len(models) or not _can_try_nvidia_model_fallback(exc):
                raise
            print(f"[provider] nvidia model unavailable status={exc.status_code} category={exc.category}; trying fallback model={models[index + 1]}")
    if last_error:
        raise last_error
    raise ProviderError("NVIDIA category model is not configured.", 503, provider="nvidia", category="configuration")


def _nvidia_models() -> list[str]:
    configured_model = (os.environ.get("NVIDIA_CATEGORY_MODEL") or "").strip()
    fallback = (os.environ.get("NVIDIA_FALLBACK_VISION_MODEL") or NVIDIA_FAST_FALLBACK_VISION_MODEL).strip()
    if configured_model in {"meta/llama-3.2-11b-vision-instruct", ""}:
        # The earlier 11B alias reached EOL; prefer fast Omni vision first and GLM second.
        return list(dict.fromkeys(model for model in (fallback, NVIDIA_DEFAULT_VISION_MODEL) if model))
    return list(dict.fromkeys(model for model in (configured_model, fallback) if model))


def _nvidia_payload(model: str, content: list[dict[str, Any]]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.1,
        "max_completion_tokens": 1800,
        "stream": False,
    }
    if model.startswith("z-ai/glm"):
        # GLM-5.3 Flash defaults to maximum reasoning. Listing extraction is
        # short structured work, so request low reasoning and hide it.
        payload["reasoning_effort"] = "low"
        payload["chat_template_kwargs"] = {"clear_thinking": True}
    elif "nemotron-3-nano-omni" in model.lower():
        # NVIDIA's documented Omni image example disables thinking for direct
        # image descriptions; that is also the lower-latency fit here.
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    return payload


def _can_try_nvidia_model_fallback(exc: ProviderError) -> bool:
    return exc.category in {"timeout", "transport", "server_error", "not_found", "request_error"}


def _post_openai_compatible(
    provider: str,
    model: str,
    url: str,
    api_key: str,
    payload: dict[str, Any],
    context: dict[str, Any],
) -> str:
    attempts = 0
    while True:
        attempts += 1
        try:
            response = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "Accept-Language": "en-US,en",
                },
                json=payload,
                timeout=_request_timeout(context),
            )
        except requests.Timeout as exc:
            raise ProviderError(
                "Provider request timed out.",
                504,
                provider=provider,
                model=model,
                category="timeout",
                retryable=True,
            ) from exc
        except requests.RequestException as exc:
            raise ProviderError(
                "Provider request failed.",
                502,
                provider=provider,
                model=model,
                category="transport",
                retryable=True,
            ) from exc

        upstream_error = _upstream_error_info(response) if response.status_code >= 400 else {}
        category = _provider_category(provider, response.status_code, upstream_error)
        retryable = _retryable_provider_status(response.status_code, category)
        if response.status_code >= 400:
            retry_after_sec = _retry_after_seconds(response)
            # NVIDIA's hosted endpoint can hold a request while capacity is
            # unavailable. Retrying it consumes the entire web-request budget
            # and prevents the configured OpenRouter fallback from running.
            # Fail fast for NVIDIA and continue through the provider chain.
            if provider != "nvidia" and retryable:
                if context.get("background_worker") and response.status_code == 429 and attempts <= 2:
                    wait_sec = min(32.0, (retry_after_sec + 1.0) if retry_after_sec is not None else 12.0)
                    if _remaining_seconds(context) >= wait_sec + 15:
                        print(f"[provider] {provider} status=429 retry_after={retry_after_sec} waiting={wait_sec:.1f}s")
                        time.sleep(wait_sec)
                        continue
                elif attempts == 1 and _remaining_seconds(context) >= 5:
                    _provider_backoff(attempts, response, context=context)
                    continue
            retry_after_int = int(math.ceil(retry_after_sec)) if retry_after_sec is not None else None
            raise ProviderError(
                "Provider returned an error.",
                response.status_code,
                provider=provider,
                model=model,
                category=category,
                retryable=retryable,
                safe_message=_safe_provider_message(provider, response.status_code, category, upstream_error),
                retry_after_seconds=retry_after_int,
                upstream_error=upstream_error,
            )
        return _chat_response(response, provider=provider, model=model)


def _chat_response(response: requests.Response, provider: str | None = None, model: str | None = None) -> str:
    if response.status_code >= 400:
        raise _provider_error_from_response(provider, model, response)
    try:
        body = response.json()
    except ValueError as exc:
        raise ProviderError(
            "Provider returned malformed JSON.",
            502,
            provider=provider,
            model=model,
            category="malformed_json",
        ) from exc
    message = body.get("choices", [{}])[0].get("message", {})
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if not content:
        raise ProviderError(
            "Provider returned no analysis.",
            502,
            provider=provider,
            model=model,
            category="non_vision_model",
            retryable=False,
        )
    return content


def _prompt(context: dict[str, Any]) -> str:
    if context.get("custom_prompt"):
        return str(context["custom_prompt"])
    defaults = context.get("seller_defaults") or {}
    location = defaults.get("location") or "Kettering, Ohio"
    base = f"{PROMPT}\n{_hint_prompt(context)}Do not write seller location in cnote; end desc with 'Ships from {location}.' Keep desc under 700 characters."
    manifest = context.get("photo_manifest")
    return build_grouped_garment_prompt(base, manifest) if isinstance(manifest, list) and manifest else base


def _zai_prompt(context: dict[str, Any]) -> str:
    if context.get("custom_prompt"):
        return str(context["custom_prompt"])
    defaults = context.get("seller_defaults") or {}
    location = defaults.get("location") or "Kettering, Ohio"
    base = f"{ZAI_PROMPT}\n{_hint_prompt(context)}Use only supported eBay category IDs. Do not write seller location in cnote; end desc with 'Ships from {location}.' Keep desc under 700 characters."
    manifest = context.get("photo_manifest")
    return build_grouped_garment_prompt(base, manifest, compact=True) if isinstance(manifest, list) and manifest else base


def _groq_prompt(context: dict[str, Any]) -> str:
    if context.get("custom_prompt"):
        return str(context["custom_prompt"])
    defaults = context.get("seller_defaults") or {}
    location = defaults.get("location") or "Kettering, Ohio"
    cats = (
        "Category IDs: 15724 women's tops; 63861 dresses; 63867 women's jeans/pants; "
        "11484 sweaters; 57988 jackets; 63866 skirts; 185100 leggings; 15687 men's T-shirts; "
        "11483 men's jeans; 57990 men's shirts/polos; 155183 sweatshirts; 93427 men's casual/boat shoes only; "
        "15709 men's athletic/trail/hiking shoes; 95672 women's athletic shoes; 51581 girls' tops; "
        "175525 baby/toddler tops (2T-5T); 169291 handbags/totes/cooler bags; 169284 backpacks. "
    )
    base = f"{ZAI_PROMPT}\n{_hint_prompt(context)}{cats}Return valid JSON only. Do not write seller location in cnote; end desc with 'Ships from {location}.' Keep desc under 700 characters."
    manifest = context.get("photo_manifest")
    return build_grouped_garment_prompt(base, manifest) if isinstance(manifest, list) and manifest else base


def _analysis_hints(context: dict[str, Any]) -> dict[str, str]:
    defaults = context.get("seller_defaults") or {}
    raw = defaults.get("analysisHints") if isinstance(defaults, dict) else {}
    if not isinstance(raw, dict):
        return {}
    allowed = ("brand", "model", "itemType", "category", "searchTerms")
    return {
        key: str(raw.get(key) or "").strip()[:160]
        for key in allowed
        if str(raw.get(key) or "").strip()
    }


def _hint_prompt(context: dict[str, Any]) -> str:
    hints = _analysis_hints(context)
    if not hints:
        return ""
    labels = {"brand": "brand or maker", "model": "model/style/line", "itemType": "item type", "category": "category hint", "searchTerms": "search terms"}
    lines = [f"- {labels[key]}: {value}" for key, value in hints.items()]
    return (
        "Seller-provided clues follow. Treat them as hypotheses to verify against the photos, not facts. "
        "Use them to focus label reading and category/search matching; if photos do not support a clue, return Not visible or uncertain.\n"
        + "\n".join(lines) + "\n"
    )


def _demo_listing() -> dict[str, Any]:
    result = normalize_listing({
        "title": "Demo No Brand Denim Jacket",
        "price": 24.99,
        "cid": "3000",
        "cnote": "Demo data only. Replace with seller-reviewed condition notes.",
        "cat": "57988",
        "brand": "No Brand",
        "size": "Not visible",
        "color": "Blue",
        "dept": "Unisex Adults",
        "type": "Jacket",
        "style": "Casual",
        "mat": "Not visible",
        "pat": "Solid",
        "notes": "DEMO MODE: this listing was not generated from the uploaded item.",
    })
    result["provider"] = "demo"
    result["demo"] = True
    return result


def _failure(
    provider: str,
    model: str,
    status_code: int,
    category: str,
    retryable: bool,
    safe_message: str | None = None,
) -> dict[str, Any]:
    return {
        "provider": provider,
        "model": model,
        "status": status_code,
        "httpStatus": status_code,
        "category": category,
        "retryable": retryable,
        "message": safe_message or _safe_provider_message(provider, status_code, category),
    }


def _category_for_status(status_code: int) -> str:
    if status_code == 401:
        return "authentication"
    if status_code == 403:
        return "permission"
    if status_code == 404:
        return "not_found"
    if status_code == 413:
        return "payload_too_large"
    if status_code == 429:
        return "rate_limit"
    if status_code == 504:
        return "timeout"
    if status_code >= 500:
        return "server_error"
    if status_code >= 400:
        return "request_error"
    return "provider_error"


def _provider_category(provider: str, status_code: int, upstream_error: dict[str, str] | None = None) -> str:
    if provider in {"zai", "groq"} and status_code == 429:
        return "rate_limited"
    return _category_for_status(status_code)


def _retryable_provider_status(status_code: int, category: str) -> bool:
    return status_code in TRANSIENT_STATUS_CODES or category == "rate_limited"


def _log_provider(provider: str, status_code: int, category: str, retryable: bool) -> None:
    print(f"[provider] {provider} status={status_code} category={category} retryable={retryable}")


def _remaining_seconds(context: dict[str, Any]) -> float:
    return max(0.0, float(context.get("deadline", time.monotonic())) - time.monotonic())


def _analysis_deadline_seconds() -> float:
    configured = _env_float("ANALYZE_DEADLINE_SECONDS", DEFAULT_ANALYZE_DEADLINE_SECONDS)
    return max(10.0, min(MAX_ANALYZE_DEADLINE_SECONDS, configured))


def _request_timeout(context: dict[str, Any]) -> float:
    remaining = _remaining_seconds(context)
    if remaining < 5:
        raise ProviderError("Provider timeout budget exhausted before request.", 504)
    configured = _env_float("PROVIDER_REQUEST_TIMEOUT_SECONDS", DEFAULT_PROVIDER_TIMEOUT_SECONDS)
    if context.get("background_worker"):
        requested = context.get("provider_timeout_seconds", configured)
        try:
            worker_timeout = float(requested)
        except (TypeError, ValueError):
            worker_timeout = configured
        return min(
            MAX_WORKER_PROVIDER_TIMEOUT_SECONDS,
            max(3.0, worker_timeout),
            max(3.0, remaining - 4.0),
        )
    return min(configured, DEFAULT_PROVIDER_TIMEOUT_SECONDS, max(3.0, remaining - 4.0))


def _zai_lock_timeout(context: dict[str, Any]) -> float:
    return max(0.1, min(3.0, _remaining_seconds(context) - 5.0))


def _env_float(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _zai_base_url() -> str:
    return (os.environ.get("ZAI_BASE_URL") or ZAI_DEFAULT_BASE_URL).rstrip("/") + "/"


def _zai_chat_url() -> str:
    base_url = _zai_base_url()
    if base_url.lower().endswith("chat/completions/"):
        base_url = base_url[: -len("chat/completions/")]
    elif base_url.lower().endswith("chat/completions"):
        base_url = base_url[: -len("chat/completions")]
    return urljoin(base_url, "chat/completions")


def _zai_model() -> str:
    return os.environ.get("ZAI_MODEL") or ZAI_DEFAULT_MODEL


def _groq_model() -> str:
    configured = (os.environ.get("GROQ_MODEL") or GROQ_DEFAULT_MODEL).strip()
    if configured in {
        "meta-llama/llama-4-scout-17b-16e-instruct",
        "meta-llama/llama-4-maverick-17b-128e-instruct",
    }:
        return GROQ_DEFAULT_MODEL
    return configured or GROQ_DEFAULT_MODEL


def _groq_fallback_model() -> str:
    configured = (os.environ.get("GROQ_FALLBACK_MODEL") or GROQ_FALLBACK_MODEL).strip()
    return configured or GROQ_FALLBACK_MODEL


def _model_for_provider(provider: str) -> str:
    return {
        "zai": _zai_model(),
        "openrouter": os.environ.get("OPENROUTER_MODEL", "openrouter/free"),
        "groq": _groq_model(),
        "nvidia": os.environ.get("NVIDIA_CATEGORY_MODEL", ""),
    }.get(provider, "")


def _looks_like_vision_model(model: str) -> bool:
    lowered = model.lower()
    return "vision" in lowered or "vl" in lowered or "4.6v" in lowered or "5v" in lowered


def _compressed_data_url(image: UploadedImage, max_edge: int = ZAI_IMAGE_MAX_EDGE, quality: int = ZAI_IMAGE_QUALITY) -> str:
    try:
        from io import BytesIO

        with Image.open(BytesIO(image.data)) as source:
            source.thumbnail((max_edge, max_edge))
            if source.mode not in {"RGB", "L"}:
                source = source.convert("RGB")
            out = BytesIO()
            source.save(out, format="JPEG", quality=quality, optimize=True)
            encoded = base64.b64encode(out.getvalue()).decode("ascii")
            return f"data:image/jpeg;base64,{encoded}"
    except (UnidentifiedImageError, OSError, ValueError):
        return image.data_url


def _reject_oversized_zai_payload(content: list[dict[str, Any]], model: str) -> None:
    _reject_oversized_payload("zai", model, content, MAX_ZAI_REQUEST_BYTES)


def _reject_oversized_payload(provider: str, model: str, content: list[dict[str, Any]], max_bytes: int) -> None:
    size = len(json.dumps({"model": model, "messages": [{"role": "user", "content": content}]}, separators=(",", ":")).encode("utf-8"))
    if size > max_bytes:
        raise ProviderError(
            "Compressed image payload is too large.",
            413,
            provider=provider,
            model=model,
            category="payload_too_large",
            retryable=False,
        )


def _provider_backoff(
    attempt: int,
    response: requests.Response | None = None,
    *,
    context: dict[str, Any] | None = None,
) -> None:
    retry_after = _retry_after_seconds(response) if response is not None else None
    delay = retry_after if retry_after is not None else 0.25 * (2 ** max(0, attempt - 1))
    cap = 22.0 if (context and context.get("background_worker") and retry_after is not None) else MAX_PROVIDER_RETRY_DELAY_SECONDS
    time.sleep(max(0.1, min(cap, delay)))


def _retry_after_seconds(response: requests.Response) -> float | None:
    headers = getattr(response, "headers", {})
    value = headers.get("Retry-After") or headers.get("retry-after") or headers.get("x-ratelimit-reset-tokens")
    parsed_num = _parse_duration_seconds(value)
    if parsed_num is not None:
        return parsed_num
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())


def _parse_duration_seconds(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    dur_match = re.fullmatch(r"(?:(\d+)m)?(\d+(?:\.\d+)?)s", text, re.I)
    if dur_match:
        mins = float(dur_match.group(1) or 0)
        secs = float(dur_match.group(2) or 0)
        return max(0.0, mins * 60.0 + secs)
    if re.fullmatch(r"\d+m", text, re.I):
        return float(text[:-1]) * 60.0
    return None


def _upstream_error_info(response: requests.Response) -> dict[str, str]:
    try:
        body = response.json()
    except ValueError:
        return {}
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return {}
    info: dict[str, str] = {}
    code = error.get("code")
    if code is not None:
        info["code"] = str(code)[:32]
    message = error.get("message")
    if message is not None:
        info["message"] = str(message)[:160]
    return info


def _provider_error_from_response(provider: str | None, model: str | None, response: requests.Response) -> ProviderError:
    upstream_error = _upstream_error_info(response)
    category = _category_for_response(response.status_code, upstream_error)
    retryable = response.status_code in TRANSIENT_STATUS_CODES and category != "rate_limit"
    retry_after = _parse_retry_after_header(_header_value(response, "Retry-After"))
    return ProviderError(
        "Provider returned an error.",
        response.status_code,
        provider=provider,
        model=model,
        category=category,
        retryable=retryable,
        safe_message=_safe_provider_message(provider or "", response.status_code, category, upstream_error),
        retry_after_seconds=retry_after,
        upstream_error=upstream_error,
    )


def _category_for_response(status_code: int, upstream_error: dict[str, str] | None = None) -> str:
    if _is_rate_limited_or_unavailable(status_code, upstream_error):
        return "rate_limit"
    return _category_for_status(status_code)


def _header_value(response: requests.Response, name: str) -> str:
    headers = getattr(response, "headers", None) or {}
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == name.lower():
                return str(value)
        return ""
    getter = getattr(headers, "get", None)
    if callable(getter):
        return str(getter(name, "") or "")
    return ""


def _configured_provider_order(callers: dict[str, tuple[str, Any]]) -> list[str]:
    configured = [name for name, (api_key, _caller) in callers.items() if os.environ.get(api_key)]
    if not configured:
        return []
    desired = _provider_order_env()
    ordered = [name for name in desired if name in configured]
    for provider in configured:
        if provider not in ordered:
            ordered.append(provider)
    return ordered


def _provider_order_env() -> list[str]:
    raw = os.environ.get("HOSTED_PROVIDER_ORDER", "").strip()
    if not raw:
        return list(DEFAULT_HOSTED_PROVIDER_ORDER)
    ordered: list[str] = []
    for value in raw.split(","):
        provider = value.strip().lower()
        if provider in PROVIDER_CALLERS and provider not in ordered:
            ordered.append(provider)
    return ordered or list(DEFAULT_HOSTED_PROVIDER_ORDER)


def _is_rate_limited_or_unavailable(status_code: int, upstream_error: dict[str, str] | None = None) -> bool:
    if status_code == 429:
        return True
    upstream_error = upstream_error or {}
    if upstream_error.get("code") in RATE_LIMIT_CODES:
        return True
    message = (upstream_error.get("message") or "").lower()
    if status_code in {502, 503} and any(hint in message for hint in UNAVAILABLE_HINTS):
        return True
    return False


def _should_trip_circuit(status_code: int, category: str, upstream_error: dict[str, str] | None = None) -> bool:
    return category == "rate_limit" or _is_rate_limited_or_unavailable(status_code, upstream_error)


def _set_provider_cooldown(provider: str, retry_after_seconds: int | None = None) -> int:
    seconds = retry_after_seconds if retry_after_seconds is not None else int(_env_float("PROVIDER_COOLDOWN_SECONDS", float(DEFAULT_PROVIDER_COOLDOWN_SECONDS)))
    seconds = max(1, seconds)
    PROVIDER_COOLDOWNS[provider] = time.monotonic() + float(seconds)
    return seconds


def _cooldown_remaining_seconds(provider: str) -> int:
    until = PROVIDER_COOLDOWNS.get(provider, 0.0)
    remaining = int(until - time.monotonic() + 0.999)
    if remaining <= 0:
        PROVIDER_COOLDOWNS.pop(provider, None)
        return 0
    return remaining


def _next_retry_after_seconds(providers: list[str]) -> int:
    windows = [_cooldown_remaining_seconds(provider) for provider in providers]
    active = [seconds for seconds in windows if seconds > 0]
    return min(active) if active else 0


def _all_configured_providers_unavailable(providers: list[str]) -> bool:
    return bool(providers) and all(_cooldown_remaining_seconds(provider) > 0 for provider in providers)


def _parse_retry_after_header(value: str) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    dur_secs = _parse_duration_seconds(text)
    if dur_secs is not None:
        return max(0, int(math.ceil(dur_secs)))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        return None
    delta = int(when.timestamp() - time.time() + 0.999)
    return max(0, delta)


def _rate_limited_error(plan: dict[str, Any], provider: str, retry_after_seconds: int, failures: list[dict[str, Any]]) -> ProviderError:
    can_try_alternate = bool(plan.get("alternate")) and not plan.get("try_alternate")
    all_unavailable = _all_configured_providers_unavailable(plan["configured"])
    next_retry = _next_retry_after_seconds(plan["configured"]) or retry_after_seconds
    retry_text = f" Retry after about {next_retry} second{'s' if next_retry != 1 else ''}." if next_retry else " Retry after cooldown expires."
    if all_unavailable:
        message = f"All hosted providers are temporarily unavailable.{retry_text} Use browser-local SmolVLM where supported."
    elif can_try_alternate:
        message = f"{provider} is temporarily unavailable.{retry_text} Try alternate provider once."
    else:
        message = f"{provider} is temporarily unavailable.{retry_text}"
    return ProviderError(
        message,
        429,
        failures=failures,
        provider=provider,
        model=_model_for_provider(provider),
        category="rate_limit",
        retryable=True,
        safe_message=message,
        retry_after_seconds=next_retry or retry_after_seconds,
        can_try_alternate=can_try_alternate,
        alternate_provider=plan.get("alternate") if can_try_alternate else None,
        all_providers_unavailable=all_unavailable,
    )


def _safe_provider_message(
    provider: str,
    status_code: int,
    category: str,
    upstream_error: dict[str, str] | None = None,
) -> str:
    upstream_error = upstream_error or {}
    suffix = f" (code {upstream_error['code']})." if upstream_error.get("code") else "."
    if provider == "zai" and status_code == 401:
        return f"Z.AI authentication failed{suffix}"
    if provider == "zai" and status_code == 403:
        return f"Z.AI denied access to this model or account{suffix}"
    if provider == "zai" and status_code == 404:
        return f"Z.AI endpoint or model was not found{suffix}"
    if provider == "zai" and status_code == 400:
        return f"Z.AI rejected the request parameters{suffix}"
    if provider == "groq" and status_code == 401:
        return f"Groq authentication failed{suffix}"
    if provider == "groq" and status_code == 403:
        return f"Groq denied access to this model or account{suffix}"
    if provider == "groq" and status_code == 404:
        return f"Groq endpoint or model was not found{suffix}"
    if provider == "groq" and status_code in {400, 422}:
        return f"Groq rejected the request parameters{suffix}"
    if category == "payload_too_large":
        return "Image payload is too large after compression."
    if category in {"rate_limit", "rate_limited"}:
        if provider == "zai":
            return f"Z.AI rate limit reached. Wait a few minutes, then retry one small photo{suffix}"
        if provider == "groq":
            return f"Groq rate limit reached. Wait briefly, then retry one small photo{suffix}"
        return f"Provider rate limit reached{suffix}"
    if category == "timeout":
        return "Provider request timed out."
    if category == "malformed_json":
        return "Provider returned invalid JSON."
    if category == "non_vision_model":
        return "Configured model did not return a vision analysis."
    return f"Provider request failed{suffix}"
