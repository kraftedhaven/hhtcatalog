"""Persisted spreadsheet-first Inventory Workspace for HHT Commerce Agent.

Provides seller-scoped normalized persistence for:
- inventory_batches
- inventory_items
- inventory_item_photos
- inventory_submissions

Compatible with existing schema.py, export_ebay_draft_csv, and Seller Hub draft feed.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

import requests
from PIL import Image, ImageOps

from .commerce_agent import (
    connect,
    init_db,
    check_listing_rules,
    validate_listing,
    start_listing_analysis_job,
    ebay_scope_status,
    run_commerce_agent_optimization,
)
from .ebay_feed import (
    upload_seller_hub_draft_csv,
    get_feed_task_details,
    EbayFeedError,
    validate_draft_photo_urls,
)
from .market_metrics import INSUFFICIENT_MARKET_MESSAGE, pricing_recommendation, sold_price_summary
from .photo_storage import local_dev_storage_enabled, read_local_dev_photo_bytes
from .schema import _draft_sku, fit_title, is_bag_listing, normalize_listing
from .title_optimizer import optimize_title

logger = logging.getLogger(__name__)

WORKFLOW_STATES = (
    "photo_staged",
    "grouped",
    "analysis_queued",
    "analysis_running",
    "needs_review",
    "ready_for_approval",
    "approved",
    "claiming",              # submission started; task ID not yet persisted
    "ambiguous_submission",  # upload sent but outcome uncertain; block retry
    "draft_submitted",
    "draft_result_available",
    "draft_failed",
)

REQUIRED_FIELDS = ("title", "price", "cat", "size")

INLINE_ANALYSIS_WORKERS = min(4, max(1, int(os.environ.get("ANALYSIS_INLINE_WORKERS", "2"))))
_WORKSPACE_ANALYSIS_EXECUTOR = ThreadPoolExecutor(
    max_workers=INLINE_ANALYSIS_WORKERS,
    thread_name_prefix="workspace-analysis",
)
_ACTIVE_ANALYSIS_FUTURES: dict[str, Any] = {}


def _submit_workspace_job(job_id: str) -> Any:
    """Submit a listing_analysis job to the workspace background executor."""
    from .commerce_agent import run_job
    future = _WORKSPACE_ANALYSIS_EXECUTOR.submit(run_job, job_id)
    _ACTIVE_ANALYSIS_FUTURES[job_id] = future
    return future


def wait_for_workspace_jobs(job_ids: list[str] | None = None, timeout: float = 5.0) -> None:
    """Wait for active workspace analysis background jobs to finish (used for test synchronization)."""
    target_ids = job_ids if job_ids is not None else list(_ACTIVE_ANALYSIS_FUTURES.keys())
    for jid in target_ids:
        fut = _ACTIVE_ANALYSIS_FUTURES.get(jid)
        if fut and not fut.done():
            try:
                fut.result(timeout=timeout)
            except Exception:
                pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def _decode(val: Any, fallback: Any = None) -> Any:
    if val is None:
        return fallback
    if isinstance(val, (dict, list)):
        return val
    try:
        return json.loads(str(val))
    except (ValueError, TypeError):
        return fallback


def _content_hash(listing: dict) -> str:
    """Stable SHA-256 hash of the listing dict for approval binding."""
    canonical = json.dumps(listing, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_content_hash(listing: dict[str, Any], photos: list[dict[str, Any]]) -> str:
    """Hash the exact listing and ordered persisted photo content approved by a seller."""
    payload = {
        "listing": listing if isinstance(listing, dict) else {},
        "photos": [
            {
                "id": str(photo.get("id") or ""),
                "url": str(_photo_image_url(photo) or ""),
                "position": int(photo.get("position") or 0),
                "isCover": bool(photo.get("isCover")),
            }
            for photo in photos
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# States that block content mutations (listing edits, photo changes)
_MUTATION_BLOCKED_STATES = frozenset({
    "draft_submitted",
    "draft_created",
    "claiming",
    "submitted",
    "processing",
    "ambiguous",
    "ambiguous_submission",
})


def _invalidate_approval(db: Any, item_id: str, seller_id: str, now: str) -> None:
    """Invalidate approval whenever the approved listing content or photos change."""
    row = db.execute(
        "SELECT workflow_status FROM inventory_items WHERE id = ? AND seller_id = ?",
        (item_id, seller_id),
    ).fetchone()
    if not row or str(row["workflow_status"] or "") not in {"approved", "ready_for_approval"}:
        return
    db.execute(
        """UPDATE inventory_items
           SET workflow_status = 'needs_review',
               seller_confirmed = ?,
               approval_content_hash = '',
               approved_content_hash = NULL,
               approved_at = NULL,
               approved_by = '',
               updated_at = ?
           WHERE id = ? AND seller_id = ?
             AND workflow_status IN ('approved', 'ready_for_approval')""",
        (False, now, item_id, seller_id),
    )


# States that invalidate approval when content changes
_APPROVAL_REQUIRED_STATES = frozenset({"approved"})


def _has_active_or_ambiguous_submission(db: Any, item_id: str, seller_id: str | None = None) -> dict[str, Any] | None:
    """Return active or ambiguous submission row for item_id if one exists."""
    if seller_id:
        row = db.execute(
            """SELECT id, status, submission_stage, feed_task_id FROM inventory_submissions
               WHERE item_id = ? AND seller_id = ?
                 AND status IN ('claiming', 'submitted', 'processing', 'ambiguous')
               ORDER BY created_at DESC LIMIT 1""",
            (item_id, seller_id),
        ).fetchone()
    else:
        row = db.execute(
            """SELECT id, status, submission_stage, feed_task_id FROM inventory_submissions
               WHERE item_id = ?
                 AND status IN ('claiming', 'submitted', 'processing', 'ambiguous')
               ORDER BY created_at DESC LIMIT 1""",
            (item_id,),
        ).fetchone()
    return dict(row) if row else None


def _assert_mutable(item_id: str, status: str, context: str = "edit", db: Any = None) -> None:
    """Raise ValueError if the item is in a state or has a submission blocking mutations."""
    if status in _MUTATION_BLOCKED_STATES:
        raise ValueError(
            f"Cannot {context} item {item_id}: it is in state '{status}' with an active "
            "or ambiguous eBay draft submission. Reconcile or complete the submission before making changes."
        )
    if db is not None:
        sql = (
            "SELECT workflow_status FROM inventory_items WHERE id = ? FOR UPDATE"
            if bool(getattr(db, "postgres", False))
            else "SELECT workflow_status FROM inventory_items WHERE id = ?"
        )
        row = db.execute(sql, (item_id,)).fetchone()
        live_status = str(row["workflow_status"] or "") if row else ""
        if live_status in _MUTATION_BLOCKED_STATES:
            raise ValueError(
                f"Cannot {context} item {item_id}: it is in state '{live_status}' with an active "
                "or ambiguous eBay draft submission. Reconcile or complete the submission before making changes."
            )
        sub = _has_active_or_ambiguous_submission(db, item_id)
        if sub:
            raise ValueError(
                f"Cannot {context} item {item_id}: it has an active or ambiguous eBay draft submission "
                f"(status='{sub.get('status')}', stage='{sub.get('submission_stage')}'). "
                "Reconcile or complete the submission before making changes."
            )


def _require_rowcount(cur: Any, item_id: str, action: str) -> None:
    if getattr(cur, "rowcount", None) == 0:
        raise ValueError(
            f"Cannot {action} item {item_id}: it has an active or ambiguous eBay draft submission "
            "(or was modified concurrently)."
        )


def seller_owns_feed_task(task_id: str, seller_id: str) -> bool:
    """Return True if the feed task belongs to the given seller."""
    if not task_id or not seller_id:
        return False
    init_db()
    with connect() as db:
        row = db.execute(
            "SELECT 1 FROM inventory_submissions WHERE feed_task_id = ? AND seller_id = ? LIMIT 1",
            (str(task_id), str(seller_id)),
        ).fetchone()
        return row is not None




# ---------------------------------------------------------------------------
# Batch Operations
# ---------------------------------------------------------------------------

def create_batch(seller_id: str, name: str = "", grouping_mode: str = "auto") -> dict[str, Any]:
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    batch_id = str(uuid.uuid4())
    name = (name or "").strip() or f"Batch {datetime.now(timezone.utc).strftime('%b %d, %Y %H:%M')}"
    if grouping_mode not in {"1", "2", "3", "auto", "manual"}:
        grouping_mode = "auto"
    now = _now_iso()

    with connect() as db:
        if not db.postgres:
            db.execute(
                "INSERT OR IGNORE INTO sellers(id, auth_user_id, status, created_at) VALUES (?, ?, 'active', ?)",
                (seller_id, f"auth-{seller_id}", now),
            )
        db.execute(
            """INSERT INTO inventory_batches(id, seller_id, name, status, photo_grouping_mode, created_at, updated_at)
               VALUES(?, ?, ?, 'open', ?, ?, ?)""",
            (batch_id, seller_id, name, grouping_mode, now, now),
        )

    return get_batch(batch_id, seller_id)


def list_batches(seller_id: str) -> list[dict[str, Any]]:
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    with connect() as db:
        rows = db.execute(
            """SELECT b.*,
                      (SELECT COUNT(*) FROM inventory_items i WHERE i.batch_id = b.id) AS item_count,
                      (SELECT COUNT(*) FROM inventory_item_photos p WHERE p.batch_id = b.id) AS photo_count
               FROM inventory_batches b
               WHERE b.seller_id = ?
               ORDER BY b.created_at DESC""",
            (seller_id,),
        ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "sellerId": str(r["seller_id"]),
                "name": str(r["name"]),
                "status": str(r["status"]),
                "photoGroupingMode": str(r["photo_grouping_mode"]),
                "itemCount": int(r["item_count"] or 0),
                "photoCount": int(r["photo_count"] or 0),
                "createdAt": str(r["created_at"]),
                "updatedAt": str(r["updated_at"]),
            }
            for r in rows
        ]


def get_or_create_compat_batch(seller_id: str) -> dict[str, Any]:
    """Find the most recent open batch for the seller, or create one for legacy compatibility."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    batches = list_batches(seller_id)
    open_batches = [b for b in batches if b.get("status") == "open"]
    if open_batches:
        return open_batches[0]
    return create_batch(seller_id, name="Upload Batch", grouping_mode="auto")


def get_batch(batch_id: str, seller_id: str) -> dict[str, Any]:
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    with connect() as db:
        row = db.execute(
            """SELECT b.*,
                      (SELECT COUNT(*) FROM inventory_items i WHERE i.batch_id = b.id) AS item_count,
                      (SELECT COUNT(*) FROM inventory_item_photos p WHERE p.batch_id = b.id) AS photo_count
               FROM inventory_batches b
               WHERE b.id = ? AND b.seller_id = ?""",
            (batch_id, seller_id),
        ).fetchone()
        if not row:
            raise KeyError(f"Batch {batch_id} not found.")
        return {
            "id": str(row["id"]),
            "sellerId": str(row["seller_id"]),
            "name": str(row["name"]),
            "status": str(row["status"]),
            "photoGroupingMode": str(row["photo_grouping_mode"]),
            "itemCount": int(row["item_count"] or 0),
            "photoCount": int(row["photo_count"] or 0),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }


def delete_batch(batch_id: str, seller_id: str) -> dict[str, Any]:
    """Delete an unused seller-owned batch before it reaches eBay."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    get_batch(batch_id, seller_id)
    with connect() as db:
        submitted = db.execute(
            """SELECT COUNT(*) AS count FROM inventory_submissions
               WHERE batch_id = ? AND status NOT IN ('failed', 'cancelled')""",
            (batch_id,),
        ).fetchone()
        if submitted and int(submitted["count"] or 0) > 0:
            raise ValueError("This batch cannot be deleted after an eBay draft submission.")
        db.execute(
            "DELETE FROM inventory_batches WHERE id = ? AND seller_id = ?",
            (batch_id, seller_id),
        )
    return {"deleted": True, "batchId": batch_id}


# ---------------------------------------------------------------------------
# Photo Registration & Grouping
# ---------------------------------------------------------------------------

def register_batch_photos(
    batch_id: str, seller_id: str, photos: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Register uploaded photos into an inventory batch and create initial item groups."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    if not photos:
        return []
    batch = get_batch(batch_id, seller_id)
    grouping_mode = batch["photoGroupingMode"]

    registered_photos = []
    now = _now_iso()

    with connect() as db:
        # Get current highest position in batch
        pos_row = db.execute(
            "SELECT COALESCE(MAX(position), -1) AS max_pos FROM inventory_item_photos WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        start_pos = (int(pos_row["max_pos"]) if pos_row else -1) + 1

        for idx, photo in enumerate(photos):
            photo_id = str(uuid.uuid4())
            photo_asset_id = photo.get("photoAssetId") or photo.get("assetId") or None
            original_filename = str(photo.get("filename") or photo.get("name") or f"photo_{start_pos + idx}.jpg")[:180]
            preview_url = str(photo.get("previewUrl") or photo.get("url") or "")
            storage_url = str(photo.get("storageUrl") or photo.get("ebayUrl") or preview_url)

            db.execute(
                """INSERT INTO inventory_item_photos(
                    id, batch_id, item_id, photo_asset_id, original_filename,
                    preview_url, storage_url, position, is_cover, created_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    photo_id,
                    batch_id,
                    photo_asset_id,
                    original_filename,
                    preview_url,
                    storage_url,
                    start_pos + idx,
                    False,
                    now,
                ),
            )
            registered_photos.append({
                "id": photo_id,
                "batchId": batch_id,
                "photoAssetId": photo_asset_id,
                "originalFilename": original_filename,
                "previewUrl": preview_url,
                "storageUrl": storage_url,
                "position": start_pos + idx,
                "isCover": False,
            })

    with connect() as db:
        existing_items = db.execute(
            "SELECT id FROM inventory_items WHERE batch_id = ?",
            (batch_id,),
        ).fetchall()

    if grouping_mode == "manual":
        pass
    elif not existing_items:
        apply_photo_grouping(batch_id, seller_id, mode=grouping_mode, force=True)
    else:
        _group_new_photos(batch_id, seller_id, registered_photos, mode=grouping_mode)
    return registered_photos


def check_batch_has_protected_items(batch_id: str) -> tuple[bool, list[str]]:
    """Check if any items in the batch have seller edits, analysis results, approvals, or submissions."""
    with connect() as db:
        items = db.execute(
            "SELECT * FROM inventory_items WHERE batch_id = ?",
            (batch_id,),
        ).fetchall()
        if not items:
            return False, []

        protected_ids = []
        for item in items:
            item_id = str(item["id"])
            status = str(item["workflow_status"] or "")
            if status not in ("grouped", "photo_staged", ""):
                protected_ids.append(item_id)
                continue
            if item["analysis_job_id"]:
                protected_ids.append(item_id)
                continue
            if bool(item["seller_confirmed"]):
                protected_ids.append(item_id)
                continue
            listing = _decode(item["listing_json"], {})
            if listing.get("title") or listing.get("price") or listing.get("brand") or listing.get("size"):
                protected_ids.append(item_id)
                continue
            prov = _decode(item["provenance_json"], {})
            has_prov_edits = any(
                p.get("source") in (
                    "seller_input",
                    "observed_photo_fact",
                    "ai_inference",
                    "market_sold_comp",
                    "market_active_comp",
                    "demand_signal",
                    "fallback_estimate",
                    "ai_estimate",
                    "photo_evidence",
                )
                or p.get("sellerConfirmed")
                for p in prov.values()
                if isinstance(p, dict)
            )
            if has_prov_edits:
                protected_ids.append(item_id)
                continue

        if not protected_ids:
            subs = db.execute(
                """SELECT s.item_id FROM inventory_submissions s
                   JOIN inventory_items i ON s.item_id = i.id
                   WHERE i.batch_id = ?""",
                (batch_id,),
            ).fetchall()
            if subs:
                protected_ids.extend([str(s["item_id"]) for s in subs])

        return len(protected_ids) > 0, list(set(protected_ids))


def _group_new_photos(
    batch_id: str, seller_id: str, new_photos: list[dict[str, Any]], mode: str = "3"
) -> list[dict[str, Any]]:
    """Group newly uploaded photos into new items without modifying or deleting existing items."""
    if not new_photos or mode == "manual":
        return []
    step = 3
    if mode == "1":
        step = 1
    elif mode == "2":
        step = 2
    elif mode == "3":
        step = 3
    elif mode == "auto":
        step = 3

    now = _now_iso()
    created_items = []
    with connect() as db:
        for i in range(0, len(new_photos), step):
            group = new_photos[i : i + step]
            item_id = str(uuid.uuid4())
            cover_photo = group[0] if group else None
            cover_url = cover_photo.get("storageUrl") or cover_photo.get("previewUrl") or ""

            filenames = [p.get("originalFilename") or p.get("filename") or "" for p in group]
            has_duplicates = len(filenames) != len(set(filenames))

            initial_listing = {
                "title": "",
                "price": "",
                "cat": "",
                "cid": "",
                "brand": "",
                "size": "",
                "cnote": "Pre-owned in good condition.",
                "cid_condition": "3000",
                "quantity": 1,
                "pic": " ".join(filter(None, [p.get("storageUrl") or p.get("previewUrl") for p in group])),
                "coverUrl": cover_url,
                "photoCount": len(group),
                "notes": "Group flagged: duplicate photo filenames detected." if has_duplicates else "",
            }

            initial_provenance = {
                "title": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                "price": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                "brand": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                "size": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                "cat": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
            }

            validation = check_listing_rules(initial_listing, len(group), {})

            db.execute(
                """INSERT INTO inventory_items(
                    id, batch_id, seller_id, listing_json, provenance_json,
                    workflow_status, validation_json, pricing_options_json,
                    title_candidates_json, analysis_job_id, seller_confirmed,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'grouped', ?, '{}', '{}', '', ?, ?, ?)""",
                (
                    item_id,
                    batch_id,
                    seller_id,
                    _json(initial_listing),
                    _json(initial_provenance),
                    _json(validation),
                    False,
                    now,
                    now,
                ),
            )

            for p_pos, photo in enumerate(group):
                is_cover = bool(p_pos == 0)
                db.execute(
                    """UPDATE inventory_item_photos
                       SET item_id = ?, position = ?, is_cover = ?
                       WHERE id = ?""",
                    (item_id, p_pos, is_cover, photo["id"]),
                )
            created_items.append(item_id)

    return list_batch_items(batch_id, seller_id)


def apply_photo_grouping(
    batch_id: str,
    seller_id: str,
    mode: str = "auto",
    custom_groups: list[list[str]] | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Group photos in a batch into inventory items.
    
    mode can be '1', '2', '3', or 'auto'.
    If custom_groups is given, each element is a list of photo IDs.
    If the batch contains items with edits, analysis, approvals, or submissions,
    regrouping requires force=True and preserves item data wherever possible.
    """
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    get_batch(batch_id, seller_id)
    now = _now_iso()

    has_protected, protected_ids = check_batch_has_protected_items(batch_id)
    if has_protected and not force:
        raise ValueError(
            f"Batch contains {len(protected_ids)} item(s) with edits, analysis, approvals, or submissions. "
            "Regrouping requires explicit confirmation (force=True) to prevent accidental data loss."
        )

    with connect() as db:
        all_photos = db.execute(
            """SELECT * FROM inventory_item_photos
               WHERE batch_id = ?
               ORDER BY position ASC, created_at ASC""",
            (batch_id,),
        ).fetchall()
        photo_records = [dict(p) for p in all_photos]

        if not photo_records:
            return []

        photo_to_item_id = {str(p["id"]): str(p["item_id"]) for p in photo_records if p["item_id"]}

        existing_items_rows = db.execute(
            "SELECT * FROM inventory_items WHERE batch_id = ?",
            (batch_id,),
        ).fetchall()
        for existing_row in existing_items_rows:
            _assert_mutable(str(existing_row["id"]), str(existing_row["workflow_status"] or ""), "regroup", db=db)
        available_existing_items = {str(it["id"]): dict(it) for it in existing_items_rows}

        # Determine groupings
        groupings: list[list[dict[str, Any]]] = []
        if custom_groups is not None:
            photo_by_id = {str(p["id"]): p for p in photo_records}
            for group in custom_groups:
                g = [photo_by_id[pid] for pid in group if pid in photo_by_id]
                if g:
                    groupings.append(g)
            # Gather unassigned photos
            assigned_ids = {str(p["id"]) for g in groupings for p in g}
            unassigned = [p for p in photo_records if str(p["id"]) not in assigned_ids]
            if unassigned:
                for p in unassigned:
                    groupings.append([p])
        elif mode == "manual":
            groupings = []
        else:
            step = 3
            if mode == "1":
                step = 1
            elif mode == "2":
                step = 2
            elif mode == "3":
                step = 3
            elif mode == "auto":
                step = 3

            for i in range(0, len(photo_records), step):
                groupings.append(photo_records[i : i + step])

        used_item_ids = set()
        created_items = []

        for g_idx, group in enumerate(groupings):
            cover_photo = group[0] if group else None
            cover_url = cover_photo["storage_url"] or cover_photo["preview_url"] if cover_photo else ""
            filenames = [p["original_filename"] for p in group]
            has_duplicates = len(filenames) != len(set(filenames))
            pic_str = " ".join(filter(None, [p["storage_url"] or p["preview_url"] for p in group]))

            # Check if this group can reuse an existing item to preserve edits/analysis
            matched_item = None
            for p in group:
                pid = str(p["id"])
                prev_item_id = photo_to_item_id.get(pid)
                if prev_item_id and prev_item_id in available_existing_items and prev_item_id not in used_item_ids:
                    matched_item = available_existing_items[prev_item_id]
                    break

            if matched_item:
                item_id = str(matched_item["id"])
                used_item_ids.add(item_id)
                existing_listing = _decode(matched_item["listing_json"], {})
                existing_listing["pic"] = pic_str
                existing_listing["coverUrl"] = cover_url
                existing_listing["photoCount"] = len(group)
                if has_duplicates:
                    notes = existing_listing.get("notes", "")
                    if "duplicate photo filenames" not in notes:
                        existing_listing["notes"] = (notes + " Group flagged: duplicate photo filenames detected.").strip()

                validation = check_listing_rules(existing_listing, len(group), {})
                matched_status = str(matched_item.get("workflow_status") or "")
                cur = db.execute(
                    """UPDATE inventory_items
                       SET listing_json = ?, validation_json = ?, updated_at = ?
                       WHERE id = ? AND workflow_status = ?""",
                    (_json(existing_listing), _json(validation), now, item_id, matched_status),
                )
                _require_rowcount(cur, item_id, "regroup")
                old_photo_ids = [str(p["id"]) for p in photo_records if str(p.get("item_id") or "") == item_id]
                new_photo_ids = [str(p["id"]) for p in group]
                if old_photo_ids != new_photo_ids:
                    _invalidate_approval(db, item_id, seller_id, now)
            else:
                item_id = str(uuid.uuid4())
                initial_listing = {
                    "title": "",
                    "price": "",
                    "cat": "",
                    "cid": "",
                    "brand": "",
                    "size": "",
                    "cnote": "Pre-owned in good condition.",
                    "cid_condition": "3000",
                    "quantity": 1,
                    "pic": pic_str,
                    "coverUrl": cover_url,
                    "photoCount": len(group),
                    "notes": "Group flagged: duplicate photo filenames detected." if has_duplicates else "",
                }

                initial_provenance = {
                    "title": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                    "price": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                    "brand": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                    "size": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                    "cat": {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False},
                }

                validation = check_listing_rules(initial_listing, len(group), {})

                db.execute(
                    """INSERT INTO inventory_items(
                        id, batch_id, seller_id, listing_json, provenance_json,
                        workflow_status, validation_json, pricing_options_json,
                        title_candidates_json, analysis_job_id, seller_confirmed,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'grouped', ?, '{}', '{}', '', ?, ?, ?)""",
                    (
                        item_id,
                        batch_id,
                        seller_id,
                        _json(initial_listing),
                        _json(initial_provenance),
                        _json(validation),
                        False,
                        now,
                        now,
                    ),
                )

            # Update photos for this item
            for p_pos, photo in enumerate(group):
                is_cover = bool(p_pos == 0)
                db.execute(
                    """UPDATE inventory_item_photos
                       SET item_id = ?, position = ?, is_cover = ?
                       WHERE id = ?""",
                    (item_id, p_pos, is_cover, photo["id"]),
                )

            created_items.append(item_id)

        # Remove orphaned items that no longer have any photos assigned
        for old_id, old_item in available_existing_items.items():
            if old_id not in used_item_ids:
                old_status = str(old_item.get("workflow_status") or "")
                cur = db.execute(
                    "DELETE FROM inventory_items WHERE id = ? AND workflow_status = ?",
                    (old_id, old_status),
                )
                _require_rowcount(cur, old_id, "regroup")

    return list_batch_items(batch_id, seller_id)


# ---------------------------------------------------------------------------
# Listing & Inspecting Items & Job Reconciliation
# ---------------------------------------------------------------------------

def reconcile_stale_item_analyses(seller_id: str, max_age_seconds: int = 180) -> int:
    """Reconcile items stuck in analysis_queued or analysis_running.

    1. If the job completed, apply prepopulate_item_from_analysis to move it to needs_review.
    2. If the job failed, move item to needs_review with sanitized diagnostic error.
    3. If elapsed time >= max_age_seconds, time out the job and move item to needs_review with timeout message.
    """
    if not seller_id:
        return 0
    init_db()
    reconciled = 0
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    with connect() as db:
        stuck_items = db.execute(
            """SELECT id, analysis_job_id, workflow_status, updated_at, listing_json
               FROM inventory_items
               WHERE seller_id = ? AND workflow_status IN ('analysis_queued', 'analysis_running')""",
            (seller_id,),
        ).fetchall()

    for itm in stuck_items:
        item_id = str(itm["id"])
        job_id = str(itm["analysis_job_id"] or "")
        updated_at_str = str(itm["updated_at"] or "")
        age_seconds = 0.0
        if updated_at_str:
            try:
                dt = datetime.fromisoformat(updated_at_str.replace("Z", "+00:00"))
                age_seconds = (now - dt).total_seconds()
            except Exception:
                age_seconds = 0.0

        job_row = None
        if job_id:
            with connect() as db:
                job_row = db.execute(
                    "SELECT id, status, result_json, error FROM commerce_jobs WHERE id = ? AND seller_id = ?",
                    (job_id, seller_id),
                ).fetchone()

        if job_row:
            status = str(job_row["status"])
            if status == "completed":
                raw_res = _decode(job_row["result_json"], {})
                try:
                    prepopulate_item_from_analysis(item_id, seller_id, raw_res, expected_job_id=job_id)
                    reconciled += 1
                    continue
                except Exception as exc:
                    logger.warning("Reconciliation prepopulate failed for %s: %s", item_id, exc)
            elif status == "failed":
                listing = _decode(itm["listing_json"], {})
                listing["analysisStatus"] = "failed"
                listing["analysisError"] = str(job_row["error"] or "Analysis failed. Click Retry to run analysis again.")
                with connect() as db:
                    db.execute(
                        """UPDATE inventory_items
                           SET listing_json = ?, workflow_status = 'needs_review', updated_at = ?
                           WHERE id = ? AND seller_id = ?""",
                        (_json(listing), now_iso, item_id, seller_id),
                    )
                reconciled += 1
                continue
            elif status == "running" and age_seconds >= max_age_seconds:
                with connect() as db:
                    db.execute(
                        "UPDATE commerce_jobs SET status = 'failed', error = 'Analysis timed out.', updated_at = ? WHERE id = ?",
                        (now_iso, job_id),
                    )
                    listing = _decode(itm["listing_json"], {})
                    listing["analysisStatus"] = "timeout"
                    listing["analysisError"] = "Analysis timed out after 3 minutes without completing. Click Retry to run analysis again."
                    db.execute(
                        """UPDATE inventory_items
                           SET listing_json = ?, workflow_status = 'needs_review', updated_at = ?
                           WHERE id = ? AND seller_id = ?""",
                        (_json(listing), now_iso, item_id, seller_id),
                    )
                reconciled += 1
                continue
        else:
            if age_seconds >= max_age_seconds or not job_id:
                listing = _decode(itm["listing_json"], {})
                listing["analysisStatus"] = "failed"
                listing["analysisError"] = "Analysis job not found or timed out. Click Retry to run analysis again."
                with connect() as db:
                    db.execute(
                        """UPDATE inventory_items
                           SET listing_json = ?, workflow_status = 'needs_review', updated_at = ?
                           WHERE id = ? AND seller_id = ?""",
                        (_json(listing), now_iso, item_id, seller_id),
                    )
                reconciled += 1

    return reconciled


def _format_pricing_convenience(pricing_options: Any) -> dict[str, Any]:
    opts = pricing_options if isinstance(pricing_options, dict) else {}
    quick = opts.get("quick_sale") if isinstance(opts.get("quick_sale"), dict) else {}
    balanced = opts.get("balanced") if isinstance(opts.get("balanced"), dict) else {}
    premium = opts.get("premium") if isinstance(opts.get("premium"), dict) else {}
    return {
        "pricingOptions": opts,
        "pricingTiers": {
            **({"quickSale": quick} if quick else {}),
            **({"balanced": balanced} if balanced else {}),
            **({"premium": premium} if premium else {}),
        },
        "quickSalePrice": quick.get("price"),
        "balancedPrice": balanced.get("price"),
        "premiumPrice": premium.get("price"),
    }


def list_batch_items(batch_id: str, seller_id: str) -> list[dict[str, Any]]:
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    reconcile_stale_item_analyses(seller_id)
    with connect() as db:
        rows = db.execute(
            """SELECT i.*
               FROM inventory_items i
               WHERE i.batch_id = ? AND i.seller_id = ?
               ORDER BY i.created_at ASC""",
            (batch_id, seller_id),
        ).fetchall()

        # Fetch all photos for this batch
        photos_rows = db.execute(
            """SELECT p.*
               FROM inventory_item_photos p
               WHERE p.batch_id = ?
               ORDER BY p.item_id, p.position ASC""",
            (batch_id,),
        ).fetchall()

        photos_by_item: dict[str, list[dict[str, Any]]] = {}
        for p in photos_rows:
            item_id = str(p["item_id"]) if p["item_id"] else "unassigned"
            photos_by_item.setdefault(item_id, []).append({
                "id": str(p["id"]),
                "photoAssetId": str(p["photo_asset_id"]) if p["photo_asset_id"] else None,
                "originalFilename": str(p["original_filename"]),
                "previewUrl": str(p["preview_url"]),
                "storageUrl": str(p["storage_url"]),
                "position": int(p["position"] or 0),
                "isCover": bool(p["is_cover"]),
            })

        items = []
        for r in rows:
            iid = str(r["id"])
            item_photos = photos_by_item.get(iid, [])
            listing = _decode(r["listing_json"], {})
            provenance = _decode(r["provenance_json"], {})
            validation = _decode(r["validation_json"], {})
            pricing_options = _decode(r["pricing_options_json"], {})
            title_candidates = _decode(r["title_candidates_json"], {})

            cover_photo = next((p for p in item_photos if p["isCover"]), None) or (item_photos[0] if item_photos else None)

            items.append({
                "id": iid,
                "batchId": str(r["batch_id"]),
                "sellerId": str(r["seller_id"]),
                "listing": listing,
                "provenance": provenance,
                "workflowStatus": str(r["workflow_status"]),
                "validation": validation,
                **_format_pricing_convenience(pricing_options),
                "titleCandidates": title_candidates,
                "analysisJobId": str(r["analysis_job_id"] or ""),
                "sellerConfirmed": bool(r["seller_confirmed"]),
                "approvalContentHash": str(r["approval_content_hash"] or r["approved_content_hash"] or ""),
                "approvedAt": str(r["approved_at"]) if r["approved_at"] else None,
                "approvedBy": str(r["approved_by"] or ""),
                "photos": item_photos,
                "photoCount": len(item_photos),
                "coverThumbnail": cover_photo["previewUrl"] if cover_photo else "",
                "createdAt": str(r["created_at"]),
                "updatedAt": str(r["updated_at"]),
            })
        return items


def get_item(item_id: str, seller_id: str, *, reconcile: bool = True) -> dict[str, Any]:
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    with connect() as db:
        row = db.execute(
            "SELECT * FROM inventory_items WHERE id = ? AND seller_id = ?",
            (item_id, seller_id),
        ).fetchone()
        if not row:
            raise KeyError(f"Item {item_id} not found.")

        if reconcile and str(row["workflow_status"] or "") in ("analysis_queued", "analysis_running"):
            reconcile_stale_item_analyses(seller_id)
            row = db.execute(
                "SELECT * FROM inventory_items WHERE id = ? AND seller_id = ?",
                (item_id, seller_id),
            ).fetchone()
            if not row:
                raise KeyError(f"Item {item_id} not found.")

        photo_rows = db.execute(
            "SELECT * FROM inventory_item_photos WHERE item_id = ? ORDER BY position ASC",
            (item_id,),
        ).fetchall()
        photos = [
            {
                "id": str(p["id"]),
                "photoAssetId": str(p["photo_asset_id"]) if p["photo_asset_id"] else None,
                "originalFilename": str(p["original_filename"]),
                "previewUrl": str(p["preview_url"]),
                "storageUrl": str(p["storage_url"]),
                "position": int(p["position"] or 0),
                "isCover": bool(p["is_cover"]),
            }
            for p in photo_rows
        ]
        cover_photo = next((p for p in photos if p["isCover"]), None) or (photos[0] if photos else None)
        pricing_options = _decode(row["pricing_options_json"], {})

        return {
            "id": str(row["id"]),
            "batchId": str(row["batch_id"]),
            "sellerId": str(row["seller_id"]),
            "listing": _decode(row["listing_json"], {}),
            "provenance": _decode(row["provenance_json"], {}),
            "workflowStatus": str(row["workflow_status"]),
            "validation": _decode(row["validation_json"], {}),
            **_format_pricing_convenience(pricing_options),
            "titleCandidates": _decode(row["title_candidates_json"], {}),
            "analysisJobId": str(row["analysis_job_id"] or ""),
            "sellerConfirmed": bool(row["seller_confirmed"]),
            "approvalContentHash": str(row["approval_content_hash"] or row["approved_content_hash"] or ""),
            "approvedAt": str(row["approved_at"]) if row["approved_at"] else None,
            "approvedBy": str(row["approved_by"] or ""),
            "photos": photos,
            "photoCount": len(photos),
            "coverThumbnail": cover_photo["previewUrl"] if cover_photo else "",
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }


# ---------------------------------------------------------------------------
# Patching Editable Fields & Provenance Tracking
# ---------------------------------------------------------------------------

def _execute_patch_item_update(
    db: Any,
    item_id: str,
    seller_id: str,
    listing: dict[str, Any],
    provenance: dict[str, Any],
    validation: dict[str, Any],
    new_status: str,
    modified_fields: set[str],
    clear_approval: bool,
    now: str,
    expected_updated_at: str,
) -> None:
    live_row = db.execute(
        "SELECT workflow_status, approval_content_hash FROM inventory_items WHERE id = ? AND seller_id = ?",
        (item_id, seller_id),
    ).fetchone()
    if not live_row:
        raise KeyError(f"Item {item_id} not found.")
    live_status = str(live_row["workflow_status"] or "")
    live_hash = str(live_row["approval_content_hash"] or "")
    _assert_mutable(item_id, live_status, "edit", db=db)

    if live_status == "approved" and modified_fields:
        new_status = "needs_review"
        clear_approval = True

    if clear_approval:
        cur = db.execute(
            """UPDATE inventory_items
               SET listing_json = ?, provenance_json = ?, validation_json = ?,
                   workflow_status = ?, seller_confirmed = ?,
                   approval_content_hash = '', approved_content_hash = NULL,
                   approved_at = NULL, approved_by = '', updated_at = ?
               WHERE id = ? AND seller_id = ? AND workflow_status = ? AND approval_content_hash = ? AND updated_at = ?""",
            (
                _json(listing), _json(provenance), _json(validation),
                new_status, False, now, item_id, seller_id, live_status, live_hash, expected_updated_at,
            ),
        )
    else:
        cur = db.execute(
            """UPDATE inventory_items
               SET listing_json = ?, provenance_json = ?, validation_json = ?,
                   workflow_status = ?, updated_at = ?
               WHERE id = ? AND seller_id = ? AND workflow_status = ? AND approval_content_hash = ? AND updated_at = ?""",
            (
                _json(listing), _json(provenance), _json(validation),
                new_status, now, item_id, seller_id, live_status, live_hash, expected_updated_at,
            ),
        )
    if getattr(cur, "rowcount", None) == 0:
        raise ValueError(
            f"Cannot edit item {item_id}: it has an active or ambiguous eBay draft submission "
            "(or was modified concurrently). Reconcile or complete the submission before making changes."
        )


_PRESERVED_ENRICHMENT_KEYS = (
    "aiEstimatedPrice",
    "visionEstimatedPrice",
    "soldPricing",
    "soldComparableSummary",
    "soldPrice",
    "soldSampleSize",
    "activeListingEstimate",
    "activeComparablePrice",
    "activeSampleSize",
    "lowActivePrice",
    "highActivePrice",
    "pricingRecommendation",
    "pricingSource",
    "pricingStrategy",
    "pricingSearchKeywords",
    "marketEvidenceIdentity",
    "insufficientMarketEvidence",
    "marketMessage",
    "demandMetrics",
    "titleSeoMetadata",
    "titleOptimization",
    "commerceAgent",
    "itemSpecificRecommendations",
    "analysisStatus",
    "analysisError",
    "categoryName",
    "sellerEditedTitle",
    "sellerEditedPrice",
    "sellerEditedMetadata",
    "measurements",
    "labelOcr",
    "serialNumber",
    "madeIn",
    "itemSpecifics",
    "quantity",
    "upc",
    "notes",
    "tagReadings",
    "conditionIssues",
    "photoRoles",
    "uncertainFields",
    "needsReview",
    "photoAnalysisSummary",
    "fieldEvidence",
    "attributeEvidence",
    "suggestedCoverPhotoIndex",
    "suggestedCoverPhotoId",
    "suggestedCoverReason",
    "auditDiscrepancies",
    "auditMissedFields",
    "auditVisibleFlaws",
    "auditTagText",
    "researchClues",
)


def _extract_preserved_metadata(listing: dict[str, Any]) -> dict[str, Any]:
    """Capture Commerce Agent and non-schema metadata before normalize_listing()."""
    return {
        key: listing[key]
        for key in _PRESERVED_ENRICHMENT_KEYS
        if key in listing
    }


def _restore_preserved_metadata(listing: dict[str, Any], preserved: dict[str, Any]) -> None:
    """Restore Commerce Agent and non-schema metadata dropped by normalize_listing()."""
    for key, value in preserved.items():
        if key not in listing or listing[key] in ("", None):
            listing[key] = value


def _saved_desc_value(listing: dict[str, Any], provenance: dict[str, Any], modified_fields: set[str]) -> str | None:
    raw_desc = str(listing.get("desc") or "")
    if "desc" in modified_fields:
        return raw_desc
    desc_prov = provenance.get("desc")
    if isinstance(desc_prov, dict) and desc_prov.get("sellerConfirmed"):
        return raw_desc
    return raw_desc if raw_desc.strip() else None


_EDITABLE_ATTRIBUTE_BLANK_KEYS = (
    "brand", "model", "size", "color", "dept", "type", "style", "theme",
    "mat", "pat", "slv", "nk", "sea", "occ", "st", "vin", "madeIn", "serialNumber", "measurements",
)


def _clear_confirmed_uncertainty(
    listing: dict[str, Any], provenance: dict[str, Any], confirmed_fields: set[str]
) -> None:
    if not confirmed_fields:
        return
    field_ev = listing.get("fieldEvidence") if isinstance(listing.get("fieldEvidence"), dict) else None
    for fname in confirmed_fields:
        entry = provenance.get(fname)
        if isinstance(entry, dict):
            entry["uncertain"] = False
            entry["needsConfirmation"] = False
        if field_ev and isinstance(field_ev.get(fname), dict):
            field_ev[fname]["uncertain"] = False
            field_ev[fname]["needsConfirmation"] = False
            field_ev[fname]["sellerConfirmed"] = True
            val = listing.get(fname)
            if str(val or "").strip():
                field_ev[fname]["value"] = val
    raw_uncertain = listing.get("uncertainFields")
    if isinstance(raw_uncertain, list):
        listing["uncertainFields"] = [
            item for item in raw_uncertain
            if isinstance(item, dict) and str(item.get("field") or "") not in confirmed_fields
        ]
        summary = listing.get("photoAnalysisSummary")
        if isinstance(summary, dict):
            summary["uncertainFieldCount"] = len(listing["uncertainFields"])


def _expand_alias_fields(fields: set[str]) -> set[str]:
    expanded = set(fields)
    if "cat" in expanded or "categoryName" in expanded:
        expanded.update({"cat", "categoryName"})
    if "cid" in expanded or "condition" in expanded:
        expanded.update({"cid", "condition"})
    return expanded


def _strip_not_visible_placeholders(
    listing: dict[str, Any], keep_blank: set[str] | None = None
) -> None:
    targets = keep_blank if keep_blank is not None else set(_EDITABLE_ATTRIBUTE_BLANK_KEYS)
    for key in targets:
        val = str(listing.get(key) or "").strip()
        if val.casefold() in {"not visible", "unknown"}:
            listing[key] = ""


def _is_allowed_photo_fetch_url(url: str) -> bool:
    clean = str(url or "").strip().lower()
    if clean.startswith("https://"):
        return True
    return local_dev_storage_enabled() and "/api/dev-photos/" in clean


_MODIFIED_SPECIFIC_LABELS = {
    "brand": "Brand",
    "size": "Size",
    "color": "Color",
    "dept": "Department",
    "type": "Type",
    "style": "Style",
    "theme": "Theme",
    "mat": "Material",
    "pat": "Pattern",
    "vin": "Vintage",
    "madeIn": "Made In",
    "model": "Model",
    "slv": "Sleeve Length",
    "nk": "Neckline",
    "sea": "Season",
    "occ": "Occasion",
    "st": "Size Type",
}


def _sync_specifics_for_modified_fields(listing: dict[str, Any], modified_fields: set[str]) -> None:
    """Keep itemSpecifics aligned when the seller edits or confirms canonical fields."""
    if not modified_fields or "itemSpecifics" in modified_fields:
        return
    raw_specs = listing.get("itemSpecifics")
    if not isinstance(raw_specs, dict):
        raw_specs = {}
    specs = dict(raw_specs)
    lower_lookup = {str(k).casefold(): str(k) for k in specs}
    for field in modified_fields:
        label = _MODIFIED_SPECIFIC_LABELS.get(field)
        if not label:
            continue
        existing_key = lower_lookup.get(label.casefold()) or label
        val = str(listing.get(field) or "").strip()
        if not val or val.casefold() in {"not visible", "unknown", "n/a", "none"}:
            specs.pop(existing_key, None)
        else:
            specs[existing_key] = val[:65]
    listing["itemSpecifics"] = specs


def _missing_required_fields(listing: dict[str, Any]) -> list[str]:
    required = ("title", "price", "cat") if is_bag_listing(listing) else ("title", "price", "cat", "size")
    missing = [f for f in required if not str(listing.get(f) or "").strip()]
    try:
        if "price" not in missing and float(listing.get("price") or 0) <= 0:
            missing.append("price")
    except (TypeError, ValueError):
        if "price" not in missing:
            missing.append("price")
    return missing


def patch_item(item_id: str, seller_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Patch editable item fields with seller provenance tracking and auto re-validation."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    current_item = get_item(item_id, seller_id)
    listing = dict(current_item["listing"])
    provenance = dict(current_item["provenance"])
    pricing_options = dict(current_item["pricingOptions"])
    title_candidates = dict(current_item["titleCandidates"])
    current_status = current_item["workflowStatus"]

    # Allowed fields to patch
    editable_keys = {
        "title", "price", "cat", "categoryName", "cid", "brand", "model", "size",
        "color", "dept", "type", "style", "theme", "mat", "pat", "cnote",
        "condition", "cid_condition", "quantity", "desc", "madeIn", "serialNumber",
        "measurements", "itemSpecifics", "labelOcr", "vin", "slv", "nk", "sea", "occ", "st",
        "notes", "upc", "sku",
    }

    modified_fields = set()
    for key, val in patch.items():
        if key in editable_keys:
            prev_val = listing.get(key)
            if prev_val != val:
                listing[key] = val
                modified_fields.add(key)
                provenance[key] = {
                    "source": "seller_input",
                    "confidence": "high",
                    "evidence": "Seller edited value",
                    "sellerConfirmed": True,
                }
                if key == "title":
                    listing["sellerEditedTitle"] = True
                elif key == "price":
                    listing["sellerEditedPrice"] = True

    # Handle selecting a title candidate
    chosen_candidate = patch.get("selectedTitleCandidate")
    if chosen_candidate and chosen_candidate in title_candidates:
        candidate_info = title_candidates[chosen_candidate]
        listing["title"] = candidate_info.get("title", listing.get("title", ""))
        listing["sellerEditedTitle"] = True
        modified_fields.add("title")
        provenance["title"] = {
            "source": "seller_input",
            "legacySource": candidate_info.get("provenanceSource") or "ai_estimate",
            "confidence": candidate_info.get("confidence", "medium"),
            "evidence": f"Seller selected candidate: {chosen_candidate}",
            "sellerConfirmed": True,
        }

    # Handle selecting a pricing option
    chosen_pricing = patch.get("selectedPricingOption")
    if chosen_pricing and chosen_pricing in pricing_options:
        opt = pricing_options[chosen_pricing]
        listing["price"] = str(opt.get("price", listing.get("price", "")))
        requires_confirm = bool(patch.get("confirmPrice", True))
        modified_fields.add("price")
        if not requires_confirm:
            listing["sellerEditedPrice"] = True
        provenance["price"] = {
            "source": str(opt.get("source") or "fallback_estimate"),
            "legacySource": "ai_estimate",
            "confidence": opt.get("confidence", "medium"),
            "evidence": f"Selected pricing option: {chosen_pricing}",
            "sellerConfirmed": not requires_confirm,
        }

    # Handle explicit seller confirmations
    confirmed_now = _expand_alias_fields(modified_fields)
    confirm_field = patch.get("confirmField")
    if confirm_field:
        targets = _expand_alias_fields({str(confirm_field)})
        confirmed_now.update(targets)
        for target_field in targets:
            if isinstance(provenance.get(target_field), dict):
                provenance[target_field]["sellerConfirmed"] = True
            else:
                provenance[target_field] = {
                    "source": "seller_input",
                    "confidence": "high",
                    "evidence": "Seller confirmed value",
                    "sellerConfirmed": True,
                }

    if patch.get("confirmAll") is True:
        for k, f in provenance.items():
            if isinstance(f, dict):
                f["sellerConfirmed"] = True
                confirmed_now.add(str(k))
        if isinstance(listing.get("uncertainFields"), list):
            for u in listing["uncertainFields"]:
                if isinstance(u, dict) and u.get("field"):
                    confirmed_now.add(str(u["field"]))

    _clear_confirmed_uncertainty(listing, provenance, confirmed_now)
    blank_before = {
        k for k in _EDITABLE_ATTRIBUTE_BLANK_KEYS
        if str(listing.get(k) or "").strip().casefold() in {"", "not visible", "unknown"}
    }

    # Preserve seller edits before normalization
    seller_edited_title = bool(listing.get("sellerEditedTitle"))
    saved_title = listing.get("title")
    saved_price = listing.get("price")
    saved_cat = listing.get("cat")
    saved_category_name = listing.get("categoryName")
    saved_cid = listing.get("cid")
    saved_desc = _saved_desc_value(listing, provenance, modified_fields)

    # Auto-normalize listing attributes while preserving Commerce Agent metadata
    _sync_specifics_for_modified_fields(listing, modified_fields)
    preserved_meta = _extract_preserved_metadata(listing)
    listing = normalize_listing(listing)
    _restore_preserved_metadata(listing, preserved_meta)
    _strip_not_visible_placeholders(listing, blank_before)

    # Restore exact seller-edited or previously analyzed values
    if seller_edited_title and saved_title:
        listing["title"] = str(saved_title)
        listing["sellerEditedTitle"] = True
    if saved_price:
        listing["price"] = str(saved_price)
    if saved_cat:
        listing["cat"] = str(saved_cat)
    if saved_category_name:
        listing["categoryName"] = str(saved_category_name)
    if saved_cid:
        listing["cid"] = str(saved_cid)
    if saved_desc is not None:
        listing["desc"] = str(saved_desc)

    # Re-evaluate validation
    photo_count = current_item["photoCount"]
    validation = check_listing_rules(listing, photo_count, {})
    blocking_findings = [f for f in validation.get("findings", []) if f.get("rule") != "taxonomy_unverified"]
    is_valid = len(blocking_findings) == 0

    # Evaluate workflow status transition
    # Required fields must exist and pass validation
    has_required = not _missing_required_fields(listing)
    all_confirmed = all(
        provenance.get(f, {}).get("sellerConfirmed") is True for f in ("title", "price")
    )
    
    # Block mutations on submitted/claiming items
    _assert_mutable(item_id, current_status, "edit")

    new_status = current_status
    approval_hash_update = []
    if current_status not in {"draft_submitted", "draft_result_available"}:
        if is_valid and has_required and all_confirmed:
            if current_status in {"needs_review", "grouped"}:
                new_status = "ready_for_approval"
        else:
            if current_status in {"ready_for_approval", "approved"}:
                new_status = "needs_review"

    # If item was approved and content changed, revoke approval and clear hash
    if current_status == "approved" and modified_fields:
        new_status = "needs_review"
        approval_hash_update = [None]  # sentinel: clear approval hashes

    now = _now_iso()
    with connect() as db:
        _execute_patch_item_update(
            db, item_id, seller_id, listing, provenance, validation,
            new_status, modified_fields, bool(approval_hash_update), now, current_item["updatedAt"],
        )

    return get_item(item_id, seller_id)


# ---------------------------------------------------------------------------
# Validation & Approval Gating
# ---------------------------------------------------------------------------

def _select_live_workflow_status(db: Any, item_id: str, seller_id: str, fallback: str) -> str:
    sql = (
        "SELECT workflow_status FROM inventory_items WHERE id = ? AND seller_id = ? FOR UPDATE"
        if bool(getattr(db, "postgres", False))
        else "SELECT workflow_status FROM inventory_items WHERE id = ? AND seller_id = ?"
    )
    row = db.execute(sql, (item_id, seller_id)).fetchone()
    return str(row["workflow_status"] or "") if row else fallback


def _persist_item_validation(
    db: Any,
    item_id: str,
    seller_id: str,
    validation: dict[str, Any],
    candidate_status: str,
    current_status: str,
    preserved_states: frozenset[str],
    now: str,
) -> str:
    live_status = current_status
    for _ in range(2):
        live_status = _select_live_workflow_status(db, item_id, seller_id, live_status)
        final_status = live_status if live_status in preserved_states else candidate_status
        cur = db.execute(
            """UPDATE inventory_items
               SET validation_json = ?, workflow_status = ?, updated_at = ?
               WHERE id = ? AND seller_id = ? AND workflow_status = ?""",
            (_json(validation), final_status, now, item_id, seller_id, live_status),
        )
        if getattr(cur, "rowcount", None) != 0:
            return final_status
    _require_rowcount(cur, item_id, "validate")
    return final_status


def validate_items(item_ids: list[str], seller_id: str) -> dict[str, Any]:
    """Run validation checks on selected items and update their validation states."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    results = []
    for item_id in item_ids:
        item = get_item(item_id, seller_id)
        listing = item["listing"]
        photo_count = item["photoCount"]
        # In production taxonomy validation is attempted
        taxonomy = validate_listing(listing, timeout=2.0)
        validation = check_listing_rules(listing, photo_count, taxonomy)

        has_required = not _missing_required_fields(listing)
        all_confirmed = all(
            item["provenance"].get(f, {}).get("sellerConfirmed") is True for f in ("title", "price")
        )

        preserved_states = _MUTATION_BLOCKED_STATES | frozenset({"draft_result_available"})
        current_status = item["workflowStatus"]
        new_status = current_status
        blocking = [f for f in validation.get("findings", []) if f.get("rule") != "taxonomy_unverified"]
        is_valid = len(blocking) == 0

        if current_status not in preserved_states:
            if is_valid and has_required and all_confirmed:
                new_status = "ready_for_approval"
            else:
                new_status = "needs_review"

        now = _now_iso()
        with connect() as db:
            new_status = _persist_item_validation(
                db, item_id, seller_id, validation, new_status, current_status, preserved_states, now
            )
        results.append({
            "itemId": item_id,
            "status": new_status,
            "passed": is_valid,
            "findings": validation["findings"],
        })
    return {"validatedCount": len(results), "results": results}


def approve_items(item_ids: list[str], seller_id: str) -> dict[str, Any]:
    """Approve selected valid items. Invalid items CANNOT be approved."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    approved = []
    rejected = []

    for item_id in item_ids:
        item = get_item(item_id, seller_id)
        _assert_mutable(item_id, item["workflowStatus"], "approve")
        listing = item["listing"]
        photos = item.get("photos") or []
        photo_count = item["photoCount"]
        validation = item["validation"]
        if not validation or "findings" not in validation:
            # Re-check in case it hasn't been validated yet
            validation = check_listing_rules(listing, photo_count, {})

        blocking = [f for f in validation.get("findings", []) if f.get("rule") != "taxonomy_unverified"]
        is_valid = len(blocking) == 0
        missing_fields = _missing_required_fields(listing)
        if not is_valid or missing_fields:
            reasons = []
            if missing_fields:
                reasons.append(f"Missing required field(s): {', '.join(missing_fields)}")
            if blocking:
                reasons.extend(str(f.get("message") or f.get("rule") or "") for f in blocking if f.get("message"))
            rejected.append({
                "itemId": item_id,
                "missingFields": missing_fields,
                "reason": "; ".join(reasons) or "Item failed validation rules or is missing required fields.",
                "findings": blocking,
            })
            continue

        content_hash = _content_hash(listing)
        canonical_hash = _canonical_content_hash(listing, photos)
        now = _now_iso()
        with connect() as db:
            live_row = db.execute(
                "SELECT workflow_status FROM inventory_items WHERE id = ? AND seller_id = ?",
                (item_id, seller_id),
            ).fetchone()
            if not live_row:
                raise KeyError(f"Item {item_id} not found.")
            live_status = str(live_row["workflow_status"] or "")
            _assert_mutable(item_id, live_status, "approve", db=db)
            cur = db.execute(
                """UPDATE inventory_items
                   SET workflow_status = 'approved', seller_confirmed = ?,
                       approval_content_hash = ?, approved_content_hash = ?,
                       approved_at = ?, approved_by = ?, updated_at = ?
                   WHERE id = ? AND seller_id = ? AND workflow_status = ?""",
                (True, canonical_hash, content_hash, now, seller_id, now, item_id, seller_id, live_status),
            )
            if getattr(cur, "rowcount", None) == 0:
                raise ValueError(
                    f"Cannot approve item {item_id}: it has an active or ambiguous eBay draft submission "
                    "(or was modified concurrently)."
                )
        approved.append(item_id)

    return {
        "approvedCount": len(approved),
        "approvedItemIds": approved,
        "rejectedCount": len(rejected),
        "rejected": rejected,
    }


# ---------------------------------------------------------------------------
# Prepopulation & Batch Analysis
# ---------------------------------------------------------------------------

def prepopulate_item_from_analysis(
    item_id: str, seller_id: str, analysis_result: dict[str, Any], preserve_seller_edits: bool = True,
    *, expected_job_id: str | None = None, attempts: int = 3,
) -> dict[str, Any]:
    """Run the unified Commerce Agent optimization pipeline and persist results.

    Pipeline:
      visual identification -> Commerce Agent enrichment -> market evidence retrieval ->
      demand & keyword scoring -> title optimization -> pricing strategy ->
      item-specific recommendations -> persisted provenance/confidence/evidence -> needs_review.

    Strictly preserves seller-confirmed fields on re-analysis and never fabricates
    market statistics or overwrites confirmed seller values.
    """
    item = get_item(item_id, seller_id, reconcile=False)
    if expected_job_id and item["analysisJobId"] != expected_job_id:
        return item
    listing = dict(item["listing"])
    provenance = dict(item["provenance"])
    ai_listing = (
        analysis_result.get("listing", {})
        if isinstance(analysis_result, dict) and "listing" in analysis_result
        else (analysis_result if isinstance(analysis_result, dict) else {})
    )

    with connect() as db:
        conf_row = db.execute(
            "SELECT seller_confirmed_json FROM inventory_items WHERE id = ? AND seller_id = ?",
            (item_id, seller_id),
        ).fetchone()
        seller_confirmed_map = _decode(conf_row["seller_confirmed_json"] if conf_row else "{}", {}) if conf_row else {}

    seller_edited_keys: set[str] = set()
    if preserve_seller_edits:
        seller_edited_keys = {
            k for k, p in provenance.items()
            if isinstance(p, dict) and (p.get("sellerConfirmed") is True or (p.get("source") == "seller_input" and p.get("sellerConfirmed") is not False))
        }
        for k, v in (seller_confirmed_map or {}).items():
            if v not in (None, "", False):
                seller_edited_keys.add(str(k))
        if listing.get("sellerEditedTitle") is True:
            seller_edited_keys.add("title")
        if listing.get("sellerEditedPrice") is True:
            seller_edited_keys.add("price")
        if "cat" in seller_edited_keys:
            seller_edited_keys.add("categoryName")
        if "cid" in seller_edited_keys or "condition" in seller_edited_keys:
            seller_edited_keys.update({"cid", "condition"})

    confirmed_snapshot = {k: listing.get(k) for k in seller_edited_keys if k in listing}

    optimized = run_commerce_agent_optimization(
        listing,
        raw_ai_listing=ai_listing,
        existing_provenance=provenance,
        seller_confirmed_fields=seller_edited_keys,
        fetch_live_market=True,
    )
    listing = optimized["listing"]
    provenance = optimized["provenance"]
    pricing_options = optimized["pricingOptions"]
    title_candidates = optimized["titleCandidates"]

    if preserve_seller_edits:
        for k, v in confirmed_snapshot.items():
            listing[k] = v
            if k in provenance and isinstance(provenance[k], dict):
                provenance[k]["sellerConfirmed"] = True
        _clear_confirmed_uncertainty(listing, provenance, seller_edited_keys)

    listing["analysisStatus"] = "complete"
    listing.pop("analysisError", None)
    if "desc" not in seller_edited_keys and ai_listing.get("desc") and not listing.get("desc"):
        listing["desc"] = ai_listing["desc"]
    _strip_not_visible_placeholders(
        listing,
        {k for k in _EDITABLE_ATTRIBUTE_BLANK_KEYS if k not in seller_edited_keys},
    )

    cover_target_id = ""
    if "coverPhoto" not in seller_edited_keys and item.get("photos"):
        photos_list = item["photos"]
        cand_id = str(listing.get("suggestedCoverPhotoId") or "").strip()
        if cand_id and any(p.get("id") == cand_id for p in photos_list):
            cover_target_id = cand_id
        else:
            raw_cidx = listing.get("suggestedCoverPhotoIndex")
            if raw_cidx is not None and str(raw_cidx).isdigit():
                cidx = int(raw_cidx)
                if 1 <= cidx <= len(photos_list):
                    cover_target_id = str(photos_list[cidx - 1].get("id") or "")
        if cover_target_id and cover_target_id != str(photos_list[0].get("id") or ""):
            reordered_urls = []
            reordered_photos = sorted(
                photos_list,
                key=lambda p: (0 if str(p.get("id") or "") == cover_target_id else 1, int(p.get("position") or 0)),
            )
            for p in reordered_photos:
                u = _photo_image_url(p)
                if u:
                    reordered_urls.append(u)
            if reordered_urls:
                listing["pic"] = " ".join(reordered_urls)
                listing["coverUrl"] = reordered_urls[0]
        else:
            cover_target_id = ""

    # Validate
    validation = check_listing_rules(listing, item["photoCount"], {})

    now = _now_iso()
    with connect() as db:
        updated = db.execute(
            """UPDATE inventory_items
               SET listing_json = ?, provenance_json = ?, validation_json = ?,
                   pricing_options_json = ?, title_candidates_json = ?,
                   workflow_status = 'needs_review', updated_at = ?
               WHERE id = ? AND seller_id = ? AND updated_at = ?""",
            (
                _json(listing),
                _json(provenance),
                _json(validation),
                _json(pricing_options),
                _json(title_candidates),
                now,
                item_id,
                seller_id,
                item["updatedAt"],
            ),
        )
        if getattr(updated, "rowcount", 0) != 0 and cover_target_id:
            ordered_ids = [cover_target_id, *[str(p["id"]) for p in item["photos"] if str(p["id"]) != cover_target_id]]
            _assign_photos_to_item(db, item["batchId"], seller_id, item_id, ordered_ids, cover_target_id, now)

    if updated.rowcount == 0:
        if attempts <= 1:
            raise ValueError("The item changed during analysis. Its latest edits are preserved.")
        return prepopulate_item_from_analysis(
            item_id, seller_id, analysis_result, preserve_seller_edits,
            expected_job_id=expected_job_id, attempts=attempts - 1,
        )
    return get_item(item_id, seller_id, reconcile=False)


_IDENTITY_CLUE_KEYS = frozenset({
    "title", "observedTitle", "brand", "size", "color", "itemType", "model", "material", "category",
})
_MARKET_CACHE_FIELDS = (
    "soldComparableSummary",
    "soldPricing",
    "activeListingEstimate",
    "pricingSearchKeywords",
    "marketEvidenceIdentity",
)


def _clear_cached_market_evidence(listing: dict[str, Any], clean_clues: dict[str, Any]) -> None:
    if not (clean_clues.keys() & _IDENTITY_CLUE_KEYS):
        return
    for key in _MARKET_CACHE_FIELDS:
        listing.pop(key, None)


def enrich_item_from_research_clues(
    item_id: str, seller_id: str, clues: dict[str, Any]
) -> dict[str, Any]:
    """Generate reviewable title and price suggestions from seller research via Commerce Agent.

    This does not create an analysis job or an eBay draft. Clues remain
    seller-provided and unconfirmed until the seller confirms the fields.
    """
    item = get_item(item_id, seller_id)
    listing = dict(item["listing"])
    provenance = dict(item["provenance"])
    clean = {
        str(key): str(value or "").strip()[:500]
        for key, value in (clues or {}).items()
        if str(value or "").strip()
    }
    if not clean:
        raise ValueError("Enter at least one research clue before generating suggestions.")
    listing["researchClues"] = clean
    field_map = {
        "observedTitle": "title", "brand": "brand", "model": "model",
        "itemType": "type", "size": "size", "color": "color",
        "material": "mat", "pattern": "pat", "theme": "theme",
        "condition": "cnote",
    }
    for clue_key, listing_key in field_map.items():
        value = clean.get(clue_key)
        if value:
            listing[listing_key] = value
            provenance[listing_key] = {
                "source": "seller_input",
                "confidence": "high",
                "evidence": "Seller-provided research clue; verify against the item.",
                "sellerConfirmed": False,
            }
    # A pasted category name is a search clue, not an eBay category ID. Keep
    # it for the editor and require a real taxonomy selection before approval.
    if clean.get("category"):
        listing["categoryQuery"] = clean["category"]
    specifics = dict(listing.get("itemSpecifics") or {})
    for clue_key, aspect_name in {
        "brand": "Brand", "size": "Size", "color": "Color",
        "itemType": "Type", "model": "Model", "material": "Material",
        "pattern": "Pattern", "theme": "Theme",
    }.items():
        if clean.get(clue_key):
            specifics[aspect_name] = clean[clue_key]
            provenance[aspect_name] = {
                "source": "seller_input",
                "confidence": "high",
                "evidence": "Seller-provided research clue; choose the matching eBay option and verify it.",
                "sellerConfirmed": False,
            }
    if specifics:
        listing["itemSpecifics"] = specifics

    comparable = clean.get("comparablePrice", "")
    price_match = re.search(r"\d+(?:[.,]\d{1,2})?", comparable)
    comparable_price = float(price_match.group(0).replace(",", "")) if price_match else None
    if comparable_price and comparable_price > 0:
        listing["aiEstimatedPrice"] = comparable_price
    _clear_cached_market_evidence(listing, clean)

    seller_confirmed = {
        k for k, p in provenance.items()
        if isinstance(p, dict) and p.get("sellerConfirmed") is True
    }
    optimized = run_commerce_agent_optimization(
        listing,
        raw_ai_listing=None,
        existing_provenance=provenance,
        seller_confirmed_fields=seller_confirmed,
        fetch_live_market=True,
    )
    listing = optimized["listing"]
    provenance = optimized["provenance"]
    pricing_options = optimized["pricingOptions"]
    title_candidates = optimized["titleCandidates"]

    if comparable_price and not str(listing.get("price") or "").strip():
        listing["price"] = f"{comparable_price:.2f}"
        provenance["price"] = {
            "source": "fallback_estimate",
            "legacySource": "ai_estimate",
            "confidence": "medium",
            "evidence": "Balanced suggestion generated from the seller-provided comparable clue; verify before approval.",
            "sellerConfirmed": False,
        }

    validation = check_listing_rules(listing, item["photoCount"], {})
    now = _now_iso()
    with connect() as db:
        db.execute(
            """UPDATE inventory_items SET listing_json=?, provenance_json=?, validation_json=?,
               pricing_options_json=?, title_candidates_json=?, workflow_status='needs_review', updated_at=?
               WHERE id=? AND seller_id=?""",
            (_json(listing), _json(provenance), _json(validation), _json(pricing_options), _json(title_candidates), now, item_id, seller_id),
        )
    return get_item(item_id, seller_id)


def fetch_workspace_analysis_images(photos: list[dict[str, Any]], item_id: str) -> list[dict[str, Any]]:
    def _fetch_photo(p: dict[str, Any]) -> dict[str, Any] | None:
        url = str(p.get("storageUrl") or p.get("previewUrl") or "").strip()
        try:
            local_bytes = read_local_dev_photo_bytes(url)
            if local_bytes is not None:
                data = local_bytes
            else:
                request = urllib.request.Request(url, headers={"User-Agent": "HHT-Commerce-Agent/1.0"})
                with urllib.request.urlopen(request, timeout=10) as response:
                    data = response.read(12 * 1024 * 1024 + 1)
            if len(data) > 12 * 1024 * 1024:
                raise ValueError("Photo exceeds the analysis size limit.")
            if data:
                return {
                    "data": data,
                    "mimeType": "image/jpeg",
                    "filename": str(p.get("originalFilename") or "photo.jpg"),
                    "photoId": str(p.get("id") or ""),
                    "position": int(p.get("position") or 0),
                    "isCover": bool(p.get("isCover")),
                }
        except Exception as exc:
            logger.warning("Workspace photo download failed for item %s: %s", item_id, type(exc).__name__)
            return None
        return None

    images: list[dict[str, Any]] = []
    if len(photos) > 1:
        with ThreadPoolExecutor(max_workers=min(5, len(photos))) as pool:
            for img in pool.map(_fetch_photo, photos):
                if img:
                    images.append(img)
    else:
        for p in photos:
            img = _fetch_photo(p)
            if img:
                images.append(img)

    if sum(len(img["data"]) for img in images) > 12 * 1024 * 1024:
        raise ValueError("Analysis photos exceed the 12 MB per-item limit.")
    return images


def queue_workspace_analysis(batch_id: str, seller_id: str, item_ids: list[str], *, retry_failed: bool = False) -> dict[str, Any]:
    """Claim the selected inventory items and persist their worker jobs in one transaction."""
    get_batch(batch_id, seller_id)
    job_ids = []
    now = _now_iso()
    with connect() as db:
        for item_id in sorted(set(item_ids)):
            item = db.execute(
                "SELECT workflow_status, listing_json, analysis_job_id FROM inventory_items "
                "WHERE id=? AND batch_id=? AND seller_id=? "
                "AND EXISTS (SELECT 1 FROM inventory_item_photos p WHERE p.item_id=inventory_items.id)",
                (item_id, batch_id, seller_id),
            ).fetchone()
            if not item:
                continue
            status = item["workflow_status"]
            listing = _decode(item["listing_json"], {})
            failed = status == "needs_review" and listing.get("analysisStatus") in {"failed", "timeout"}
            if not (failed if retry_failed else status == "grouped"):
                continue
            job_id = str(uuid.uuid4())
            claimed = db.execute(
                "UPDATE inventory_items SET workflow_status='analysis_queued', analysis_job_id=?, updated_at=? "
                "WHERE id=? AND seller_id=? AND workflow_status=? AND analysis_job_id=?",
                (job_id, now, item_id, seller_id, status, item["analysis_job_id"]),
            )
            if claimed.rowcount != 1:
                continue
            payload = {
                "workspaceItemId": item_id,
                "useWorkspacePhotos": True,
                "cacheNamespace": seller_id,
                "sellerDefaults": {"analysisHints": listing.get("researchClues", {})},
            }
            db.execute(
                "INSERT INTO commerce_jobs(id,kind,status,progress,result_json,error,created_at,updated_at,seller_id) "
                "VALUES(?,'listing_analysis','queued',0,?,'',?,?,?)",
                (job_id, _json(payload), now, now, seller_id),
            )
            job_ids.append(job_id)
    return {"queuedCount": len(job_ids), "jobIds": job_ids, "batchId": batch_id}


def start_workspace_analysis(
    batch_id: str, seller_id: str, item_ids: list[str] | None = None
) -> dict[str, Any]:
    """Create real vision jobs from the grouped item's hosted photos."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    items = list_batch_items(batch_id, seller_id)
    if item_ids:
        items = [it for it in items if it["id"] in item_ids]

    job_ids: list[str] = []
    for item in items:
        # Guarantee: only one persisted listing_analysis job per Workspace item.
        # If an active (queued/running) job already exists, reuse it without duplication.
        if item.get("analysisJobId"):
            with connect() as db:
                existing_job = db.execute(
                    "SELECT id, status FROM commerce_jobs WHERE id = ? AND seller_id = ? AND kind = 'listing_analysis'",
                    (item["analysisJobId"], seller_id),
                ).fetchone()
                if existing_job and existing_job["status"] in ("queued", "running"):
                    job_ids.append(str(existing_job["id"]))
                    continue

        photos = [
            p for p in (item.get("photos") or [])[:5]
            if _is_allowed_photo_fetch_url(str(p.get("storageUrl") or p.get("previewUrl") or ""))
        ]

        images = fetch_workspace_analysis_images(photos, item["id"])

        if not images:
            raise ValueError(f"No usable hosted photos are available for item {item['id'][:8]}.")

        with connect() as db:
            # Delete any prior listing_analysis jobs for this item to ensure strictly 1 persisted job
            if item.get("analysisJobId"):
                db.execute(
                    "DELETE FROM commerce_jobs WHERE id = ? AND seller_id = ? AND kind = 'listing_analysis'",
                    (item["analysisJobId"], seller_id),
                )
            db.execute(
                "DELETE FROM commerce_jobs WHERE kind = 'listing_analysis' AND seller_id = ? AND result_json LIKE ?",
                (seller_id, f'%"{item["id"]}"%'),
            )

        job = start_listing_analysis_job(
            images,
            seller_id,
            {
                "workspaceItemId": item["id"],
                "analysisHints": item.get("listing", {}).get("researchClues", {}),
            },
            run_in_web_thread=False,
        )
        job_ids.append(str(job["jobId"]))
        with connect() as db:
            db.execute(
                """UPDATE inventory_items
                   SET workflow_status = 'analysis_queued', analysis_job_id = ?, updated_at = ?
                   WHERE id = ? AND seller_id = ?""",
                (job["jobId"], _now_iso(), item["id"], seller_id),
            )
        if os.environ.get("ANALYSIS_DIRECT_MODE_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}:
            _submit_workspace_job(str(job["jobId"]))

    return {"queuedCount": len(job_ids), "jobIds": job_ids, "batchId": batch_id}


# ---------------------------------------------------------------------------
# Submission of Approved Drafts through Seller Hub Draft Feed
# ---------------------------------------------------------------------------

# Submission operation stages — used in inventory_submissions.submission_stage
# to classify exactly how far a submission progressed before any failure.
STAGE_VALIDATING   = "validating"    # pre-flight checks only, nothing sent
STAGE_TASK_CREATED = "task_created"  # POST /task succeeded; task ID persisted
STAGE_UPLOAD_SENT  = "upload_sent"   # file bytes sent; outcome uncertain
STAGE_UPLOAD_CONFIRMED = "upload_confirmed"  # 2xx from upload endpoint
STAGE_COMPLETED    = "completed"     # terminal task status confirmed by eBay

# States that must block a new submission attempt for a given item
_ACTIVE_SUBMISSION_STAGES = frozenset({
    STAGE_TASK_CREATED,
    STAGE_UPLOAD_SENT,
    STAGE_UPLOAD_CONFIRMED,
})


def _partial_submission_can_retry(row: Any, item_id: str, seller_id: str, db: Any) -> bool:
    """Allow retry after 'completed_with_errors' only if this item failed rather than succeeded."""
    result = _decode(row["result_json"], {})
    outcome = str(result.get("itemOutcome") or "")
    if outcome == "failed":
        return True
    if outcome == "completed":
        return False
    item_row = db.execute(
        "SELECT workflow_status FROM inventory_items WHERE id = ? AND seller_id = ?",
        (item_id, seller_id),
    ).fetchone()
    return bool(item_row and str(item_row["workflow_status"] or "") != "draft_result_available")


def _check_duplicate_submission(item_id: str, seller_id: str, db: Any) -> None:
    """Raise if there is already an active or ambiguous submission for this item."""
    row = db.execute(
        """SELECT id, submission_stage, status, result_json FROM inventory_submissions
           WHERE item_id = ? AND seller_id = ?
             AND status NOT IN ('failed', 'cancelled', 'completed')
           ORDER BY created_at DESC LIMIT 1""",
        (item_id, seller_id),
    ).fetchone()
    if not row:
        return
    status = str(row["status"] or "")
    if status == "completed_with_errors" and _partial_submission_can_retry(row, item_id, seller_id, db):
        return
    stage = str(row["submission_stage"] or "")
    if stage in _ACTIVE_SUBMISSION_STAGES or status in ("claiming", "submitted", "processing", "ambiguous", "completed_with_errors"):
        raise ValueError(
            f"Item {item_id} already has an active or ambiguous submission (stage={stage!r}, status={status!r}). "
            "Check the existing task status before retrying. "
            "If the task ID is unknown, use the reconcile endpoint to search eBay for recent tasks."
        )


def _assert_submission_authorized(item_ids: list[str], seller_id: str) -> None:
    """Enforce ownership, deployment flags, and verified OAuth scope proofs."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    if not item_ids:
        raise ValueError("No items selected for submission.")
    if os.environ.get("EBAY_DRAFTS_ENABLED", "false").strip().lower() not in {"1", "true", "yes", "on"}:
        raise ValueError("Seller Hub draft submissions are disabled pending controlled-pilot authorization.")
    from .commerce_agent import ebay_mutations_enabled

    if not ebay_mutations_enabled():
        raise ValueError("External eBay draft writes are disabled while EBAY_MUTATIONS_ENABLED is false.")
    scope_status = ebay_scope_status()
    if scope_status.get("grantedScopesStatus") != "verified":
        raise ValueError(
            "Seller Hub draft submission requires verified eBay OAuth scope proofs. "
            "Reauthorize eBay, then run the scope probe before submitting drafts."
        )


def _build_submission_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    import copy

    listing = dict(item["listing"])
    photo_urls = [_photo_image_url(p) for p in item.get("photos", []) if _photo_image_url(p)]
    if photo_urls:
        listing["pic"] = " ".join(photo_urls)
        listing["coverUrl"] = item.get("coverThumbnail") or photo_urls[0]
        listing["photos"] = item["photos"]
        listing["photoAssets"] = item["photos"]
        listing["photoCount"] = len(photo_urls)
    acknowledged = bool(item.get("sellerConfirmed")) or bool(listing.get("reviewAcknowledged"))
    listing["reviewAcknowledged"] = acknowledged
    return copy.deepcopy(listing)


def _build_ebay_data_needed(snapshot: dict[str, Any], metadata: dict[str, Any] | None) -> dict[str, Any]:
    pricing_needs: list[str] = []
    sold = snapshot.get("soldComparableSummary") if isinstance(snapshot.get("soldComparableSummary"), dict) else {}
    active = snapshot.get("activeListingEstimate") if isinstance(snapshot.get("activeListingEstimate"), dict) else {}
    if not sold or sold.get("status") != "ok":
        pricing_needs.append("Sold comparables (`SOLD_COMPS_API_URL` or Terapeak CSV)")
    if not active or int(active.get("sampleSize") or 0) <= 0:
        pricing_needs.append("Live eBay active comps (`EBAY_CLIENT_ID` + `EBAY_CLIENT_SECRET` Browse API)")

    category_needs: list[str] = []
    if not metadata or metadata.get("status") != "ok":
        category_needs.append("Live eBay leaf category verification and required item specifics (`EBAY_TAXONOMY_ENABLED=true` with eBay credentials)")
    return {
        "pricing": pricing_needs,
        "category": category_needs,
        "liveEbayConfigured": bool(metadata and metadata.get("status") == "ok") and not pricing_needs,
    }


def preview_workspace_draft(item_id: str, seller_id: str) -> dict[str, Any]:
    from .ebay_drafts import missing_draft_config
    from .seller_hub_draft_template import preview_seller_hub_draft

    item = get_item(item_id, seller_id)
    snapshot = _build_submission_snapshot(item)
    metadata = _fetch_export_category_metadata([item]).get(str(snapshot.get("cat") or ""))
    result = preview_seller_hub_draft(snapshot, metadata)
    if not str(snapshot.get("desc") or "").strip():
        result["issues"].append({"field": "Description", "message": "Add a listing description."})
    if not snapshot.get("cid"):
        result["issues"].append({"field": "Condition ID", "message": "Choose the item condition."})
    if str(snapshot.get("cid") or "") in {"3000", "4000", "5000", "6000"} and not str(snapshot.get("cnote") or "").strip():
        result["issues"].append({"field": "Condition description", "message": "Describe the condition of the used item."})
    result["missingPolicies"] = missing_draft_config()
    result["taxonomyAvailable"] = bool(metadata)
    result["photos"] = item.get("photos", [])
    result["suggestedCoverPhotoId"] = str(snapshot.get("suggestedCoverPhotoId") or "")
    result["suggestedCoverPhotoIndex"] = snapshot.get("suggestedCoverPhotoIndex")
    result["suggestedCoverReason"] = str(snapshot.get("suggestedCoverReason") or "")
    result["coverConfirmedBySeller"] = bool((item.get("provenance") or {}).get("coverPhoto", {}).get("sellerConfirmed"))
    result["ebayDataNeeded"] = _build_ebay_data_needed(snapshot, metadata)
    return result


def _prepare_submission_item(
    item: dict[str, Any], seller_id: str, db: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    item_id = item["id"]
    _check_duplicate_submission(item_id, seller_id, db)
    if item["workflowStatus"] in _MUTATION_BLOCKED_STATES:
        raise ValueError(
            f"Item {item_id} already has an active or ambiguous draft submission "
            f"(status={item['workflowStatus']!r}) and cannot be submitted again."
        )
    if item["workflowStatus"] != "approved":
        raise ValueError(
            f"Item {item_id} is in status '{item['workflowStatus']}' and cannot be submitted. "
            "Only explicitly approved items can reach the Seller Hub draft feed."
        )
    stored_hash = _get_approved_content_hash(item_id, seller_id, db)
    current_hash = _content_hash(item["listing"])
    canonical_hash = _canonical_content_hash(item["listing"], item.get("photos") or [])
    approval_hash = str(item.get("approvalContentHash") or "")
    hash_mismatch = (stored_hash and stored_hash != current_hash)
    if not approval_hash or approval_hash != canonical_hash or hash_mismatch:
        raise ValueError(
            f"Item {item_id} content has changed since it was approved "
            f"(approved hash {(approval_hash or stored_hash)[:12]}…). "
            "Re-approve the item after reviewing the changes."
        )
    return item, _build_submission_snapshot(item)


def _acquire_item_claim(
    item: dict[str, Any], listing_snapshot: dict[str, Any], seller_id: str, now: str, db: Any
) -> str:
    _check_duplicate_submission(item["id"], seller_id, db)
    sub_id = str(uuid.uuid4())
    checked_hash = str(item.get("approvalContentHash") or "")
    seed_hash = checked_hash or _content_hash(item["listing"])
    idempotency_key = hashlib.sha256(f"{seller_id}:{item['id']}:{seed_hash}".encode("utf-8")).hexdigest()
    cur = db.execute(
        """UPDATE inventory_items
           SET workflow_status = 'claiming', updated_at = ?
           WHERE id = ? AND workflow_status = 'approved' AND seller_id = ?
             AND approval_content_hash = ?""",
        (now, item["id"], seller_id, checked_hash),
    )
    rowcount = getattr(cur, "rowcount", None)
    if rowcount is not None and rowcount == 0:
        raise ValueError(
            f"Item {item['id']} already has an active or ambiguous draft submission "
            "(or its approved content changed concurrently). Check existing status before retrying."
        )
    try:
        db.execute(
            """INSERT INTO inventory_submissions(
                id, item_id, seller_id, batch_id, feed_task_id,
                status, submission_stage, idempotency_key, listing_snapshot, result_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'claiming', ?, ?, ?, ?, ?, ?)""",
            (
                sub_id,
                item["id"],
                seller_id,
                item["batchId"],
                f"pending:{idempotency_key[:48]}",
                STAGE_VALIDATING,
                idempotency_key,
                _json(listing_snapshot),
                _json({"snapshot": listing_snapshot, "stage": STAGE_VALIDATING, "idempotencyKey": idempotency_key}),
                now,
                now,
            ),
        )
    except Exception as exc:
        msg_low = str(exc).lower()
        if any(tok in msg_low for tok in ("unique", "duplicate", "constraint", "integrity")):
            raise ValueError(
                f"Item {item['id']} already has an active or ambiguous draft submission. "
                "Reconcile its existing task before retrying."
            ) from exc
        raise
    return sub_id


def _update_submissions_stage(
    items_to_submit: list[tuple[dict[str, Any], dict[str, Any]]],
    sub_ids_by_item: dict[str, str],
    task_id: str,
    stage: str,
    status: str | None = None,
) -> None:
    now_ts = _now_iso()
    with connect() as db:
        for item, _ in items_to_submit:
            sub_id = sub_ids_by_item.get(item["id"])
            if not sub_id:
                continue
            if stage == STAGE_TASK_CREATED:
                db.execute(
                    """UPDATE inventory_submissions
                       SET feed_task_id = ?, submission_stage = ?, status = 'submitted', updated_at = ?
                       WHERE id = ?""",
                    (task_id, stage, now_ts, sub_id),
                )
            elif status is not None:
                db.execute(
                    """UPDATE inventory_submissions
                       SET submission_stage = ?, status = ?, updated_at = ?
                       WHERE id = ?""",
                    (stage, status, now_ts, sub_id),
                )
            else:
                db.execute(
                    """UPDATE inventory_submissions
                       SET submission_stage = ?, updated_at = ?
                       WHERE id = ?""",
                    (stage, now_ts, sub_id),
                )


def _classify_feed_error(exc: EbayFeedError) -> tuple[str, str, str]:
    fail_op = exc.operation or "unknown"
    is_ambiguous = fail_op in ("upload_file", "get_task") or bool(getattr(exc, "task_id", None))
    sub_status = "ambiguous" if is_ambiguous else "failed"
    item_status = "ambiguous_submission" if is_ambiguous else "draft_failed"
    if fail_op == "upload_file":
        stage = STAGE_UPLOAD_SENT
    elif fail_op == "get_task":
        stage = STAGE_UPLOAD_CONFIRMED
    else:
        stage = STAGE_VALIDATING
    return sub_status, item_status, stage


def _mark_submissions_outcome(
    items_to_submit: list[tuple[dict[str, Any], dict[str, Any]]],
    sub_ids_by_item: dict[str, str],
    seller_id: str,
    sub_status: str,
    item_status: str,
    result_payload: dict[str, Any],
    stage: str | None = None,
) -> None:
    err_now = _now_iso()
    encoded_result = _json(result_payload)
    with connect() as db:
        for item, _ in items_to_submit:
            sub_id = sub_ids_by_item.get(item["id"], "")
            if sub_id and stage is not None:
                db.execute(
                    """UPDATE inventory_submissions
                       SET status = ?, submission_stage = ?, result_json = ?, updated_at = ?
                       WHERE id = ?""",
                    (sub_status, stage, encoded_result, err_now, sub_id),
                )
            elif sub_id:
                db.execute(
                    """UPDATE inventory_submissions
                       SET status = ?, result_json = ?, updated_at = ?
                       WHERE id = ?""",
                    (sub_status, encoded_result, err_now, sub_id),
                )
            db.execute(
                """UPDATE inventory_items
                   SET workflow_status = ?, updated_at = ?
                   WHERE id = ? AND seller_id = ? AND workflow_status = 'claiming'""",
                (item_status, err_now, item["id"], seller_id),
            )


def _finalize_confirmed_submissions(
    items_to_submit: list[tuple[dict[str, Any], dict[str, Any]]],
    sub_ids_by_item: dict[str, str],
    seller_id: str,
    feed_task_id: str,
    feed_result: dict[str, Any],
) -> list[str]:
    now2 = _now_iso()
    submissions: list[str] = []
    encoded_result = _json(feed_result)
    with connect() as db:
        for item, _ in items_to_submit:
            sub_id = sub_ids_by_item.get(item["id"], "")
            db.execute(
                """UPDATE inventory_submissions
                   SET feed_task_id = ?, status = 'submitted', submission_stage = ?,
                       result_json = ?, updated_at = ?
                   WHERE id = ?""",
                (feed_task_id, STAGE_UPLOAD_CONFIRMED, encoded_result, now2, sub_id),
            )
            db.execute(
                """UPDATE inventory_items
                   SET workflow_status = 'draft_submitted', updated_at = ?
                   WHERE id = ? AND seller_id = ? AND workflow_status = 'claiming'""",
                (now2, item["id"], seller_id),
            )
            submissions.append(sub_id)
    return submissions


def submit_approved_drafts(
    item_ids: list[str], seller_id: str
) -> dict[str, Any]:
    """Submit only explicitly approved items through the centralized Seller Hub draft-feed service."""
    _assert_submission_authorized(item_ids, seller_id)
    now = _now_iso()
    prefetched_items = [get_item(item_id, seller_id) for item_id in item_ids]
    items_to_submit: list[tuple[dict[str, Any], dict[str, Any]]] = []
    sub_ids_by_item: dict[str, str] = {}

    with connect() as db:
        for item in prefetched_items:
            items_to_submit.append(_prepare_submission_item(item, seller_id, db))
        for item, listing_snapshot in items_to_submit:
            sub_ids_by_item[item["id"]] = _acquire_item_claim(item, listing_snapshot, seller_id, now, db)

    listings = [listing for _, listing in items_to_submit]
    try:
        feed_result = upload_seller_hub_draft_csv(
            listings,
            on_task_created=lambda tid: _update_submissions_stage(items_to_submit, sub_ids_by_item, tid, STAGE_TASK_CREATED),
            on_upload_sent=lambda tid: _update_submissions_stage(items_to_submit, sub_ids_by_item, tid, STAGE_UPLOAD_SENT),
            on_upload_confirmed=lambda tid: _update_submissions_stage(items_to_submit, sub_ids_by_item, tid, STAGE_UPLOAD_CONFIRMED, status="submitted"),
        )
    except EbayFeedError as exc:
        sub_status, item_status, persist_stage = _classify_feed_error(exc)
        payload = {"error": exc.safe_message, "operation": exc.operation, "status": sub_status}
        _mark_submissions_outcome(items_to_submit, sub_ids_by_item, seller_id, sub_status, item_status, payload, stage=persist_stage)
        raise
    except Exception as exc:
        payload = {"status": "ambiguous", "message": f"Submission outcome could not be confirmed: {type(exc).__name__}"}
        _mark_submissions_outcome(items_to_submit, sub_ids_by_item, seller_id, "ambiguous", "ambiguous_submission", payload)
        raise

    feed_task_id = str(feed_result.get("taskId") or "")
    if not feed_task_id:
        payload = {"status": "ambiguous", "message": "eBay Feed API did not return a task ID."}
        _mark_submissions_outcome(items_to_submit, sub_ids_by_item, seller_id, "ambiguous", "ambiguous_submission", payload)
        raise EbayFeedError(502, "malformed_json", "eBay Feed API did not return a task ID.", operation="create_task")

    submissions = _finalize_confirmed_submissions(items_to_submit, sub_ids_by_item, seller_id, feed_task_id, feed_result)
    return {
        "feedTaskId": feed_task_id,
        "taskId": feed_task_id,
        "submittedCount": len(items_to_submit),
        "itemCount": len(items_to_submit),
        "status": "submitted",
        "submissions": submissions,
        "feedResult": feed_result,
        "submissionStage": STAGE_UPLOAD_CONFIRMED,
        "uploadStatus": str(feed_result.get("uploadStatus") or "accepted"),
    }


def _get_approved_content_hash(item_id: str, seller_id: str, db: Any) -> str:
    """Return the approved_content_hash for an item, or empty string if column missing."""
    try:
        row = db.execute(
            "SELECT approved_content_hash FROM inventory_items WHERE id = ? AND seller_id = ?",
            (item_id, seller_id),
        ).fetchone()
        if row:
            return str(row["approved_content_hash"] or "")
    except Exception:
        pass
    return ""


def _effective_submission_sku(row: Any, item_id: str, db: Any) -> str:
    snapshot = _decode(row["listing_snapshot"], {}) if row and "listing_snapshot" in row.keys() else {}
    if not snapshot:
        item_rec = db.execute("SELECT id, listing_json FROM inventory_items WHERE id = ?", (item_id,)).fetchone()
        snapshot = _decode(item_rec["listing_json"], {}) if item_rec else {}
    if not snapshot:
        return ""
    return _draft_sku(snapshot, normalize_listing(snapshot))


def _has_unlabeled_partial_errors(row_errors: list[dict[str, Any]], failure_count: int, error_count: int) -> bool:
    if not row_errors:
        return failure_count > 0 or error_count > 0
    return any(not str(err.get("customLabel") or "").strip() for err in row_errors)


def _resolve_partial_task_outcome(
    item_id: str,
    current_status: str,
    task_details: dict[str, Any],
    db: Any,
    row: Any = None,
) -> tuple[str, str, str | None, dict[str, Any]]:
    upload_summary = task_details.get("uploadSummary") or {}
    result_details = task_details.get("resultDetails") or {}
    failure_count = int(upload_summary.get("failureCount") or 0)
    row_errors = result_details.get("errors") or []
    error_count = int(result_details.get("errorCount") or len(row_errors))
    enriched = dict(task_details)

    sku = _effective_submission_sku(row, item_id, db)
    matched_failure = bool(sku) and any(str(err.get("customLabel") or "").strip() == sku for err in row_errors)
    if matched_failure:
        enriched["itemOutcome"] = "failed"
        return "completed_with_errors", "draft_failed", STAGE_COMPLETED, enriched

    if not sku or _has_unlabeled_partial_errors(row_errors, failure_count, error_count):
        # Unmatched or missing error-row labels cannot prove per-item success; keep unresolved.
        enriched["itemOutcome"] = "unresolved"
        next_sub = "ambiguous" if current_status == "ambiguous" else "processing"
        next_item = "ambiguous_submission" if current_status == "ambiguous" else "draft_submitted"
        return next_sub, next_item, None, enriched

    enriched["itemOutcome"] = "completed"
    return "completed_with_errors", "draft_result_available", STAGE_COMPLETED, enriched


def _resolve_completed_task_outcomes(
    item_id: str,
    current_status: str,
    task_details: dict[str, Any],
    db: Any,
    row: Any = None,
) -> tuple[str, str, str | None, dict[str, Any]]:
    upload_summary = task_details.get("uploadSummary") or {}
    result_details = task_details.get("resultDetails") or {}
    failure_count = int(upload_summary.get("failureCount") or 0)
    success_count = int(upload_summary.get("successCount") or 0)
    error_count = int(result_details.get("errorCount") or len(result_details.get("errors") or []))
    enriched = dict(task_details)

    if failure_count == 0 and error_count == 0:
        enriched["itemOutcome"] = "completed"
        return "completed", "draft_result_available", STAGE_COMPLETED, enriched
    if success_count > 0:
        return _resolve_partial_task_outcome(item_id, current_status, enriched, db, row=row)
    enriched["itemOutcome"] = "failed"
    return "failed", "draft_failed", STAGE_COMPLETED, enriched


def _resolve_feed_task_outcomes(
    item_id: str, current_status: str, task_details: dict[str, Any], db: Any, row: Any = None
) -> tuple[str, str, str | None, dict[str, Any]]:
    task_status = str(task_details.get("status") or "").upper()
    enriched = dict(task_details)

    if task_status in {"QUEUED", "IN_PROCESS", "COMPILING"}:
        return "processing", "draft_submitted", None, enriched
    if task_status in {"COMPLETED", "SUCCESS"}:
        return _resolve_completed_task_outcomes(item_id, current_status, enriched, db, row=row)
    if task_status in {"FAILED", "COMPLETED_WITH_ERROR", "ERROR"}:
        enriched["itemOutcome"] = "failed"
        return "failed", "draft_failed", STAGE_COMPLETED, enriched
    return current_status, ("ambiguous_submission" if current_status == "ambiguous" else "draft_submitted"), None, enriched


def _refresh_submission_row(row: Any, item_id: str, db: Any) -> dict[str, Any] | None:
    feed_task_id = str(row["feed_task_id"] or "")
    current_status = str(row["status"] or "")
    if not feed_task_id or feed_task_id.startswith("pending:"):
        return None
    try:
        task_details = get_feed_task_details(feed_task_id)
    except Exception as exc:
        logger.warning("Failed to refresh feed task %s: %s", feed_task_id, exc)
        return None

    new_sub_status, new_item_status, new_stage, enriched = _resolve_feed_task_outcomes(
        item_id, current_status, task_details, db, row=row
    )
    now = _now_iso()
    if new_stage is not None:
        db.execute(
            """UPDATE inventory_submissions
               SET status = ?, submission_stage = ?, result_json = ?, updated_at = ?
               WHERE id = ?""",
            (new_sub_status, new_stage, _json(enriched), now, row["id"]),
        )
    else:
        db.execute(
            """UPDATE inventory_submissions
               SET status = ?, result_json = ?, updated_at = ?
               WHERE id = ?""",
            (new_sub_status, _json(enriched), now, row["id"]),
        )
    db.execute(
        """UPDATE inventory_items
           SET workflow_status = ?, updated_at = ?
           WHERE id = ?""",
        (new_item_status, now, item_id),
    )
    return {
        "submissionId": str(row["id"]),
        "feedTaskId": feed_task_id,
        "status": new_sub_status,
        "itemWorkflowStatus": new_item_status,
        "details": enriched,
    }


def get_item_submission_status(item_id: str, seller_id: str) -> dict[str, Any]:
    """Retrieve and refresh per-item submission results from eBay feed task."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    with connect() as db:
        row = db.execute(
            """SELECT * FROM inventory_submissions
               WHERE item_id = ? AND seller_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (item_id, seller_id),
        ).fetchone()
        if not row:
            return {"status": "none", "message": "No submission attempt recorded for this item."}
        current_status = str(row["status"])
        if current_status in {"submitted", "processing", "ambiguous"}:
            refreshed = _refresh_submission_row(row, item_id, db)
            if refreshed is not None:
                return refreshed
        return {
            "submissionId": str(row["id"]),
            "feedTaskId": str(row["feed_task_id"]),
            "status": current_status,
            "details": _decode(row["result_json"], {}),
        }


def _apply_manual_reconciliation(
    row: Any, item_id: str, seller_id: str, mode: str, effective_task: str, now: str, db: Any
) -> dict[str, Any]:
    target_sub = "cancelled" if mode == "cancelled" else ("completed" if mode == "confirm_succeeded" else "failed")
    target_item = "draft_result_available" if mode == "confirm_succeeded" else "draft_failed"
    prior_result = _decode(row["result_json"], {})
    prior_result["reconciledResolution"] = mode
    prior_result["itemOutcome"] = "completed" if mode == "confirm_succeeded" else "failed"
    db.execute(
        """UPDATE inventory_submissions
           SET status = ?, submission_stage = ?, result_json = ?, updated_at = ?
           WHERE id = ?""",
        (target_sub, STAGE_COMPLETED, _json(prior_result), now, row["id"]),
    )
    db.execute(
        "UPDATE inventory_items SET workflow_status = ?, updated_at = ? WHERE id = ? AND seller_id = ?",
        (target_item, now, item_id, seller_id),
    )
    return {
        "submissionId": str(row["id"]),
        "feedTaskId": effective_task,
        "status": target_sub,
        "itemWorkflowStatus": target_item,
        "reconciled": True,
        "details": prior_result,
    }


def _verify_reconcile_task_override(
    row: Any, seller_id: str, task_override: str, db: Any
) -> str:
    existing_task = str(row["feed_task_id"] or "")
    if not task_override:
        return existing_task
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", task_override):
        raise ValueError("Valid eBay feed task ID is required.")
    if existing_task and not existing_task.startswith("pending:") and task_override != existing_task:
        raise ValueError("Cannot replace an already-recorded eBay feed task ID.")
    owners = db.execute(
        "SELECT seller_id FROM inventory_submissions WHERE feed_task_id = ?",
        (task_override,),
    ).fetchall()
    if any(str(owner["seller_id"]) != str(seller_id) for owner in owners):
        raise PermissionError("You do not have access to this feed task.")
    if not owners:
        raise PermissionError("Feed task ID is not associated with your seller account.")
    return task_override


def reconcile_item_submission(
    item_id: str,
    seller_id: str,
    resolution: str = "poll",
    feed_task_id: str = "",
) -> dict[str, Any]:
    """Deliberately reconcile an ambiguous or in-flight draft submission for a seller item."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    mode = str(resolution or "poll").strip().lower()
    if mode not in {"poll", "confirm_failed", "cancelled", "confirm_succeeded"}:
        raise ValueError("Unsupported reconciliation resolution.")
    init_db()
    task_override = str(feed_task_id or "").strip()
    now = _now_iso()
    with connect() as db:
        row = db.execute(
            """SELECT * FROM inventory_submissions
               WHERE item_id = ? AND seller_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (item_id, seller_id),
        ).fetchone()
        if not row:
            raise KeyError(f"No submission attempt found for item {item_id}.")
        effective_task = _verify_reconcile_task_override(row, seller_id, task_override, db)
        if task_override and effective_task != str(row["feed_task_id"] or ""):
            db.execute(
                "UPDATE inventory_submissions SET feed_task_id = ?, updated_at = ? WHERE id = ?",
                (effective_task, now, row["id"]),
            )
        if mode != "poll":
            return _apply_manual_reconciliation(row, item_id, seller_id, mode, effective_task, now, db)
        if not effective_task or effective_task.startswith("pending:"):
            raise ValueError(
                "Submission has no persisted eBay feed task ID to poll. Supply a task ID or resolve manually."
            )

    refreshed = get_item_submission_status(item_id, seller_id)
    refreshed["reconciled"] = refreshed.get("status") not in {"submitted", "processing", "ambiguous"}
    return refreshed


def _prepare_export_item(item: dict[str, Any]) -> dict[str, Any]:
    expected_hash = _canonical_content_hash(item["listing"], item.get("photos") or [])
    if not item.get("approvalContentHash") or item["approvalContentHash"] != expected_hash:
        raise ValueError(
            f"Item {item['id']} changed after approval and must be validated and approved again before export."
        )
    listing = dict(item["listing"])
    photo_urls = [_photo_image_url(photo) for photo in item.get("photos", []) if _photo_image_url(photo)]
    if not photo_urls:
        raise ValueError(f"Item {item['id']} has no usable persisted photo URLs.")
    listing["pic"] = " ".join(photo_urls)
    listing["coverUrl"] = item.get("coverThumbnail") or photo_urls[0]
    listing["photos"] = item.get("photos") or []
    listing["photoAssets"] = item.get("photos") or []
    listing["photoCount"] = len(photo_urls)
    listing["reviewAcknowledged"] = True
    return {**item, "listing": listing, "sellerConfirmed": True}


def _fetch_export_category_metadata(export_items: list[dict[str, Any]]) -> dict[str, Any]:
    from .ebay_taxonomy import category_aspects

    category_metadata_map: dict[str, Any] = {}
    for itm in export_items:
        cat_id = str(itm.get("listing", {}).get("cat") or itm.get("cat") or "").strip()
        if not cat_id or cat_id in category_metadata_map:
            continue
        try:
            meta = category_aspects(cat_id, timeout=2.0)
            if meta and meta.get("status") == "ok":
                category_metadata_map[cat_id] = meta
        except Exception:
            pass
    return category_metadata_map


def export_batch_seller_hub_draft_csv(
    batch_id: str,
    seller_id: str,
    item_ids: list[str] | None = None,
    template_text: str | None = None,
) -> str:
    """Export approved items from an inventory batch into official Seller Hub Create Drafts CSV format."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    items = list_batch_items(batch_id, seller_id)
    if item_ids:
        item_id_set = set(item_ids)
        items = [i for i in items if i["id"] in item_id_set]

    # Only explicit workflow approval may enter export. Field-level sellerConfirmed
    # values are not equivalent to human approval of the complete listing.
    approved_items = [i for i in items if i.get("workflowStatus") == "approved"]
    if not approved_items:
        raise ValueError("No approved items found to export. Review and approve items before exporting to Seller Hub Draft CSV.")

    export_items = [_prepare_export_item(item) for item in approved_items]
    validate_draft_photo_urls([item["listing"] for item in export_items])
    category_metadata_map = _fetch_export_category_metadata(export_items)

    from .seller_hub_draft_template import export_seller_hub_draft_csv
    return export_seller_hub_draft_csv(export_items, template_text=template_text, category_metadata_map=category_metadata_map)


# ---------------------------------------------------------------------------
# Phase 2 Capabilities: Signatures, Perceptual Hashing & Group Proposals
# ---------------------------------------------------------------------------

def _photo_stem(filename: str) -> str:
    stem = os.path.splitext(os.path.basename(str(filename or "photo")))[0].lower().replace("-", "_")
    for marker in ("_front", "_back", "_side", "_tag", "_detail", "_closeup", "_close_up"):
        stem = stem.split(marker, 1)[0]
    return stem.rstrip("_ ") or "photo"


def _perceptual_hash(data: bytes) -> tuple[str, int, int]:
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("L")
    width, height = image.size
    values = list(image.resize((8, 8)).tobytes())
    average = sum(values) / len(values) if values else 0
    return "".join("1" if value >= average else "0" for value in values), width, height


def _hamming(left: str, right: str) -> int:
    return sum(a != b for a, b in zip(left, right)) if left and right and len(left) == len(right) else 64


def _fetch_photo_bytes(photo: dict[str, Any]) -> tuple[bytes | None, str, str]:
    url = str(photo.get("storageUrl") or photo.get("previewUrl") or photo.get("ebay_url") or "").strip()
    local_bytes = read_local_dev_photo_bytes(url)
    if local_bytes is not None:
        return local_bytes, "ok", ""
    if not url.startswith("https://"):
        return None, "inaccessible", "Stored photo has no accessible HTTPS URL."
    try:
        response = requests.get(url, timeout=(5, 15))
        if response.status_code != 200 or not response.content:
            return None, "inaccessible", f"Stored photo returned HTTP {response.status_code}."
        return response.content, "ok", ""
    except requests.RequestException:
        return None, "inaccessible", "Stored photo could not be fetched."


def register_photos(batch_id: str, seller_id: str, photos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Register stored photo assets into a batch, respecting existing assets and calculating signatures."""
    if not isinstance(photos, list) or not photos:
        raise ValueError("Provide at least one photo asset.")
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    get_batch(batch_id, seller_id)
    now = _now_iso()
    created = []

    with connect() as db:
        pos_row = db.execute(
            "SELECT COALESCE(MAX(position), -1) AS max_pos FROM inventory_item_photos WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        start_pos = (int(pos_row["max_pos"]) if pos_row else -1) + 1

        for idx, raw in enumerate(photos):
            if not isinstance(raw, dict):
                continue
            asset_id = raw.get("photoAssetId") or raw.get("assetId") or raw.get("id") or None
            preview_url = str(raw.get("previewUrl") or raw.get("ebayUrl") or raw.get("url") or "")
            storage_url = str(raw.get("storageUrl") or raw.get("ebayUrl") or preview_url)
            filename = str(raw.get("filename") or raw.get("name") or f"photo_{start_pos + idx}.jpg")[:180]

            if asset_id:
                asset = db.execute("SELECT id, seller_id, ebay_url FROM photo_assets WHERE id = ?", (str(asset_id),)).fetchone()
                if not asset or str(asset["seller_id"]) != str(seller_id):
                    raise ValueError("Photo asset does not belong to this seller.")
                if not storage_url and asset["ebay_url"]:
                    storage_url = str(asset["ebay_url"])
                    preview_url = storage_url

            photo_id = str(uuid.uuid4())
            db.execute(
                """INSERT INTO inventory_item_photos(
                    id, batch_id, item_id, photo_asset_id, original_filename,
                    preview_url, storage_url, position, is_cover, created_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    photo_id,
                    batch_id,
                    str(asset_id) if asset_id else None,
                    filename,
                    preview_url,
                    storage_url,
                    start_pos + idx,
                    1 if (start_pos + idx) == 0 else 0,
                    now,
                ),
            )
            created.append({
                "id": photo_id,
                "batchId": batch_id,
                "photoAssetId": str(asset_id) if asset_id else None,
                "originalFilename": filename,
                "previewUrl": preview_url,
                "storageUrl": storage_url,
                "position": start_pos + idx,
                "isCover": (start_pos + idx) == 0,
            })
        db.execute("UPDATE inventory_batches SET updated_at = ? WHERE id = ? AND seller_id = ?", (now, batch_id, seller_id))

    return created


def _parse_allow_destructive_flag(payload: dict[str, Any]) -> bool:
    raw = payload["allowDestructive"] if "allowDestructive" in payload else payload.get("allow_destructive")
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    raise ValueError("allowDestructive must be a JSON boolean.")


def _claim_and_sync_donor_photos(
    db: Any,
    batch_id: str,
    seller_id: str,
    item_id: str,
    photo_ids: list[str],
    cover_photo_id: str | None,
    allow_destructive: bool,
    now: str,
) -> None:
    if not photo_ids:
        return
    placeholders = ",".join("?" for _ in photo_ids)
    donor_rows = db.execute(
        f"""SELECT DISTINCT p.item_id, i.workflow_status, i.seller_confirmed
           FROM inventory_item_photos p
           JOIN inventory_items i ON i.id = p.item_id AND i.seller_id = ?
           WHERE p.batch_id = ? AND p.id IN ({placeholders}) AND p.item_id IS NOT NULL""",
        (seller_id, batch_id, *photo_ids),
    ).fetchall()
    for row in donor_rows:
        _assert_mutable(str(row["item_id"]), str(row["workflow_status"] or ""), "take photos from", db=db)
    protected = [
        str(row["item_id"])
        for row in donor_rows
        if str(row["workflow_status"] or "") in {"approved", "ready_for_approval"} or bool(row["seller_confirmed"])
    ]
    if protected and not allow_destructive:
        raise ValueError("Selected photos belong to approved or seller-confirmed items; explicit confirmation (allow_destructive=True) is required.")
    _assign_photos_to_item(db, batch_id, seller_id, item_id, photo_ids, cover_photo_id, now)
    for row in donor_rows:
        donor_id = str(row["item_id"])
        if donor_id != item_id:
            _sync_item_photos_to_listing(db, donor_id, seller_id, now)
            _invalidate_approval(db, donor_id, seller_id, now)


def create_item(batch_id: str, seller_id: str, payload: dict[str, Any], actor: str = "") -> dict[str, Any]:
    """Create an inventory item from selected photo IDs with provenance and validation."""
    if not isinstance(payload, dict):
        raise ValueError("Item payload must be an object.")
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    get_batch(batch_id, seller_id)

    item_id = str(uuid.uuid4())
    now = _now_iso()
    listing = dict(payload.get("listing") or {})
    provenance = dict(payload.get("provenance") or {})
    confirmed = dict(payload.get("sellerConfirmed") or {})
    photo_ids = [str(v) for v in (payload.get("photoIds") or [])]
    cover_photo_id = payload.get("coverPhotoId") or (photo_ids[0] if photo_ids else None)

    for k in ("title", "cat", "price", "brand", "size"):
        if k not in provenance:
            provenance[k] = {"source": "missing", "confidence": "none", "evidence": "Unanalyzed", "sellerConfirmed": False}

    allow_destructive = _parse_allow_destructive_flag(payload)
    validation = check_listing_rules(listing, len(photo_ids), {})

    with connect() as db:
        db.execute(
            """INSERT INTO inventory_items(
                id, batch_id, seller_id, listing_json, provenance_json,
                workflow_status, validation_json, pricing_options_json,
                title_candidates_json, analysis_job_id, seller_confirmed,
                seller_confirmed_json, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, 'needs_review', ?, '{}', '{}', ?, ?, ?, ?, ?)""",
            (
                item_id,
                batch_id,
                seller_id,
                _json(listing),
                _json(provenance),
                _json(validation),
                str(payload.get("analysisJobId") or ""),
                bool(confirmed),
                _json(confirmed),
                now,
                now,
            ),
        )
        _claim_and_sync_donor_photos(
            db, batch_id, seller_id, item_id, photo_ids, cover_photo_id, allow_destructive, now
        )
        _sync_item_photos_to_listing(db, item_id, seller_id, now)
        db.execute("UPDATE inventory_batches SET updated_at = ? WHERE id = ? AND seller_id = ?", (now, batch_id, seller_id))

    return get_item(item_id, seller_id)


def _photo_image_url(photo: dict[str, Any]) -> str:
    """Extract authoritative image URL from a photo dict supporting both API camelCase and DB snake_case."""
    return str(
        photo.get("storageUrl")
        or photo.get("storage_url")
        or photo.get("previewUrl")
        or photo.get("preview_url")
        or photo.get("url")
        or ""
    ).strip()


def _sync_item_photos_to_listing(db: Any, item_id: str, seller_id: str, now: str) -> dict[str, Any]:
    """Synchronize an item's listing_json (pic, coverUrl, photoCount) and validation with inventory_item_photos."""
    photo_rows = db.execute(
        """SELECT * FROM inventory_item_photos
           WHERE item_id = ?
           ORDER BY position ASC, created_at ASC""",
        (item_id,),
    ).fetchall()

    urls = []
    cover_url = ""
    for p in photo_rows:
        u = str(p["storage_url"] or p["preview_url"] or "").strip()
        if u:
            urls.append(u)
            if bool(p["is_cover"]) and not cover_url:
                cover_url = u

    if not cover_url and urls:
        cover_url = urls[0]

    item_row = db.execute(
        "SELECT listing_json, provenance_json, workflow_status FROM inventory_items WHERE id = ? AND seller_id = ?",
        (item_id, seller_id),
    ).fetchone()
    if not item_row:
        return {}
    live_status = str(item_row["workflow_status"] or "")
    _assert_mutable(item_id, live_status, "modify photos on", db=db)

    listing = _decode(item_row["listing_json"], {})
    provenance = _decode(item_row["provenance_json"], {})

    listing["pic"] = " ".join(urls)
    listing["coverUrl"] = cover_url
    listing["photoCount"] = len(urls)

    validation = check_listing_rules(listing, len(urls), {})

    cur = db.execute(
        """UPDATE inventory_items
           SET listing_json = ?, validation_json = ?, updated_at = ?
           WHERE id = ? AND seller_id = ? AND workflow_status = ?""",
        (_json(listing), _json(validation), now, item_id, seller_id, live_status),
    )
    _require_rowcount(cur, item_id, "modify photos on")
    return listing


def _assign_photos_to_item(
    db: Any, batch_id: str, seller_id: str, item_id: str, photo_ids: list[str], cover_photo_id: str | None, now: str
) -> None:
    db.execute(
        "UPDATE inventory_item_photos SET item_id = NULL, is_cover = ? WHERE batch_id = ? AND item_id = ?",
        (False, batch_id, item_id),
    )
    for pos, pid in enumerate(dict.fromkeys(photo_ids)):
        photo = db.execute(
            "SELECT id FROM inventory_item_photos WHERE id = ? AND batch_id = ?",
            (pid, batch_id),
        ).fetchone()
        if not photo:
            raise ValueError(f"Photo {pid} does not belong to this batch.")
        is_cov = bool(str(pid) == str(cover_photo_id or (photo_ids[0] if pos == 0 else "")))
        db.execute(
            """UPDATE inventory_item_photos
               SET item_id = ?, position = ?, is_cover = ?
               WHERE id = ? AND batch_id = ?""",
            (item_id, pos, is_cov, pid, batch_id),
        )


def update_item_photos(
    item_id: str,
    seller_id: str,
    photo_ids: list[str],
    cover_photo_id: str | None = None,
    allow_destructive: bool = False,
) -> dict[str, Any]:
    """Reassign or reorder photos assigned to an item with donor synchronization and protection."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    if not photo_ids:
        raise ValueError("An inventory item must contain at least one photo. To remove all photos, delete the item group.")
    init_db()
    item = get_item(item_id, seller_id)
    status = item["workflowStatus"]
    _assert_mutable(item_id, status, "modify photos on")
    now = _now_iso()
    with connect() as db:
        live_target = db.execute(
            "SELECT workflow_status FROM inventory_items WHERE id = ? AND seller_id = ?",
            (item_id, seller_id),
        ).fetchone()
        if not live_target:
            raise KeyError(f"Item {item_id} not found.")
        _assert_mutable(item_id, str(live_target["workflow_status"] or ""), "modify photos on", db=db)
        placeholders = ",".join("?" for _ in photo_ids)
        donor_rows = db.execute(
            f"""SELECT DISTINCT p.item_id, i.workflow_status, i.seller_confirmed
               FROM inventory_item_photos p
               JOIN inventory_items i ON i.id = p.item_id AND i.seller_id = ?
               WHERE p.batch_id = ? AND p.id IN ({placeholders}) AND p.item_id IS NOT NULL AND p.item_id <> ?""",
            (seller_id, item["batchId"], *[str(p) for p in photo_ids], item_id),
        ).fetchall() if photo_ids else []

        for row in donor_rows:
            _assert_mutable(str(row["item_id"]), str(row["workflow_status"] or ""), "take photos from donor", db=db)

        protected_donors = [
            str(row["item_id"]) for row in donor_rows
            if str(row["workflow_status"] or "") in {"approved", "ready_for_approval"} or bool(row["seller_confirmed"])
        ]
        if protected_donors and not allow_destructive:
            raise ValueError("Selected photos belong to approved or seller-confirmed items; explicit confirmation (allow_destructive=True) is required.")

        _assign_photos_to_item(db, item["batchId"], seller_id, item_id, [str(p) for p in photo_ids], cover_photo_id, now)
        _sync_item_photos_to_listing(db, item_id, seller_id, now)
        _invalidate_approval(db, item_id, seller_id, now)

        if cover_photo_id:
            prov_row = db.execute(
                "SELECT provenance_json FROM inventory_items WHERE id = ? AND seller_id = ?",
                (item_id, seller_id),
            ).fetchone()
            if prov_row:
                next_prov = _decode(prov_row["provenance_json"], {})
                next_prov["coverPhoto"] = {
                    "source": "seller_input",
                    "confidence": "high",
                    "evidence": "Seller selected cover photo",
                    "sellerConfirmed": True,
                }
                db.execute(
                    "UPDATE inventory_items SET provenance_json = ? WHERE id = ? AND seller_id = ?",
                    (_json(next_prov), item_id, seller_id),
                )

        for row in donor_rows:
            donor_id = str(row["item_id"])
            _sync_item_photos_to_listing(db, donor_id, seller_id, now)
            _invalidate_approval(db, donor_id, seller_id, now)

        db.execute("UPDATE inventory_items SET updated_at = ? WHERE id = ? AND seller_id = ?", (now, item_id, seller_id))
    return get_item(item_id, seller_id)


def update_item(item_id: str, seller_id: str, fields: dict[str, Any], actor: str = "") -> dict[str, Any]:
    """Compatibility wrapper that calls patch_item while persisting seller_confirmed overrides."""
    if not isinstance(fields, dict):
        raise ValueError("Item fields must be an object.")
    with connect() as db:
        row = db.execute(
            "SELECT seller_confirmed_json, workflow_status FROM inventory_items WHERE id = ? AND seller_id = ?",
            (item_id, seller_id),
        ).fetchone()
        if not row:
            raise KeyError(f"Item {item_id} not found.")
        live_status = str(row["workflow_status"] or "")
        _assert_mutable(item_id, live_status, "edit", db=db)
        confirmed = _decode(row["seller_confirmed_json"], {})
        for k, v in fields.items():
            if k in ("title", "price", "cat", "brand", "size", "cnote", "quantity"):
                confirmed[k] = v
        cur = db.execute(
            "UPDATE inventory_items SET seller_confirmed_json = ? WHERE id = ? AND seller_id = ? AND workflow_status = ?",
            (_json(confirmed), item_id, seller_id, live_status),
        )
        if getattr(cur, "rowcount", None) == 0:
            raise ValueError(
                f"Cannot edit item {item_id}: it has an active or ambiguous eBay draft submission "
                "(or was modified concurrently)."
            )
    return patch_item(item_id, seller_id, fields)


def delete_item(item_id: str, seller_id: str, allow_destructive: bool = False) -> dict[str, Any]:
    """Delete an item from a batch while preserving all uploaded photos in the batch."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    with connect() as db:
        row = db.execute(
            "SELECT workflow_status, batch_id, seller_confirmed, seller_confirmed_json FROM inventory_items WHERE id = ? AND seller_id = ?",
            (item_id, seller_id),
        ).fetchone()
        if not row:
            raise KeyError(f"Item {item_id} not found.")

        status = str(row["workflow_status"] or "")
        batch_id = str(row["batch_id"])

        _assert_mutable(item_id, status, "delete", db=db)
        if status in ("analysis_queued", "analysis_running"):
            raise ValueError("Cannot delete an item while background AI analysis is running.")
        if status == "approved" and not allow_destructive:
            raise ValueError("Item is marked 'approved'. Explicit confirmation (allow_destructive=True) is required to delete an approved item.")

        has_confirmed = False
        if bool(row["seller_confirmed"]):
            has_confirmed = True
        c_dict = _decode(row["seller_confirmed_json"] if row else "{}", {})
        if any(bool(v) for v in c_dict.values()):
            has_confirmed = True

        if has_confirmed and not allow_destructive:
            raise ValueError("Item contains seller-confirmed fields. Explicit confirmation (allow_destructive=True) is required to delete it.")

        now = _now_iso()
        photo_rows = db.execute(
            "SELECT id FROM inventory_item_photos WHERE item_id = ? AND batch_id = ?",
            (item_id, batch_id),
        ).fetchall()
        cur = db.execute(
            "DELETE FROM inventory_items WHERE id = ? AND seller_id = ? AND workflow_status = ?",
            (item_id, seller_id, status),
        )
        if getattr(cur, "rowcount", None) == 0:
            raise ValueError(
                f"Cannot delete item {item_id}: it has an active or ambiguous eBay draft submission "
                "(or was modified concurrently)."
            )
        for pr in photo_rows:
            db.execute(
                "UPDATE inventory_item_photos SET item_id = NULL, is_cover = ? WHERE id = ? AND batch_id = ?",
                (False, pr["id"], batch_id),
            )
        db.execute("UPDATE inventory_batches SET updated_at = ? WHERE id = ? AND seller_id = ?", (now, batch_id, seller_id))

    return {"deleted": True, "itemId": item_id, "batchId": batch_id}


def merge_items(source_item_id: str, target_item_id: str, seller_id: str, allow_destructive: bool = False) -> dict[str, Any]:
    """Atomically merge source_item into target_item, transferring all photos and deleting source item."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    if not source_item_id or not target_item_id:
        raise ValueError("Both source and target item IDs are required.")
    if source_item_id == target_item_id:
        raise ValueError("Cannot merge an item into itself.")

    init_db()
    with connect() as db:
        s_row = db.execute(
            "SELECT workflow_status, batch_id, seller_confirmed, seller_confirmed_json FROM inventory_items WHERE id = ? AND seller_id = ?",
            (source_item_id, seller_id),
        ).fetchone()
        if not s_row:
            raise KeyError(f"Source item {source_item_id} not found.")

        t_row = db.execute(
            "SELECT workflow_status, batch_id, seller_confirmed, seller_confirmed_json FROM inventory_items WHERE id = ? AND seller_id = ?",
            (target_item_id, seller_id),
        ).fetchone()
        if not t_row:
            raise KeyError(f"Target item {target_item_id} not found.")

        if str(s_row["batch_id"]) != str(t_row["batch_id"]):
            raise ValueError("Cannot merge items from different batches.")

        s_status = str(s_row["workflow_status"] or "")
        t_status = str(t_row["workflow_status"] or "")

        _assert_mutable(source_item_id, s_status, "merge source", db=db)
        _assert_mutable(target_item_id, t_status, "merge target", db=db)
        if s_status in ("analysis_queued", "analysis_running") or t_status in ("analysis_queued", "analysis_running"):
            raise ValueError("Cannot merge items while background AI analysis is running.")

        source_has_confirmed = False
        if bool(s_row["seller_confirmed"]):
            source_has_confirmed = True
        c_dict = _decode(s_row["seller_confirmed_json"] if s_row else "{}", {})
        if any(bool(v) for v in c_dict.values()):
            source_has_confirmed = True

        if (s_status == "approved" or source_has_confirmed) and not allow_destructive:
            raise ValueError("Source item contains approved listing data or seller-confirmed fields. Explicit confirmation (allow_destructive=True) is required to merge and discard its listing.")

        batch_id = str(s_row["batch_id"])
        now = _now_iso()

        # Get target item's current max position
        pos_row = db.execute("SELECT COALESCE(MAX(position), -1) AS max_pos FROM inventory_item_photos WHERE item_id = ?", (target_item_id,)).fetchone()
        start_pos = (int(pos_row["max_pos"]) if pos_row else -1) + 1

        # Reassign all source photos to target
        source_photos = db.execute(
            "SELECT id FROM inventory_item_photos WHERE item_id = ? ORDER BY position ASC, created_at ASC",
            (source_item_id,),
        ).fetchall()

        for offset, sp in enumerate(source_photos):
            db.execute(
                "UPDATE inventory_item_photos SET item_id = ?, position = ?, is_cover = ? WHERE id = ?",
                (target_item_id, start_pos + offset, False, sp["id"]),
            )

        # Delete the emptied source item record atomically under checked status
        cur = db.execute(
            "DELETE FROM inventory_items WHERE id = ? AND seller_id = ? AND workflow_status = ?",
            (source_item_id, seller_id, s_status),
        )
        if getattr(cur, "rowcount", None) == 0:
            raise ValueError(
                f"Cannot merge source item {source_item_id}: it has an active or ambiguous eBay draft submission "
                "(or was modified concurrently)."
            )

        # Synchronize target item's listing_json (pic, coverUrl, photoCount, validation)
        _sync_item_photos_to_listing(db, target_item_id, seller_id, now)
        # Photo changes from merge invalidate any prior approval of the target
        _invalidate_approval(db, target_item_id, seller_id, now)

        # Update batch timestamp
        db.execute("UPDATE inventory_batches SET updated_at = ? WHERE id = ? AND seller_id = ?", (now, batch_id, seller_id))

    return get_item(target_item_id, seller_id)


def list_batch_photos(batch_id: str, seller_id: str) -> list[dict[str, Any]]:
    """List all photo assets registered to this batch with assignment metadata."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    get_batch(batch_id, seller_id)
    with connect() as db:
        rows = db.execute(
            """SELECT p.*, i.listing_json, i.workflow_status
               FROM inventory_item_photos p
               LEFT JOIN inventory_items i ON p.item_id = i.id
               WHERE p.batch_id = ?
               ORDER BY p.position ASC, p.created_at ASC""",
            (batch_id,),
        ).fetchall()
        result = []
        for r in rows:
            listing = _decode(r["listing_json"], {}) if r["listing_json"] else {}
            result.append({
                "id": str(r["id"]),
                "batchId": str(r["batch_id"]),
                "itemId": str(r["item_id"]) if r["item_id"] else None,
                "itemTitle": listing.get("title", ""),
                "itemWorkflowStatus": str(r["workflow_status"] or "") if r["workflow_status"] else None,
                "photoAssetId": str(r["photo_asset_id"]) if r["photo_asset_id"] else None,
                "originalFilename": str(r["original_filename"]),
                "previewUrl": str(r["preview_url"]),
                "storageUrl": str(r["storage_url"]),
                "position": int(r["position"] or 0),
                "isCover": bool(r["is_cover"]),
                "createdAt": str(r["created_at"]),
            })
        return result


def apply_analysis_result(
    item_id: str, seller_id: str, listing: dict[str, Any], provenance: dict[str, Any] | None = None, analysis_job_id: str = ""
) -> dict[str, Any]:
    """Apply analysis results while strictly preserving any seller-confirmed fields."""
    if not isinstance(listing, dict):
        raise ValueError("Analysis listing must be an object.")
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    item = get_item(item_id, seller_id)
    with connect() as db:
        row = db.execute("SELECT seller_confirmed_json FROM inventory_items WHERE id = ? AND seller_id = ?", (item_id, seller_id)).fetchone()
        confirmed = _decode(row["seller_confirmed_json"] if row else "{}", {}) if row else {}

    current_listing = dict(item["listing"])
    current_provenance = dict(item["provenance"])

    for k, v in listing.items():
        if k not in confirmed and not current_provenance.get(k, {}).get("sellerConfirmed"):
            current_listing[k] = v
            current_provenance[k] = (provenance or {}).get(k, {
                "source": "ai_estimate",
                "confidence": "medium",
                "evidence": "AI analysis",
                "sellerConfirmed": False,
            })

    photo_count = item["photoCount"]
    validation = check_listing_rules(current_listing, photo_count, {})
    now = _now_iso()

    with connect() as db:
        db.execute(
            """UPDATE inventory_items
               SET listing_json = ?, provenance_json = ?, validation_json = ?,
                   analysis_job_id = ?, workflow_status = 'needs_review', updated_at = ?
               WHERE id = ? AND seller_id = ?""",
            (_json(current_listing), _json(current_provenance), _json(validation), analysis_job_id, now, item_id, seller_id),
        )

    return get_item(item_id, seller_id)


def approve_item(item_id: str, seller_id: str, actor: str = "") -> dict[str, Any]:
    """Single item approval respecting required fields and validation."""
    res = approve_items([item_id], seller_id)
    if res["rejected"]:
        reason = res["rejected"][0].get("reason", "Validation failed")
        raise ValueError(f"Complete required fields before approval: {reason}")
    return get_item(item_id, seller_id)


def revoke_approval(item_id: str, seller_id: str, actor: str = "") -> dict[str, Any]:
    """Revoke item approval, reverting its status back to needs_review."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    item = get_item(item_id, seller_id)
    _assert_mutable(item_id, item["workflowStatus"], "revoke approval on")
    now = _now_iso()
    with connect() as db:
        live_row = db.execute(
            "SELECT workflow_status FROM inventory_items WHERE id = ? AND seller_id = ?",
            (item_id, seller_id),
        ).fetchone()
        if not live_row:
            raise KeyError(f"Item {item_id} not found.")
        live_status = str(live_row["workflow_status"] or "")
        _assert_mutable(item_id, live_status, "revoke approval on", db=db)
        cur = db.execute(
            """UPDATE inventory_items
               SET workflow_status = 'needs_review', seller_confirmed = ?,
                   approval_content_hash = '', approved_content_hash = NULL,
                   approved_at = NULL, approved_by = '', updated_at = ?
               WHERE id = ? AND seller_id = ? AND workflow_status = ?""",
            (False, now, item_id, seller_id, live_status),
        )
        if getattr(cur, "rowcount", None) == 0:
            raise ValueError(
                f"Cannot revoke approval on item {item_id}: it has an active or ambiguous eBay draft submission "
                "(or was modified concurrently)."
            )
    return get_item(item_id, seller_id)


def propose_photo_groups(batch_id: str, seller_id: str, max_photos: int = 120) -> dict[str, Any]:
    """Generate reviewable visual grouping suggestions and near-duplicate detection without mutating photo assignments."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    get_batch(batch_id, seller_id)
    now = _now_iso()

    with connect() as db:
        rows = db.execute(
            """SELECT p.*, a.checksum_sha256 AS asset_checksum
               FROM inventory_item_photos p
               LEFT JOIN photo_assets a ON a.id = p.photo_asset_id
               WHERE p.batch_id = ? AND p.item_id IS NULL
               ORDER BY p.position ASC, p.created_at ASC
               LIMIT ?""",
            (batch_id, max(1, min(int(max_photos), 500))),
        ).fetchall()

    signatures = []
    for r in rows:
        photo_dict = {
            "id": str(r["id"]),
            "storageUrl": str(r["storage_url"] or ""),
            "previewUrl": str(r["preview_url"] or ""),
            "filename": str(r["original_filename"] or ""),
            "asset_checksum": str(r["asset_checksum"] or "") if "asset_checksum" in r.keys() else "",
        }
        data, access_status, access_error = _fetch_photo_bytes(photo_dict)
        phash = ""
        width = height = None
        checksum = photo_dict["asset_checksum"]
        if data:
            checksum = hashlib.sha256(data).hexdigest()
            try:
                phash, width, height = _perceptual_hash(data)
            except Exception:
                access_status, access_error = "invalid", "Stored photo is not a readable image."
        signatures.append({
            "photoId": photo_dict["id"],
            "filename": photo_dict["filename"],
            "stem": _photo_stem(photo_dict["filename"]),
            "checksum": checksum,
            "phash": phash,
            "width": width,
            "height": height,
            "accessStatus": access_status,
            "accessError": access_error,
        })

    with connect() as db:
        for s in signatures:
            sig_id = str(uuid.uuid4())
            if db.postgres:
                db.execute(
                    """INSERT INTO inventory_photo_signatures(
                        id, photo_id, seller_id, exact_checksum, perceptual_hash, width, height, access_status, access_error, checked_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(photo_id) DO UPDATE SET
                        exact_checksum = EXCLUDED.exact_checksum,
                        perceptual_hash = EXCLUDED.perceptual_hash,
                        width = EXCLUDED.width,
                        height = EXCLUDED.height,
                        access_status = EXCLUDED.access_status,
                        access_error = EXCLUDED.access_error,
                        checked_at = EXCLUDED.checked_at""",
                    (sig_id, s["photoId"], seller_id, s["checksum"], s["phash"], s["width"], s["height"], s["accessStatus"], s["accessError"], now),
                )
            else:
                db.execute(
                    """INSERT OR REPLACE INTO inventory_photo_signatures(
                        id, photo_id, seller_id, exact_checksum, perceptual_hash, width, height, access_status, access_error, checked_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (sig_id, s["photoId"], seller_id, s["checksum"], s["phash"], s["width"], s["height"], s["accessStatus"], s["accessError"], now),
                )

    duplicates = []
    for idx, left in enumerate(signatures):
        for right in signatures[idx + 1:]:
            distance = _hamming(left["phash"], right["phash"])
            exact = bool(left["checksum"] and left["checksum"] == right["checksum"])
            if exact or (left["phash"] and right["phash"] and distance <= 4):
                duplicates.append({
                    "photoIds": [left["photoId"], right["photoId"]],
                    "reason": "exact_checksum" if exact else "near_duplicate",
                    "distance": distance,
                    "reviewRequired": True,
                })

    groups = []
    used = set()
    for idx, current in enumerate(signatures):
        if current["photoId"] in used:
            continue
        members = [current["photoId"]]
        confidences = []
        used.add(current["photoId"])
        for candidate in signatures[idx + 1:]:
            if candidate["photoId"] in used or current["accessStatus"] != "ok" or candidate["accessStatus"] != "ok":
                continue
            distance = _hamming(current["phash"], candidate["phash"])
            same_stem = current["stem"] == candidate["stem"] and current["stem"] != "photo"
            if same_stem or distance <= 18:
                members.append(candidate["photoId"])
                used.add(candidate["photoId"])
                confidences.append(0.95 if same_stem else max(0.55, 1 - distance / 64))
        groups.append({
            "photoIds": members,
            "confidence": round(sum(confidences) / len(confidences), 3) if confidences else 0.5,
            "reviewRequired": len(members) > 1 and (not confidences or min(confidences) < 0.8),
            "accessWarnings": [entry for entry in signatures if entry["photoId"] in members and entry["accessStatus"] != "ok"],
        })

    proposal = {
        "groups": groups,
        "signatures": signatures,
        "photoCount": len(signatures),
        "manualGroupsPreserved": True,
    }
    proposal_id = str(uuid.uuid4())

    with connect() as db:
        db.execute(
            "UPDATE inventory_group_proposals SET status = 'superseded' WHERE batch_id = ? AND seller_id = ? AND status = 'proposed'",
            (batch_id, seller_id),
        )
        db.execute(
            """INSERT INTO inventory_group_proposals(
                id, batch_id, seller_id, status, method, confidence, proposal_json, duplicate_candidates_json, created_at
            ) VALUES(?, ?, ?, 'proposed', 'visual_similarity', ?, ?, ?, ?)""",
            (
                proposal_id,
                batch_id,
                seller_id,
                min((g["confidence"] for g in groups), default=0),
                _json(proposal),
                _json(duplicates),
                now,
            ),
        )

    return {
        "proposalId": proposal_id,
        "status": "proposed",
        "method": "visual_similarity",
        "proposal": proposal,
        "duplicateCandidates": duplicates,
    }


def latest_group_proposal(batch_id: str, seller_id: str) -> dict[str, Any] | None:
    """Fetch the latest active group proposal for a batch."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    with connect() as db:
        row = db.execute(
            """SELECT * FROM inventory_group_proposals
               WHERE batch_id = ? AND seller_id = ? AND status = 'proposed'
               ORDER BY created_at DESC LIMIT 1""",
            (batch_id, seller_id),
        ).fetchone()
        if not row:
            return None
        return {
            "id": str(row["id"]),
            "batchId": str(row["batch_id"]),
            "status": str(row["status"]),
            "method": str(row["method"]),
            "confidence": float(row["confidence"] or 0),
            "proposal": _decode(row["proposal_json"], {}),
            "duplicateCandidates": _decode(row["duplicate_candidates_json"], []),
        }


def start_persisted_reanalysis(item_id: str, seller_id: str, seller_defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    """Re-analyze an item's stored photos via the standard listing analysis job pipeline."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    item = get_item(item_id, seller_id)
    if not item.get("photos"):
        raise ValueError("This item has no stored photos to re-analyze.")

    images = []
    inaccessible = []
    with connect() as db:
        for p in item["photos"]:
            asset = None
            if p.get("photoAssetId"):
                asset = db.execute(
                    "SELECT id, ebay_url, derivative_mime FROM photo_assets WHERE id = ? AND seller_id = ?",
                    (p["photoAssetId"], seller_id),
                ).fetchone()
            p_dict = {
                "storageUrl": str(asset["ebay_url"]) if asset and asset["ebay_url"] else str(p.get("storageUrl") or p.get("previewUrl") or ""),
            }
            data, status, reason = _fetch_photo_bytes(p_dict)
            if not data:
                inaccessible.append({"photoId": p.get("id"), "reason": reason or "Stored photo unreachable."})
                continue
            images.append({
                "data": data,
                "mimeType": str(asset["derivative_mime"]) if asset and asset["derivative_mime"] else "image/jpeg",
                "filename": str(p.get("originalFilename") or "photo.jpg"),
                "photoId": str(p.get("id") or ""),
                "position": int(p.get("position") or 0),
                "isCover": bool(p.get("isCover")),
            })

    if not images:
        raise ValueError("No stored photos are currently accessible for this item.")

    merged_defaults = dict(seller_defaults) if isinstance(seller_defaults, dict) else {}
    merged_defaults.setdefault("workspaceItemId", item_id)
    clues = (item.get("listing") or {}).get("researchClues")
    if isinstance(clues, dict) and clues and "analysisHints" not in merged_defaults:
        merged_defaults["analysisHints"] = clues
    job = start_listing_analysis_job(images, seller_id, merged_defaults)
    now = _now_iso()
    with connect() as db:
        db.execute(
            """UPDATE inventory_items
               SET analysis_job_id = ?, workflow_status = 'needs_review', updated_at = ?
               WHERE id = ? AND seller_id = ?""",
            (job["jobId"], now, item_id, seller_id),
        )

    return {
        "itemId": item_id,
        "jobId": job["jobId"],
        "status": job.get("status", "queued"),
        "accessiblePhotoCount": len(images),
        "inaccessiblePhotos": inaccessible,
    }


def sync_persisted_reanalysis(item_id: str, seller_id: str) -> dict[str, Any]:
    """Check the status of a persisted reanalysis job and apply its findings when complete."""
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    init_db()
    item = get_item(item_id, seller_id)
    job_id = str(item.get("analysisJobId") or "")
    if not job_id:
        return {"item": item, "status": "not_started"}

    from .commerce_agent import active_import_job
    job = active_import_job(job_id, seller_id=seller_id)
    if not job:
        raise ValueError("Analysis job not found for this seller.")

    result = _decode(job.get("result_json"), {})
    if job.get("status") == "completed":
        analysis_payload = result if isinstance(result, dict) and "listing" in result else {"listing": result if isinstance(result, dict) else {}}
        updated_item = prepopulate_item_from_analysis(
            item_id, seller_id, analysis_payload, preserve_seller_edits=True
        )
        return {"item": updated_item, "status": "completed", "jobId": job_id}

    return {
        "item": item,
        "status": job.get("status", "queued"),
        "progress": job.get("progress", 0),
        "error": job.get("error", ""),
        "jobId": job_id,
    }



def _extract_legacy_photo_entries(raw: dict[str, Any]) -> list[dict[str, Any]]:
    urls: list[str] = []
    for key in ("photoAssets", "photos"):
        val = raw.get(key)
        if not isinstance(val, list):
            continue
        for entry in val:
            url = _photo_image_url(entry) if isinstance(entry, dict) else str(entry or "").strip()
            if url and url not in urls:
                urls.append(url)
    for field in ("pic", "coverUrl"):
        raw_pic = str(raw.get(field) or "").strip()
        for part in re.split(r"[\s|]+", raw_pic) if raw_pic else ():
            if part.startswith("http") and part not in urls:
                urls.append(part)
    return [
        {"filename": f"legacy_photo_{idx}.jpg", "previewUrl": url, "storageUrl": url}
        for idx, url in enumerate(urls[:24], start=1)
    ]


def import_legacy_queue_to_batch(
    queue_items: list[dict[str, Any]], seller_id: str, batch_name: str = ""
) -> dict[str, Any]:
    """Safely transition legacy in-memory queue items into persisted inventory items.

    Each item is created in 'needs_review' status and must be validated and explicitly
    approved by the seller before it can reach eBay draft submission.
    Arbitrary unpersisted dictionary submissions remain blocked.
    """
    if not seller_id:
        raise ValueError("Seller ownership is required.")
    if not queue_items or not isinstance(queue_items, list):
        raise ValueError("Queue items array is required.")

    batch = create_batch(seller_id, name=batch_name or "Imported Queue Items", grouping_mode="manual")
    created_items = []
    for raw in queue_items:
        if not isinstance(raw, dict):
            continue
        listing = dict(raw)
        photo_entries = _extract_legacy_photo_entries(raw)
        reg_photos = register_batch_photos(batch["id"], seller_id, photo_entries) if photo_entries else []
        payload: dict[str, Any] = {
            "listing": listing,
            "sellerConfirmed": {},
            "photoIds": [p["id"] for p in reg_photos],
        }
        created_items.append(create_item(batch["id"], seller_id, payload))

    return {
        "batch": batch,
        "importedCount": len(created_items),
        "itemIds": [it["id"] for it in created_items],
        "message": f"Imported {len(created_items)} items into batch '{batch['name']}'. Items require validation and seller approval.",
    }
