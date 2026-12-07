import mimetypes
import os
import html
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

# pyrefly: ignore[missing-import]
from flask import Flask, Response, g, jsonify, request, send_from_directory
from flask_cors import CORS

from hht_app.ebay_auth import EbayAuthError, ebay_authorization_url, exchange_authorization_code, reauthorization_required, required_user_scopes, seller_access_token
from hht_app.ebay_drafts import EbayDraftError, create_ebay_draft, update_ebay_offer
from hht_app.ebay_feed import EbayFeedError, get_feed_result_file, get_feed_task_details, seller_hub_feed_type, upload_seller_hub_draft_csv, validate_draft_photo_urls
from hht_app.ebay_taxonomy import category_aspects, suggest_category
from hht_app import commerce_agent, inventory_workspace
from hht_app.providers import ProviderError, UploadedImage, analyze_images, configured_providers, demo_mode
from hht_app.schema import HEADERS, export_ebay_csv, export_ebay_draft_csv, normalize_listing
from hht_app.seller_hub_draft_template import DraftExportValidationError, export_seller_hub_draft_csv
from hht_app.photo_quality import assess_image
from hht_app.photo_storage import PhotoStorageError, get_local_dev_photo_path, local_dev_storage_enabled, storage_status, store_photo
from hht_app.sentry import init_sentry
from hht_app.neon_auth import auth_url, authenticate_request


PORT = int(os.environ.get("PORT", 8080))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "10"))
INLINE_ANALYSIS_ENABLED = os.environ.get("ANALYSIS_INLINE_FALLBACK_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
INLINE_ANALYSIS_WORKERS = min(4, max(1, int(os.environ.get("ANALYSIS_INLINE_WORKERS", "2"))))
INLINE_ANALYSIS_EXECUTOR = ThreadPoolExecutor(max_workers=INLINE_ANALYSIS_WORKERS, thread_name_prefix="inline-analysis")
# New-photo analysis must not silently sit behind a detached worker. It is
# read-only and uses the same seller-scoped job record; the worker remains an
# optional fallback for deployments that explicitly disable direct mode.
DIRECT_ANALYSIS_ENABLED = os.environ.get("ANALYSIS_DIRECT_MODE_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
HEIC_IMAGE_TYPES = {"image/heic", "image/heif"}
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", *HEIC_IMAGE_TYPES}

mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/heif", ".heif")

app = Flask(__name__, static_folder="frontend/dist", static_url_path="")
init_sentry(app)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
CORS(
    app,
    resources={r"/*": {"origins": os.environ.get("CORS_ORIGINS", "https://hht.ebbiehq.me")}},
    allow_headers=["Content-Type", "Authorization"],
)

PUBLIC_AUTH_PATHS = {"/", "/health", "/api/ebay/oauth/start", "/api/ebay/oauth/callback"}


def _strict_json_bool(value: Any, field: str = "allowDestructive") -> bool:
    """Accept only JSON booleans for destructive authorization fields."""
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a JSON boolean.")
    return value


def ebay_drafts_enabled() -> bool:
    return os.environ.get("EBAY_DRAFTS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


_SELLER_AUTH_EXACT_PATHS = frozenset({
    "/api/auth/seller",
    "/bulk-analyze",
    "/api/nvidia/analyze/start",
    "/api/photos",
    "/api/commerce/rotation/approve",
    "/api/commerce/recommendations/bulk-approve",
    "/api/ebay/drafts",
    "/api/ebay/draft-feed",
    "/api/ebay/oauth/probe-scopes",
})
_SELLER_AUTH_PREFIXES = (
    "/api/analysis/",
    "/api/commerce/",
    "/api/catalog/",
    "/api/inventory/",
    "/api/photos/",
    "/api/ebay/feed/",
    "/api/ebay/offers/",
)


def _is_mutating_commerce_route(path: str, method: str) -> bool:
    if path.startswith("/api/commerce/actions/") and path.endswith(("/apply", "/rollback")):
        return True
    return path.startswith("/api/commerce/recommendations/") and method == "POST"


def _requires_seller_auth() -> bool:
    path = request.path
    # Publishing is intentionally not implemented; its permanent 404 leaks no
    # seller data and cannot reach an eBay mutation function.
    if path.startswith("/api/ebay/offers/") and path.endswith("/publish"):
        return False
    if path.startswith("/api/dev-photos/") and local_dev_storage_enabled():
        return False
    if path in _SELLER_AUTH_EXACT_PATHS or path.startswith(_SELLER_AUTH_PREFIXES):
        return True
    return _is_mutating_commerce_route(path, request.method)


@app.before_request
def require_neon_auth():
    if request.method == "OPTIONS" or request.endpoint == "static":
        return None
    if request.path in PUBLIC_AUTH_PATHS:
        return None
    if not _requires_seller_auth():
        return None
    response = authenticate_request()
    if response is not None:
        return response
    try:
        seller = commerce_agent.linked_neon_seller(g.neon_user)
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    g.seller_id = seller["id"]
    g.auth_user_id = g.neon_user["sub"]
    return None


@app.get("/api/auth/config")
def neon_auth_config():
    return jsonify(authUrl=auth_url()), 200, {"Cache-Control": "no-store"}


@app.get("/api/auth/seller")
def neon_seller_access():
    return jsonify(sellerId=g.seller_id), 200, {"Cache-Control": "no-store"}


@app.errorhandler(PermissionError)
def forbidden(error):
    return jsonify({"error": str(error) or "You do not have access to this seller account."}), 403


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "providers": configured_providers(),
        "demo_mode": demo_mode(),
        "csv_columns": len(HEADERS),
        "seller_hub_feed_type": seller_hub_feed_type(),
        "photo_storage": storage_status(),
        "sentry_configured": bool(os.environ.get("SENTRY_DSN")),
    })


@app.route("/analyze", methods=["POST"])
def analyze():
    files = _request_files()
    if not files:
        return jsonify({"error": "No image uploaded. Use multipart form field 'file' with one to five images."}), 400
    try:
        images = [_uploaded_image(file) for file in files]
        result = analyze_images(images, {
            "seller_defaults": _seller_defaults_from_form(),
            "try_alternate": _truthy(request.form.get("tryAlternate")),
            "web_request": True,
        })
        return jsonify({"result": result, "provider": result.get("provider"), "demo": result.get("demo", False)})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 415
    except ProviderError as exc:
        body: dict[str, Any] = {"error": str(exc.safe_message or exc), "demo": False}
        if exc.failures:
            body["provider_errors"] = exc.failures
            body["providerFailures"] = exc.failures
        if exc.retry_after_seconds is not None:
            body["retry_after_seconds"] = exc.retry_after_seconds
        if exc.can_try_alternate:
            body["can_try_alternate"] = True
            body["alternate_provider"] = exc.alternate_provider
        if exc.all_providers_unavailable:
            body["all_providers_unavailable"] = True
        return jsonify(body), exc.status_code
    except Exception:
        return jsonify({"error": "Analysis failed before a listing could be generated. Please retry or check provider configuration."}), 500


@app.route("/api/analysis/start", methods=["POST"])
def analysis_start():
    files = _request_files()
    if not files:
        return jsonify({"error": "No image uploaded. Use multipart form field 'file' with one to five images."}), 400
    try:
        images = [_uploaded_image(file) for file in files[:5]]
        seller_id = str(g.seller_id)
        seller_defaults = _seller_defaults_from_form()
        batch_id = None
        target_item = None
        try:
            batch = inventory_workspace.get_or_create_compat_batch(seller_id)
            batch_id = str(batch["id"])
            photos_to_register = []
            for file in files[:5]:
                filename = file.filename or "photo.jpg"
                file.seek(0)
                data = file.read()
                mime_type = file.mimetype or "image/jpeg"
                try:
                    asset = store_photo(
                        seller_id=seller_id,
                        filename=filename,
                        mime_type=mime_type,
                        data=data,
                        listing_key=f"compat_{batch_id[:8]}",
                    )
                    hosted_url = str(asset.get("ebayUrl") or "").strip()
                    if hosted_url:
                        photos_to_register.append({
                            "photoAssetId": asset.get("assetId"),
                            "filename": filename,
                            "previewUrl": hosted_url,
                            "storageUrl": hosted_url,
                        })
                except Exception:
                    pass

            if photos_to_register:
                registered = inventory_workspace.register_batch_photos(batch_id, seller_id, photos_to_register)
                new_items = inventory_workspace.list_batch_items(batch_id, seller_id)
                reg_ids = {p["id"] for p in registered}
                matching = [it for it in new_items if any(p["id"] in reg_ids for p in (it.get("photos") or []))]
                if matching:
                    target_item = matching[0]
                elif new_items:
                    target_item = new_items[-1]

            if target_item:
                seller_defaults["workspaceItemId"] = target_item["id"]
        except Exception as exc:
            logger.warning("Could not sync compatibility batch for legacy analysis: %s", exc)

        result = commerce_agent.start_listing_analysis_job(
            [{"data": image.data, "mimeType": image.mime_type, "filename": image.filename} for image in images],
            seller_id,
            seller_defaults,
        )
        if target_item and result.get("jobId"):
            with commerce_agent.connect() as db:
                db.execute(
                    "UPDATE inventory_items SET workflow_status='analysis_queued', analysis_job_id=?, updated_at=? WHERE id=? AND seller_id=?",
                    (result["jobId"], inventory_workspace._now_iso(), target_item["id"], seller_id),
                )
            result["workspaceItemId"] = target_item["id"]
            result["batchId"] = batch_id

        if DIRECT_ANALYSIS_ENABLED and result.get("jobId"):
            # Emergency read-only path for a deployment whose detached worker
            # threads are not progressing. run_job() uses the same atomic
            # database claim as worker.1, so a concurrent worker cannot
            # duplicate the analysis. This path never calls eBay.
            completed = commerce_agent.run_job(str(result["jobId"])) or {}
            result.update({
                "status": completed.get("status", "completed"),
                "progress": completed.get("progress", 100),
                "executionRoute": "direct_request",
            })
        elif INLINE_ANALYSIS_ENABLED and result.get("jobId"):
            # Emergency read-only fallback for deployments where worker.1 is
            # not running. The database claim in run_job() prevents duplicate
            # work if the normal worker claims the same row first. This path
            # never calls eBay and remains disabled unless explicitly enabled.
            INLINE_ANALYSIS_EXECUTOR.submit(commerce_agent.run_job, str(result["jobId"]))
            result["executionRoute"] = "inline_fallback"
        return jsonify({"result": result}), 202
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Listing analysis job could not start")
        return jsonify({"error": "Listing analysis could not be queued. Please retry shortly."}), 503


@app.route("/api/analysis/jobs/<job_id>", methods=["GET"])
def analysis_job(job_id):
    job = commerce_agent.active_import_job(job_id, str(g.seller_id))
    if not job or job.get("kind") != "listing_analysis":
        return jsonify({"error": "Analysis job not found."}), 404
    result = {}
    # Terminal jobs are safe to expose even if an older deployment persisted
    # progress as zero; otherwise the UI shows completed 0% with no result.
    if job.get("status") in {"completed", "failed"} or int(job.get("progress") or 0) >= 65:
        raw_result = job.get("result_json", "{}")
        try:
            import json
            parsed = json.loads(raw_result or "{}") if isinstance(raw_result, str) else raw_result
            result = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            result = {}
    return jsonify({"result": {
        "jobId": job["id"],
        "status": job["status"],
        "progress": job["progress"],
        "result": result,
        "error": job.get("error") or "",
    }})


@app.route("/api/nvidia/analyze/start", methods=["POST"])
def nvidia_analyze_start():
    """Queue slow NVIDIA vision work; never hold the browser connection open."""
    files = _request_files()
    if not files:
        return jsonify({"error": "No image uploaded. Use multipart form field 'file' with one to three images."}), 400
    try:
        images = [_uploaded_image(file) for file in files[:3]]
        seller_id = str(g.seller_id)
        seller_defaults = _seller_defaults_from_form()
        batch = inventory_workspace.get_or_create_compat_batch(seller_id)
        batch_id = str(batch["id"])
        target_item = None
        photos_to_register = []
        for file in files[:3]:
            filename = file.filename or "photo.jpg"
            file.seek(0)
            data = file.read()
            mime_type = file.mimetype or "image/jpeg"
            try:
                asset = store_photo(
                    seller_id=seller_id,
                    filename=filename,
                    mime_type=mime_type,
                    data=data,
                    listing_key=f"compat_{batch_id[:8]}",
                )
                hosted_url = str(asset.get("ebayUrl") or "").strip()
                if hosted_url:
                    photos_to_register.append({
                        "photoAssetId": asset.get("assetId"),
                        "filename": filename,
                        "previewUrl": hosted_url,
                        "storageUrl": hosted_url,
                    })
            except Exception:
                pass
        if photos_to_register:
            registered = inventory_workspace.register_batch_photos(batch_id, seller_id, photos_to_register)
            new_items = inventory_workspace.list_batch_items(batch_id, seller_id)
            reg_ids = {p["id"] for p in registered}
            matching = [it for it in new_items if any(p["id"] in reg_ids for p in (it.get("photos") or []))]
            if matching:
                target_item = matching[0]
            elif new_items:
                target_item = new_items[-1]

        if target_item:
            seller_defaults["workspaceItemId"] = target_item["id"]

        result = commerce_agent.start_nvidia_vision_job(
            [{"data": image.data, "mimeType": image.mime_type, "filename": image.filename} for image in images],
            seller_defaults,
        )
        if target_item and result.get("jobId"):
            with commerce_agent.connect() as db:
                db.execute(
                    "UPDATE inventory_items SET workflow_status='analysis_queued', analysis_job_id=?, updated_at=? WHERE id=? AND seller_id=?",
                    (result["jobId"], inventory_workspace._now_iso(), target_item["id"], seller_id),
                )
            result["workspaceItemId"] = target_item["id"]
            result["batchId"] = batch_id
        result["provider"] = "nvidia_worker"
        result["nextStep"] = "The NVIDIA worker is analyzing the photos. Poll the returned job ID for the reviewed result."
        return jsonify({"result": result}), 202
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("NVIDIA analysis job could not start")
        return jsonify({"error": "NVIDIA analysis could not be queued. Please retry shortly."}), 503


@app.route("/bulk-analyze", methods=["POST"])
def bulk_analyze():
    files = _request_files()
    if not files:
        return jsonify({"error": "No image uploaded. Use multipart form field 'file' or 'files'."}), 400
    route = {"route": "groq_first", "audit": "nvidia_second_pass", "workload": "per_item", "itemCount": len(files)}
    items = []
    seller_id = str(g.seller_id)
    batch = inventory_workspace.get_or_create_compat_batch(seller_id)
    batch_id = str(batch["id"])

    for file in files:
        try:
            image = _uploaded_image(file)
            defaults = _seller_defaults_from_form()
            # Register in batch
            try:
                file.seek(0)
                data = file.read()
                asset = store_photo(
                    seller_id=seller_id,
                    filename=file.filename or "photo.jpg",
                    mime_type=file.mimetype or "image/jpeg",
                    data=data,
                    listing_key=f"compat_{batch_id[:8]}",
                )
                hosted = str(asset.get("ebayUrl") or "").strip()
                if hosted:
                    registered = inventory_workspace.register_batch_photos(batch_id, seller_id, [{
                        "photoAssetId": asset.get("assetId"),
                        "filename": file.filename or "photo.jpg",
                        "previewUrl": hosted,
                        "storageUrl": hosted,
                    }])
                    new_items = inventory_workspace.list_batch_items(batch_id, seller_id)
                    reg_ids = {p["id"] for p in registered}
                    matching = [it for it in new_items if any(p["id"] in reg_ids for p in (it.get("photos") or []))]
                    if matching:
                        defaults["workspaceItemId"] = matching[0]["id"]
            except Exception:
                pass

            job = commerce_agent.start_listing_analysis_job(
                [{"data": image.data, "mimeType": image.mime_type, "filename": image.filename}],
                seller_id,
                defaults,
            )
            if defaults.get("workspaceItemId") and job.get("jobId"):
                with commerce_agent.connect() as db:
                    db.execute(
                        "UPDATE inventory_items SET workflow_status='analysis_queued', analysis_job_id=?, updated_at=? WHERE id=? AND seller_id=?",
                        (job["jobId"], inventory_workspace._now_iso(), defaults["workspaceItemId"], seller_id),
                    )
            items.append({"filename": file.filename, **job})
        except ValueError as exc:
            items.append({"filename": file.filename, "status": "error", "error": str(exc)})
        except Exception:
            app.logger.exception("Bulk listing analysis job could not start for %r", file.filename)
            items.append({"filename": file.filename, "status": "error", "error": "Analysis could not be queued."})
    return jsonify({"count": len(items), "route": route, "items": items, "batchId": batch_id}), 202


@app.route("/api/photo-quality", methods=["POST"])
def photo_quality():
    files = _request_files()
    if not files:
        return jsonify({"error": "Upload one or more image files."}), 400
    results = []
    for file in files[:5]:
        try:
            results.append(assess_image(file.read(), file.filename or "image"))
        except Exception:
            results.append({"filename": file.filename or "image", "status": "invalid", "score": 0, "issues": ["Photo quality check failed."]})
    return jsonify({"count": len(results), "results": results, "ready": all(item["status"] == "pass" for item in results)})


@app.route("/api/photos/storage", methods=["GET"])
def photo_storage_info():
    return jsonify({"result": storage_status()})


@app.route("/api/dev-photos/<asset_id>/<filename>", methods=["GET"])
def dev_photo_asset(asset_id, filename):
    path = get_local_dev_photo_path(asset_id, filename)
    if not path:
        return jsonify({"error": "Not found."}), 404
    return send_from_directory(str(path.parent), path.name)


@app.route("/api/photos", methods=["POST"])
def photo_upload():
    files = request.files.getlist("file") or request.files.getlist("files")
    if not files:
        return jsonify({"error": "Upload one or more image files."}), 400
    listing_key = str(request.form.get("listingKey") or "unassigned")[:80]
    assets = []
    failures = []
    results = []
    for file in files[:12]:
        filename = file.filename or "photo.jpg"
        try:
            asset = store_photo(
                seller_id=str(g.seller_id),
                listing_key=listing_key,
                filename=filename,
                mime_type=file.mimetype or "",
                data=file.read(),
            )
            assets.append(asset)
            results.append({"filename": filename, "status": "stored", "asset": asset})
        except PhotoStorageError as exc:
            app.logger.warning(
                "Photo storage failure request_id=%s category=%s status=%s detail=%s",
                request.headers.get("X-Request-ID", ""), exc.category, exc.status_code, exc.detail or "none",
            )
            failure = {"filename": filename, "error": "Photo could not be saved.", "category": "storage"}
            failures.append(failure)
            results.append({"filename": filename, "status": "error", **failure})
        except Exception:
            app.logger.exception("Unexpected photo storage failure for %r", filename)
            failure = {"filename": filename, "error": "Photo could not be saved.", "category": "storage"}
            failures.append(failure)
            results.append({"filename": filename, "status": "error", **failure})
    result = {"count": len(assets), "assets": assets, "files": results, "failures": failures}
    return jsonify({"result": result}), 207 if failures else 201


@app.route("/export/csv", methods=["POST"])
def export_csv():
    body = request.get_json(silent=True) or {}
    items = body.get("items") or body.get("results") or []
    defaults = body.get("sellerDefaults") or body.get("defaults") or {}
    if not isinstance(items, list):
        return jsonify({"error": "Request body must include an items array."}), 400
    try:
        csv_text = export_ebay_csv(items, defaults)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=hht_ebay_listings.csv"},
    )


@app.route("/export/draft-csv", methods=["POST"])
def export_draft_csv():
    body = request.get_json(silent=True) or {}
    items = body.get("items") or body.get("results") or []
    template_text = body.get("template") or body.get("templateCsv") or None
    if not isinstance(items, list):
        return jsonify({"error": "Request body must include an items array."}), 400
    try:
        if template_text:
            cat_map = {}
            for itm in items:
                c = str(itm.get("cat") or itm.get("listing", {}).get("cat") or "").strip()
                if c and c not in cat_map:
                    try:
                        meta = category_aspects(c, timeout=2.0)
                        if meta.get("status") == "ok":
                            cat_map[c] = meta
                    except Exception:
                        pass
            csv_text = export_seller_hub_draft_csv(items, template_text=template_text, category_metadata_map=cat_map)
        else:
            csv_text = export_ebay_draft_csv(items)
    except DraftExportValidationError as exc:
        return jsonify({"error": str(exc), "validationErrors": exc.errors}), 400
    except EbayFeedError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=hht_seller_hub_drafts.csv"},
    )


@app.route("/normalize", methods=["POST"])
def normalize():
    body = request.get_json(silent=True) or {}
    return jsonify({"result": normalize_listing(body)})


@app.route("/api/ebay/oauth/start", methods=["GET"])
def ebay_oauth_start():
    try:
        state = os.environ.get("EBAY_AUTH_STATE", "").strip() or None
        return jsonify({
            "authorizationUrl": ebay_authorization_url(state),
            "stateRequired": bool(state),
            "requiredScopes": required_user_scopes(),
            "reauthorization": True,
            "nextStep": "Open authorizationUrl, approve eBay access, then Copy the returned EBAY_REFRESH_TOKEN into your host config.",
        })
    except EbayAuthError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code


@app.route("/api/ebay/oauth/callback", methods=["GET", "POST"])
def ebay_oauth_callback():
    payload = request.get_json(silent=True) or {}
    code = payload.get("code") or request.form.get("code") or request.args.get("code")
    state = payload.get("state") or request.form.get("state") or request.args.get("state")
    expected_state = os.environ.get("EBAY_AUTH_STATE", "").strip()
    if expected_state and state != expected_state:
        return jsonify({"error": "Invalid eBay OAuth state."}), 400
    try:
        tokens = exchange_authorization_code(str(code or ""))
    except EbayAuthError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code
    if request.method == "GET":
        token = html.escape(tokens["refresh_token"])
        body = f"""<!doctype html>
<html lang=\"en\">
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>eBay Reconnect Complete</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 0; padding: 32px; background: #f8fafc; color: #0f172a; }}
    main {{ max-width: 760px; margin: 0 auto; background: white; border: 1px solid #dbe3ef; border-radius: 8px; padding: 24px; }}
    code, textarea {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }}
    textarea {{ width: 100%; min-height: 150px; box-sizing: border-box; margin: 12px 0; padding: 12px; border: 1px solid #cbd5e1; border-radius: 6px; }}
    button {{ background: #0f172a; color: white; border: 0; border-radius: 6px; padding: 10px 14px; cursor: pointer; }}
    .note {{ color: #475569; }}
  </style>
</head>
<body>
  <main>
    <h1>eBay reconnect complete</h1>
    <p>Copy this value into your host config as <code>EBAY_REFRESH_TOKEN</code>, then restart the app.</p>
    <textarea id=\"token\" readonly>{token}</textarea>
    <button onclick=\"navigator.clipboard.writeText(document.getElementById('token').value).then(() => this.textContent = 'Copied')\">Copy refresh token</button>
    <p class=\"note\">Keep this token private. After updating the config var, close this tab.</p>
  </main>
</body>
</html>"""
        return Response(body, mimetype="text/html", headers={"Cache-Control": "no-store"})
    return jsonify({
        "status": "ok",
        "message": "Copy refreshToken into Heroku Config Var EBAY_REFRESH_TOKEN, then remove this setup response from your history.",
        "expiresIn": tokens["expires_in"],
        "tokenType": tokens["token_type"],
        "refreshToken": tokens["refresh_token"],
    })


@app.route("/api/ebay/oauth/status", methods=["GET"])
def ebay_oauth_status():
    try:
        seller_access_token()
    except EbayAuthError as exc:
        return jsonify({"configured": False, "provider_errors": [exc.to_public()]}), exc.status_code
    return jsonify({"configured": True, "provider": "ebay_oauth", "requiredScopes": required_user_scopes(), **commerce_agent.ebay_scope_status(), "requiresReauthorization": reauthorization_required(), "reauthorizationMessage": "Reconnect eBay and set EBAY_REFRESH_TOKEN_ISSUED_AT before running the authenticated scope probes."})


@app.route("/api/ebay/oauth/probe-scopes", methods=["POST"])
def ebay_oauth_probe_scopes():
    try:
        return jsonify({"result": commerce_agent.probe_ebay_scopes()})
    except EbayAuthError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/ebay/categories", methods=["GET"])
def ebay_categories():
    query = str(request.args.get("q") or "").strip()
    if len(query) < 2:
        return jsonify({"result": {"status": "missing", "suggestions": [], "message": "Enter at least two characters to search eBay categories."}})
    return jsonify({"result": suggest_category(query)})


@app.route("/api/ebay/categories/<category_id>/aspects", methods=["GET"])
def ebay_category_aspects(category_id):
    return jsonify({"result": category_aspects(category_id)})


def _submit_single_persisted_draft(item_id: str, seller_id: str):
    try:
        result = inventory_workspace.submit_approved_drafts([item_id], seller_id)
        return jsonify({"result": result})
    except (ValueError, PermissionError) as exc:
        msg_low = str(exc).lower()
        is_forbidden = any(kw in msg_low for kw in ("disabled", "permission", "proof", "scope"))
        return jsonify({"error": str(exc)}), (403 if is_forbidden else 400)
    except EbayFeedError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code


def _create_manual_ebay_draft(body: dict[str, Any]):
    item = body.get("item") or body.get("listing") or body
    if not isinstance(item, dict):
        return jsonify({"error": "Request body must include an item object."}), 400
    if item.get("reviewAcknowledged") is not True:
        return jsonify({"error": "Review the item's Needs review list in HHT before creating an eBay draft."}), 400
    try:
        return jsonify({"result": create_ebay_draft(item)})
    except EbayDraftError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code


@app.route("/api/ebay/drafts", methods=["POST"])
def ebay_drafts():
    if not commerce_agent.ebay_mutations_enabled():
        return jsonify({"error": "eBay listing mutations are disabled pending controlled-pilot authorization."}), 403
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    item_id = body.get("itemId")
    if item_id:
        return _submit_single_persisted_draft(str(item_id), str(seller_id))
    return _create_manual_ebay_draft(body)


@app.route("/api/ebay/offers/<offer_id>", methods=["PUT"])
def ebay_offer_update(offer_id):
    return jsonify({
        "error": "Direct offer updates are disabled. Use the seller-owned approved-action route so ownership and stale-state checks run before eBay is called."
    }), 403


@app.route("/api/ebay/offers/<path:_removed>/publish", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
def ebay_offer_publish_removed(_removed):
    return jsonify({"error": "Not found"}), 404


def _is_valid_item_id_list(item_ids: Any) -> bool:
    if not isinstance(item_ids, list) or not item_ids:
        return False
    return all(isinstance(value, str) for value in item_ids)


def _handle_legacy_draft_feed_queue(body: dict[str, Any], seller_id: str):
    raw_items = body.get("items") or body.get("queue")
    if isinstance(raw_items, list) and raw_items:
        transition = inventory_workspace.import_legacy_queue_to_batch(raw_items, seller_id)
        return jsonify({
            "error": "Draft submission requires persisted itemIds; caller-supplied listing dictionaries are not accepted. Queue items have been safely imported into a persisted batch. Review and approve before submitting.",
            "transition": transition,
        }), 400
    return jsonify({"error": "Draft submission requires persisted itemIds; caller-supplied listing dictionaries are not accepted."}), 400


@app.route("/api/ebay/draft-feed", methods=["POST"])
def ebay_draft_feed():
    if not ebay_drafts_enabled():
        return jsonify({"error": "Seller Hub draft feed submissions are disabled pending controlled-pilot authorization."}), 403
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    item_ids = body.get("itemIds")
    if not _is_valid_item_id_list(item_ids):
        return _handle_legacy_draft_feed_queue(body, str(seller_id))
    try:
        result = inventory_workspace.submit_approved_drafts(item_ids, str(seller_id))
        return jsonify({"result": result})
    except EbayFeedError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409


def _verify_feed_task_access(task_id: str):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return None, (jsonify({"error": "Authentication is required."}), 401)
    with commerce_agent.connect() as db:
        row = db.execute(
            "SELECT seller_id FROM inventory_submissions WHERE feed_task_id = ? LIMIT 1",
            (task_id,),
        ).fetchone()
    if not row:
        return None, (jsonify({"error": "Feed task not found."}), 404)
    if str(row["seller_id"]) != str(seller_id):
        return None, (jsonify({"error": "You do not have access to this feed task."}), 403)
    return str(seller_id), None


@app.route("/api/ebay/feed/tasks/<task_id>", methods=["GET"])
def ebay_feed_task(task_id):
    _, err = _verify_feed_task_access(task_id)
    if err is not None:
        return err
    try:
        result = get_feed_task_details(task_id)
    except EbayFeedError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code
    return jsonify({"result": result})


@app.route("/api/ebay/feed/tasks/<task_id>/result", methods=["GET"])
def ebay_feed_result(task_id):
    _, err = _verify_feed_task_access(task_id)
    if err is not None:
        return err
    try:
        content, content_type, filename = get_feed_result_file(task_id)
    except EbayFeedError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code
    response = app.response_class(content, mimetype=content_type.split(";", 1)[0])
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/commerce/dashboard", methods=["GET"])
def commerce_dashboard():
    try:
        return jsonify({"result": commerce_agent.dashboard(getattr(g, "seller_id", None))})
    except Exception:
        return jsonify({"error": "Commerce Agent database is unavailable. Verify DATABASE_URL and database connectivity."}), 503


@app.route("/api/commerce/listings", methods=["GET"])
def commerce_listings():
    return jsonify({"result": commerce_agent.list_listings({"status": request.args.get("status", "")}, getattr(g, "seller_id", None))})


@app.route("/api/commerce/enrich", methods=["POST"])
def commerce_enrich():
    body = request.get_json(silent=True) or {}
    listing_ids = body.get("listingIds") or body.get("listing_ids") or []
    if not isinstance(listing_ids, list):
        return jsonify({"error": "listingIds must be an array of eBay listing IDs."}), 400
    try:
        return jsonify({"result": commerce_agent.enrich_listings(listing_ids)})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Commerce Agent enrichment failed")
        return jsonify({"error": "Commerce Agent enrichment failed. Check the Heroku logs for the diagnostic."}), 502


@app.route("/api/commerce/enrich/start", methods=["POST"])
def commerce_enrich_start():
    body = request.get_json(silent=True) or {}
    listing_ids = body.get("listingIds") or body.get("listing_ids") or []
    if not isinstance(listing_ids, list):
        return jsonify({"error": "listingIds must be an array of eBay listing IDs."}), 400
    try:
        return jsonify({"result": commerce_agent.start_enrichment_job(listing_ids)})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Commerce Agent enrichment job could not start")
        return jsonify({"error": "Commerce Agent enrichment could not start."}), 503


@app.route("/api/commerce/enrich/full/start", methods=["POST"])
def commerce_enrich_full_start():
    """Queue checkpointed GetItem enrichment for the active local catalog only."""
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"result": commerce_agent.start_full_catalog_enrichment_job(bool(body.get("resumeFailed")))})
    except Exception:
        app.logger.exception("Commerce Agent full enrichment job could not start")
        return jsonify({"error": "Commerce Agent full enrichment could not start."}), 503


@app.route("/api/catalog/enriched", methods=["GET"])
def enriched_catalog():
    """Serve successful read-only enrichment records in fixed review pages."""
    try:
        return jsonify({"result": commerce_agent.enriched_catalog_page(
            request.args.get("page", 1), request.args.get("pageSize", 25), getattr(g, "seller_id", None)
        )})
    except Exception:
        app.logger.exception("Enriched catalog page could not be loaded")
        return jsonify({"error": "Enriched catalog records are unavailable."}), 503


@app.route("/api/commerce/import", methods=["POST"])
def commerce_import():
    try:
        return jsonify({"result": commerce_agent.import_listings()})
    except (EbayDraftError, ValueError) as exc:
        body = {"error": getattr(exc, "safe_message", str(exc))}
        if hasattr(exc, "to_public"):
            body["provider_errors"] = [exc.to_public()]
        return jsonify(body), getattr(exc, "status_code", 400)
    except Exception:
        app.logger.exception("Commerce Agent listing import failed")
        return jsonify({"error": "Commerce Agent listing import failed. Check the Heroku logs for the diagnostic."}), 502


@app.route("/api/commerce/import-active", methods=["POST"])
def commerce_import_active():
    try:
        return jsonify({"result": commerce_agent.import_active_listings(getattr(g, "seller_id", None))})
    except Exception:
        app.logger.exception("Commerce Agent active listing import failed")
        return jsonify({"error": "Active listing import failed. Check the Heroku logs for the diagnostic."}), 502


@app.route("/api/commerce/import-active/start", methods=["POST"])
def commerce_import_active_start():
    try:
        return jsonify({"result": commerce_agent.start_active_import_job(getattr(g, "seller_id", None))})
    except Exception:
        app.logger.exception("Commerce Agent active listing job could not start")
        return jsonify({"error": "Active listing import could not start."}), 503


@app.route("/api/commerce/performance/sync/start", methods=["POST"])
def commerce_performance_sync_start():
    body = request.get_json(silent=True) or {}
    listing_ids = body.get("listingIds") or body.get("listing_ids")
    if listing_ids is not None and not isinstance(listing_ids, list):
        return jsonify({"error": "listingIds must be an array when supplied."}), 400
    try:
        return jsonify({"result": commerce_agent.start_performance_sync_job(body.get("days", 30), listing_ids)})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Commerce performance sync could not start")
        return jsonify({"error": "Performance sync could not start."}), 503


@app.route("/api/commerce/performance", methods=["GET"])
def commerce_performance():
    try:
        return jsonify({"result": commerce_agent.performance_dashboard()})
    except Exception:
        app.logger.exception("Commerce performance dashboard failed")
        return jsonify({"error": "Performance data is unavailable."}), 503


@app.route("/api/commerce/performance/orders/sync/start", methods=["POST"])
def commerce_fulfillment_sync_start():
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"result": commerce_agent.start_fulfillment_sync_job(body.get("days", 90))})
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Commerce fulfillment sync could not start")
        return jsonify({"error": "Fulfillment sync could not start."}), 503


@app.route("/api/commerce/rotation/approve", methods=["POST"])
def commerce_rotation_approve():
    body = request.get_json(silent=True) or {}
    action_ids = body.get("actionIds") or body.get("action_ids") or []
    if not isinstance(action_ids, list):
        return jsonify({"error": "actionIds must be an array."}), 400
    try:
        return jsonify({"result": commerce_agent.approve_rotation_actions(action_ids, g.seller_id, g.auth_user_id)})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/commerce/jobs/<job_id>", methods=["GET"])
def commerce_job(job_id):
    job = commerce_agent.active_import_job(job_id)
    if not job:
        return jsonify({"error": "Commerce job not found."}), 404
    if job.get("kind") == "listing_analysis":
        if str(job.get("seller_id") or "") != str(g.seller_id):
            return jsonify({"error": "Commerce job not found."}), 404
        job.pop("seller_id", None)
        if int(job.get("progress") or 0) < 65:
            job["result_json"] = "{}"
    result = job.get("result_json", "{}")
    if isinstance(result, str):
        try:
            import json
            result = json.loads(result or "{}")
        except ValueError:
            result = {}
    job["result"] = result
    job.pop("result_json", None)
    return jsonify({"result": job})


@app.route("/api/commerce/audit", methods=["POST"])
def commerce_audit():
    try:
        return jsonify({"result": commerce_agent.audit_all(getattr(g, "seller_id", None))})
    except Exception as exc:
        app.logger.exception("Commerce Agent audit failed")
        return jsonify({"error": "Commerce Agent audit failed. Check the Heroku logs for the diagnostic."}), 502


@app.route("/api/commerce/audit/start", methods=["POST"])
def commerce_audit_start():
    try:
        return jsonify({"result": commerce_agent.start_audit_job()})
    except Exception:
        app.logger.exception("Commerce Agent audit job could not start")
        return jsonify({"error": "Commerce Agent audit could not start."}), 503


@app.route("/api/commerce/recommendations", methods=["GET"])
def commerce_recommendations():
    try:
        return jsonify({"result": commerce_agent.recommendations(request.args.get("status", ""), getattr(g, "seller_id", None))})
    except Exception:
        app.logger.exception("Failed to load commerce recommendations")
        return jsonify({"error": "Commerce recommendations are temporarily unavailable. Verify DATABASE_URL and database connectivity."}), 503


@app.route("/api/commerce/recommendations/page", methods=["GET"])
def commerce_recommendations_page():
    seller_id = getattr(g, "seller_id", None)
    args = [request.args.get("status", ""), request.args.get("page", 1), request.args.get("pageSize", 25)]
    if seller_id:
        args.append(seller_id)
    try:
        return jsonify({"result": commerce_agent.recommendations_page(*args)})
    except Exception:
        app.logger.exception("Failed to load commerce recommendations page")
        return jsonify({"error": "Commerce recommendations page is temporarily unavailable."}), 503


@app.route("/api/commerce/recommendations/<recommendation_id>", methods=["GET"])
def commerce_recommendation(recommendation_id):
    result = commerce_agent.get_recommendation(recommendation_id, getattr(g, "seller_id", None))
    if not result:
        return jsonify({"error": "Recommendation not found."}), 404
    return jsonify({"result": result})


@app.route("/api/commerce/recommendations/<recommendation_id>/explain", methods=["GET"])
def commerce_recommendation_explain(recommendation_id):
    try:
        return jsonify({"result": commerce_agent.explain_recommendation(recommendation_id, getattr(g, "seller_id", None))})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404


@app.route("/api/commerce/recommendations/<recommendation_id>/approve", methods=["POST"])
def commerce_approve(recommendation_id):
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"result": commerce_agent.approve_recommendation(
            recommendation_id, body.get("approved"), g.seller_id, g.auth_user_id
        )})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/commerce/recommendations/bulk-approve", methods=["POST"])
def commerce_bulk_approve():
    body = request.get_json(silent=True) or {}
    recommendation_ids = body.get("recommendationIds") or body.get("recommendation_ids") or []
    if not isinstance(recommendation_ids, list):
        return jsonify({"error": "recommendationIds must be an array."}), 400
    try:
        return jsonify({"result": commerce_agent.bulk_approve(recommendation_ids, g.seller_id, g.auth_user_id)})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/commerce/recommendations/<recommendation_id>/<decision>", methods=["POST"])
def commerce_recommendation_decision(recommendation_id, decision):
    status = {"reject": "Rejected", "skip": "Skipped"}.get(str(decision).lower())
    if not status:
        return jsonify({"error": "Decision must be reject or skip."}), 400
    try:
        return jsonify({"result": commerce_agent.set_recommendation_status(recommendation_id, status, g.seller_id)})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/commerce/actions/<action_id>/apply", methods=["POST"])
def commerce_apply(action_id):
    try:
        return jsonify({"result": commerce_agent.apply_action(action_id, g.seller_id, g.auth_user_id)})
    except (EbayDraftError, ValueError) as exc:
        body = {"error": getattr(exc, "safe_message", str(exc))}
        if hasattr(exc, "to_public"):
            body["provider_errors"] = [exc.to_public()]
        return jsonify(body), getattr(exc, "status_code", 400)


@app.route("/api/commerce/actions/<action_id>/rollback", methods=["POST"])
def commerce_rollback(action_id):
    try:
        return jsonify({"result": commerce_agent.rollback_action(action_id, g.seller_id, g.auth_user_id)})
    except (EbayDraftError, ValueError) as exc:
        body = {"error": getattr(exc, "safe_message", str(exc))}
        if hasattr(exc, "to_public"):
            body["provider_errors"] = [exc.to_public()]
        return jsonify(body), getattr(exc, "status_code", 400)


@app.route("/api/commerce/history", methods=["GET"])
def commerce_history():
    try:
        return jsonify({"result": commerce_agent.history(getattr(g, "seller_id", None))})
    except Exception:
        app.logger.exception("Failed to load commerce history")
        return jsonify({"error": "Commerce history is temporarily unavailable."}), 503


@app.route("/api/commerce/settings", methods=["GET", "PUT"])
def commerce_settings():
    try:
        result = commerce_agent.update_settings(request.get_json(silent=True) or {}) if request.method == "PUT" else commerce_agent.settings()
        return jsonify({"result": result})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        return jsonify({"error": "Commerce Agent database is unavailable. Verify DATABASE_URL and database connectivity."}), 503


# ---------------------------------------------------------------------------
# Inventory Workspace API Routes
# ---------------------------------------------------------------------------

@app.route("/api/inventory/batches", methods=["GET", "POST"])
def inventory_batches():
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        try:
            batch = inventory_workspace.create_batch(
                seller_id=str(seller_id),
                name=body.get("name", ""),
                grouping_mode=body.get("groupingMode", "auto"),
            )
            return jsonify({"result": batch}), 201
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    try:
        batches = inventory_workspace.list_batches(str(seller_id))
        return jsonify({"result": batches})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/batches/<batch_id>", methods=["GET", "DELETE"])
def inventory_batch_get(batch_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    try:
        if request.method == "DELETE":
            return jsonify({"result": inventory_workspace.delete_batch(batch_id, str(seller_id))})
        batch = inventory_workspace.get_batch(batch_id, str(seller_id))
        return jsonify({"result": batch})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/batches/<batch_id>/export-draft-csv", methods=["POST"])
def inventory_batch_export_draft_csv(batch_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    item_ids = body.get("itemIds")
    template_csv = body.get("templateCsv") or body.get("template")
    try:
        csv_text = inventory_workspace.export_batch_seller_hub_draft_csv(
            batch_id, str(seller_id), item_ids=item_ids, template_text=template_csv
        )
    except DraftExportValidationError as exc:
        return jsonify({"error": str(exc), "validationErrors": exc.errors}), 400
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=hht_seller_hub_drafts_{batch_id[:8]}.csv"},
    )


@app.route("/api/inventory/batches/<batch_id>/photos", methods=["GET", "POST"])
def inventory_batch_photos(batch_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401

    if request.method == "GET":
        try:
            photos = inventory_workspace.list_batch_photos(batch_id, str(seller_id))
            return jsonify({"result": photos, "photos": photos})
        except KeyError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    
    files = request.files.getlist("files") or request.files.getlist("file")
    photos_to_register = []
    storage_failures = []
    if files:
        for file in files:
            filename = file.filename or "photo.jpg"
            data = file.read()
            mime_type = file.mimetype or "image/jpeg"
            try:
                asset = store_photo(
                    seller_id=str(seller_id),
                    filename=filename,
                    mime_type=mime_type,
                    data=data,
                    listing_key=f"batch_{batch_id[:8]}",
                )
                hosted_url = str(asset.get("ebayUrl") or "").strip()
                if not hosted_url.lower().startswith("https://"):
                    storage_failures.append(filename)
                    continue
                photos_to_register.append({
                    "photoAssetId": asset.get("assetId"),
                    "filename": filename,
                    "previewUrl": hosted_url,
                    "storageUrl": hosted_url,
                })
            except Exception as exc:
                app.logger.warning("Photo storage failed during batch upload: %s", exc)
                storage_failures.append(filename)
    else:
        body = request.get_json(silent=True) or {}
        photos_to_register = body.get("photos") or []

    if files and not photos_to_register:
        return jsonify({
            "error": "Photo upload could not create a hosted HTTPS image URL. Check IBM COS configuration and retry.",
            "code": "PHOTO_STORAGE_UNAVAILABLE",
        }), 502

    try:
        registered = inventory_workspace.register_batch_photos(
            batch_id, str(seller_id), photos_to_register
        )
        result = {"count": len(registered), "photos": registered}
        if storage_failures:
            result["warning"] = "Some photos could not be stored as hosted HTTPS images."
            result["failedCount"] = len(storage_failures)
            return jsonify({"result": result}), 207
        return jsonify({"result": result}), 201
    except (KeyError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/batches/<batch_id>/group-proposals", methods=["GET", "POST"])
def inventory_batch_group_proposals(batch_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    try:
        if request.method == "GET":
            proposal = inventory_workspace.latest_group_proposal(batch_id, str(seller_id))
            return jsonify({"result": proposal, "proposal": proposal})
        proposal = inventory_workspace.propose_photo_groups(batch_id, str(seller_id))
        return jsonify({"result": proposal, "proposal": proposal}), 201
    except (ValueError, PermissionError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/batches/<batch_id>/photos/groups", methods=["PUT"])
def inventory_batch_grouping(batch_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    mode = body.get("mode", "auto")
    custom_groups = body.get("customGroups")
    try:
        force = _strict_json_bool(body.get("force"), "force")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        items = inventory_workspace.apply_photo_grouping(
            batch_id, str(seller_id), mode=mode, custom_groups=custom_groups, force=force
        )
        return jsonify({"result": items})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        err_msg = str(exc)
        if "requires explicit confirmation" in err_msg or "force=True" in err_msg:
            return jsonify({
                "error": err_msg,
                "code": "CONFIRMATION_REQUIRED",
                "requiresConfirmation": True,
            }), 409
        return jsonify({"error": err_msg}), 400


def _create_inventory_batch_item(batch_id: str, seller_id: str):
    body = request.get_json(silent=True) or {}
    if "allowDestructive" in body:
        try:
            _strict_json_bool(body.get("allowDestructive"), "allowDestructive")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    try:
        item = inventory_workspace.create_item(batch_id, seller_id, body)
        return jsonify({"result": item, "item": item}), 201
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/batches/<batch_id>/items", methods=["GET", "POST"])
def inventory_batch_items(batch_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    if request.method == "POST":
        return _create_inventory_batch_item(batch_id, str(seller_id))
    try:
        items = inventory_workspace.list_batch_items(batch_id, str(seller_id))
        return jsonify({"result": items, "items": items})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


def _validate_batch_item_ids(item_ids) -> list[str]:
    if not isinstance(item_ids, list):
        raise ValueError("itemIds must be an array of item IDs.")
    for item_id in item_ids:
        if not isinstance(item_id, str):
            raise ValueError("itemIds must be an array of item IDs.")
    return item_ids


def _run_batch_analysis(batch_id: str, seller_id: str, body: dict):
    item_ids = body.get("itemIds")
    if body.get("workerQueue") is True:
        valid_ids = _validate_batch_item_ids(item_ids)
        retry_failed = _strict_json_bool(body.get("retryFailed"), "retryFailed")
        return inventory_workspace.queue_workspace_analysis(
            batch_id, seller_id, valid_ids, retry_failed=retry_failed
        )
    return inventory_workspace.start_workspace_analysis(batch_id, seller_id, item_ids)


@app.route("/api/inventory/batches/<batch_id>/analyze", methods=["POST"])
def inventory_batch_analyze(batch_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    raw_body = request.get_json(silent=True)
    body = raw_body if isinstance(raw_body, dict) else {}
    try:
        result = _run_batch_analysis(batch_id, str(seller_id), body)
        return jsonify({"result": result}), 202
    except (KeyError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400


def _destructive_conflict_status(exc: ValueError) -> int:
    msg = str(exc)
    if "Explicit confirmation" in msg or "allow_destructive" in msg.lower():
        return 409
    return 400


def _delete_inventory_item(item_id: str, seller_id: str):
    data = request.get_json(silent=True) or {}
    if "allowDestructive" in data:
        try:
            allow_destructive = _strict_json_bool(data.get("allowDestructive"), "allowDestructive")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    else:
        allow_destructive = request.args.get("allowDestructive", "").lower() in ("true", "1")
    try:
        res = inventory_workspace.delete_item(item_id, seller_id, allow_destructive=allow_destructive)
        return jsonify({"result": res, "deleted": True})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), _destructive_conflict_status(exc)


def _patch_inventory_item(item_id: str, seller_id: str):
    patch_data = request.get_json(silent=True) or {}
    try:
        item = inventory_workspace.patch_item(item_id, seller_id, patch_data)
        return jsonify({"result": item})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/<item_id>", methods=["GET", "PATCH", "DELETE"])
def inventory_item_detail(item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    if request.method == "DELETE":
        return _delete_inventory_item(item_id, str(seller_id))
    if request.method == "PATCH":
        return _patch_inventory_item(item_id, str(seller_id))
    try:
        item = inventory_workspace.get_item(item_id, str(seller_id))
        return jsonify({"result": item})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/<item_id>/photos", methods=["PUT"])
def inventory_item_photos_update(item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    try:
        allow_destructive = _strict_json_bool(body.get("allowDestructive"), "allowDestructive")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        item = inventory_workspace.update_item_photos(
            item_id, str(seller_id), body.get("photoIds") or [], body.get("coverPhotoId"), allow_destructive=allow_destructive
        )
        return jsonify({"result": item, "item": item})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), _destructive_conflict_status(exc)


@app.route("/api/inventory/items/<target_item_id>/merge", methods=["POST"])
def inventory_item_merge(target_item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    source_item_id = str(body.get("sourceItemId") or "")
    try:
        allow_destructive = _strict_json_bool(body.get("allowDestructive"), "allowDestructive")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        merged = inventory_workspace.merge_items(source_item_id, target_item_id, str(seller_id), allow_destructive=allow_destructive)
        return jsonify({"result": merged, "item": merged})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), _destructive_conflict_status(exc)


@app.route("/api/inventory/items/<item_id>/research", methods=["POST"])
def inventory_item_research(item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    clues = body.get("clues") or body
    if not isinstance(clues, dict):
        return jsonify({"error": "Research clues must be an object."}), 400
    try:
        item = inventory_workspace.enrich_item_from_research_clues(item_id, str(seller_id), clues)
        return jsonify({"result": item})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/validate", methods=["POST"])
def inventory_items_validate():
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    item_ids = body.get("itemIds") or []
    if not isinstance(item_ids, list):
        return jsonify({"error": "itemIds must be an array."}), 400
    try:
        result = inventory_workspace.validate_items(item_ids, str(seller_id))
        return jsonify({"result": result})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/approve", methods=["POST"])
def inventory_items_approve():
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    item_ids = body.get("itemIds") or []
    if not isinstance(item_ids, list):
        return jsonify({"error": "itemIds must be an array."}), 400
    try:
        result = inventory_workspace.approve_items(item_ids, str(seller_id))
        return jsonify({"result": result})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/inventory/items/<item_id>/draft-preview")
def inventory_item_draft_preview(item_id):
    try:
        result = inventory_workspace.preview_workspace_draft(item_id, str(g.seller_id))
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify({"result": result}), 200, {"Cache-Control": "no-store"}


@app.route("/api/inventory/items/submit-drafts", methods=["POST"])
def inventory_items_submit_drafts():
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    item_ids = body.get("itemIds") or []
    if not isinstance(item_ids, list):
        return jsonify({"error": "itemIds must be an array."}), 400
    try:
        result = inventory_workspace.submit_approved_drafts(item_ids, str(seller_id))
        return jsonify({"result": result})
    except EbayFeedError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/<item_id>/reanalysis", methods=["GET", "POST"])
def inventory_item_reanalysis(item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    try:
        if request.method == "GET":
            res = inventory_workspace.sync_persisted_reanalysis(item_id, str(seller_id))
            return jsonify({"result": res, **res})
        body = request.get_json(silent=True) or {}
        res = inventory_workspace.start_persisted_reanalysis(item_id, str(seller_id), body.get("sellerDefaults") or {})
        return jsonify({"result": res, **res}), 202
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/<item_id>/approve", methods=["POST", "DELETE"])
def inventory_item_single_approve(item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    try:
        if request.method == "DELETE":
            item = inventory_workspace.revoke_approval(item_id, str(seller_id))
            return jsonify({"result": item, "item": item})
        item = inventory_workspace.approve_item(item_id, str(seller_id))
        return jsonify({"result": item, "item": item})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/<item_id>/analysis", methods=["POST"])
def inventory_item_apply_analysis(item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    try:
        item = inventory_workspace.apply_analysis_result(
            item_id,
            str(seller_id),
            body.get("listing") or {},
            body.get("provenance") or {},
            str(body.get("analysisJobId") or ""),
        )
        return jsonify({"result": item, "item": item})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/<item_id>/submission", methods=["GET"])
def inventory_item_submission(item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    try:
        status = inventory_workspace.get_item_submission_status(item_id, str(seller_id))
        return jsonify({"result": status})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/inventory/items/<item_id>/submission/reconcile", methods=["POST"])
def inventory_item_submission_reconcile(item_id):
    seller_id = getattr(g, "seller_id", None)
    if not seller_id:
        return jsonify({"error": "Seller authentication is required."}), 401
    body = request.get_json(silent=True) or {}
    try:
        result = inventory_workspace.reconcile_item_submission(
            item_id,
            str(seller_id),
            resolution=str(body.get("resolution") or "poll"),
            feed_task_id=str(body.get("feedTaskId") or ""),
        )
        return jsonify({"result": result})
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except EbayFeedError as exc:
        return jsonify({"error": exc.safe_message, "provider_errors": [exc.to_public()]}), exc.status_code


@app.errorhandler(413)
def too_large(_err):
    return jsonify({"error": f"Uploaded image is too large. Limit is {MAX_UPLOAD_MB} MB."}), 413


@app.errorhandler(404)
def not_found(_err):
    path = request.path.rstrip("/") or "/"
    # Serve the Svelte shell only for extensionless client-side routes. Missing
    # files and unknown API endpoints must remain 404s instead of looking valid
    # to scanners probing for credential files.
    server_prefixes = ("/api/", "/analyze/", "/bulk-analyze/", "/export/", "/health/", "/normalize/")
    if path.startswith(server_prefixes) or os.path.splitext(path)[1]:
        return jsonify({"error": "Not found"}), 404
    return _serve_frontend()


@app.route("/")
def index():
    return _serve_frontend()


def _serve_frontend():
    index_path = os.path.join(app.static_folder or "", "index.html")
    if os.path.exists(index_path):
        return send_from_directory(app.static_folder, "index.html")
    return jsonify({"status": "Backend running", "frontend": "not built"})


def _request_files():
    files = request.files.getlist("file")
    files.extend(request.files.getlist("files"))
    return [file for file in files if file and file.filename]


def _uploaded_image(file) -> UploadedImage:
    mime_type = _mime_type(file)
    if mime_type not in ALLOWED_IMAGE_TYPES:
        raise ValueError(f"Unsupported file type '{file.content_type or file.filename}'. Upload JPEG, PNG, WebP, GIF, or HEIC.")
    data = file.read()
    if not data:
        raise ValueError("Empty image upload.")
    return UploadedImage(data=data, mime_type=mime_type, filename=file.filename or "image.jpg")


def _mime_type(file) -> str:
    if file.content_type in ALLOWED_IMAGE_TYPES:
        return file.content_type
    guessed, _ = mimetypes.guess_type(file.filename or "")
    return guessed or file.content_type or ""


def _seller_defaults_from_form() -> dict[str, str]:
    raw = request.form.get("sellerDefaults")
    if not raw:
        return {}
    import json

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    hints = parsed.get("analysisHints")
    if isinstance(hints, dict):
        allowed = {"brand", "model", "itemType", "category", "searchTerms"}
        parsed["analysisHints"] = {
            key: str(hints.get(key) or "").strip()[:160]
            for key in allowed
            if str(hints.get(key) or "").strip()
        }
    else:
        parsed.pop("analysisHints", None)
    return parsed


def _truthy(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


if __name__ == "__main__":
    print(f"HHT Catalog starting on :{PORT}")
    app.run(host="0.0.0.0", port=PORT)
