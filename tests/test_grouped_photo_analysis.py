import io
import json
import os
import unittest
import uuid
from unittest import mock

from PIL import Image

from hht_app import commerce_agent, inventory_workspace
from hht_app.evidence import normalize_evidence
from hht_app.garment_photo_analysis import (
    align_garment_item_specifics,
    build_grouped_garment_prompt,
    extract_tag_signals_from_text,
    merge_focus_pass_into_listing,
)


def _make_jpeg_bytes(color: str = "navy", size: tuple[int, int] = (48, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class GroupedPhotoAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.seller_id = str(uuid.uuid4())
        self.auth_user_id = f"user-{uuid.uuid4().hex[:8]}"
        self._env_backup = {
            key: os.environ.get(key)
            for key in ("NVIDIA_BREV_ENABLED", "GROQ_API_KEY", "GROQ_VISION_MODEL", "OPENROUTER_API_KEY", "NVIDIA_API_KEY")
        }
        os.environ["NVIDIA_BREV_ENABLED"] = "false"
        commerce_agent.init_db()
        with commerce_agent.connect() as db:
            db.execute(
                "INSERT INTO sellers(id, auth_user_id, status, created_at) VALUES (?, ?, 'active', ?) ON CONFLICT (id) DO NOTHING",
                (self.seller_id, self.auth_user_id, "2026-10-15T00:00:00Z"),
            )

    def tearDown(self):
        for key, prev in self._env_backup.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev

    def test_extract_tag_signals_and_align_specifics(self):
        signals = extract_tag_signals_from_text(
            "RN 54023 CA 17897 100% Merino Wool Made in Italy Size L",
            tag_type="care_tag",
        )
        self.assertEqual(signals["mat"], "100% Merino Wool")
        self.assertEqual(signals["madeIn"], "Made in Italy")
        self.assertEqual(signals["serialNumber"], "RN 54023, CA 17897")
        self.assertEqual(signals["size"], "L")

        aligned = align_garment_item_specifics({
            "brand": "Pendleton",
            "size": "L",
            "color": "Red Plaid",
            "mat": "100% Virgin Wool",
            "madeIn": "Made in USA",
        })
        self.assertEqual(aligned["Brand"], "Pendleton")
        self.assertEqual(aligned["Size"], "L")
        self.assertEqual(aligned["Material"], "100% Virgin Wool")
        self.assertEqual(aligned["Country/Region of Manufacture"], "Made in USA")

    def test_grouped_five_photos_focus_pass_reads_tags_and_flaws_without_brev(self):
        os.environ["GROQ_API_KEY"] = "test-groq-key"
        os.environ["GROQ_VISION_MODEL"] = "meta-llama/llama-4-scout-17b-16e-instruct"

        img_bytes = _make_jpeg_bytes()
        photos = [
            {
                "data": img_bytes,
                "mimeType": "image/jpeg",
                "filename": f"IMG_100{i}.jpg",
                "photoId": f"photo-{i}",
                "position": i - 1,
                "isCover": i == 1,
            }
            for i in range(1, 6)
        ]

        job = commerce_agent.start_listing_analysis_job(
            photos,
            self.seller_id,
            {"cacheNamespace": f"{self.seller_id}-{uuid.uuid4().hex[:6]}"},
            run_in_web_thread=False,
        )

        pass1_payload = {
            "title": "Pendleton Wool Flannel Button Shirt",
            "price": "38.00",
            "cid": "3000",
            "cnote": "Pre-owned garment.",
            "cat": "57990",
            "brand": "Pendleton",
            "model": "Board Shirt",
            "size": "Not visible",
            "color": "Red Plaid",
            "dept": "Men",
            "type": "Button-Up",
            "style": "Flannel",
            "theme": "Classic",
            "mat": "Not visible",
            "pat": "Plaid",
            "slv": "Long Sleeve",
            "nk": "Collared",
            "sea": "Fall",
            "occ": "Casual",
            "st": "Regular",
            "vin": "No",
            "desc": "Classic wool shirt.",
            "notes": "",
            "madeIn": "Not visible",
            "serialNumber": "Not visible",
            "measurements": "Not visible",
            "fieldEvidence": {
                "brand": {
                    "value": "Pendleton",
                    "photoIndex": 1,
                    "sourceType": "observed_visual",
                    "confidence": "medium",
                    "uncertain": False,
                    "evidence": "Loop collar silhouette in front photo #1",
                },
            },
        }
        focus_payload = {
            "observations": [
                {
                    "field": "brand",
                    "value": "Pendleton",
                    "photoIndex": 4,
                    "sourceType": "tag_text",
                    "confidence": "high",
                    "uncertain": False,
                    "evidence": "Woven neck tag says Pendleton Woolen Mills",
                },
            ],
            "tagReadings": [
                {
                    "photoIndex": 4,
                    "tagType": "care_tag",
                    "rawText": "Pendleton 100% Virgin Wool Made in USA RN 29685 Size L",
                    "readability": "clear",
                    "confidence": "high",
                    "uncertain": False,
                },
            ],
            "conditionIssues": [
                {
                    "issue": "Small pinhole near left cuff",
                    "category": "hole",
                    "location": "left cuff",
                    "severity": "minor",
                    "photoIndex": 5,
                    "confidence": "high",
                    "uncertain": False,
                    "evidence": "Close-up of left sleeve shows a 2mm pinhole",
                },
            ],
            "photoRoles": [
                {"photoIndex": 4, "role": "tag_label", "summary": "Inside neck and care tag"},
                {"photoIndex": 5, "role": "condition_detail", "summary": "Close-up of left cuff pinhole"},
            ],
        }

        post_calls = []

        def _fake_post(url, headers=None, json=None, timeout=None):
            post_calls.append({"url": url, "payload": json})
            body = focus_payload if len(post_calls) >= 2 else pass1_payload
            resp = mock.Mock()
            resp.status_code = 200
            resp.headers = {}
            resp.json.return_value = {"choices": [{"message": {"content": __import__("json").dumps(body)}}]}
            return resp

        audit_stub = {
            "providerSeconds": 0.12,
            "observations": [],
            "visibleFlaws": [],
            "tagText": [],
            "rawVisibleFlaws": [],
            "rawTagText": [],
        }

        with mock.patch("hht_app.providers.requests.post", side_effect=_fake_post), \
             mock.patch("hht_app.providers.audit_listing_with_nvidia", return_value=audit_stub):
            finished = commerce_agent.run_job(job["jobId"])

        self.assertEqual(finished["status"], "completed")
        self.assertEqual(len(post_calls), 2, "Expected Pass 1 plus Focus Pass on skipped tag/flaw photos")
        self.assertTrue(all("api.groq.com" in c["url"] for c in post_calls))

        decoded = json.loads(finished["result_json"]) if isinstance(finished.get("result_json"), str) else (finished.get("result") or {})
        listing = decoded["listing"]
        self.assertEqual(listing["size"], "L")
        self.assertEqual(listing["mat"], "100% Virgin Wool")
        self.assertEqual(listing["madeIn"], "Made in USA")
        self.assertEqual(listing["serialNumber"], "RN 29685")
        self.assertEqual(listing["itemSpecifics"]["Material"], "100% Virgin Wool")

        # Exact source-photo attribution for tag and flaw
        self.assertEqual(listing["tagReadings"][0]["sourcePhotoId"], "photo-4")
        self.assertEqual(listing["tagReadings"][0]["sourcePhotoIndex"], 4)
        self.assertEqual(listing["tagReadings"][0]["sourcePhotoFilename"], "IMG_1004.jpg")

        self.assertEqual(listing["conditionIssues"][0]["sourcePhotoId"], "photo-5")
        self.assertEqual(listing["conditionIssues"][0]["sourcePhotoIndex"], 5)
        self.assertEqual(listing["conditionIssues"][0]["sourcePhotoFilename"], "IMG_1005.jpg")
        self.assertEqual(listing["conditionIssues"][0]["location"], "left cuff")
        self.assertIn("left cuff", listing["cnote"].lower())

        self.assertEqual(listing["fieldEvidence"]["mat"]["sourcePhotoId"], "photo-4")
        self.assertEqual(listing["fieldEvidence"]["mat"]["sourcePhotoIndex"], 4)

        summary = listing["photoAnalysisSummary"]
        self.assertEqual(summary["analyzedPhotoIndices"], [1, 2, 3, 4, 5])
        self.assertIn("primary_grouped_pass", summary["passesRun"])
        self.assertTrue(any(p.startswith("tag_condition_focus:") for p in summary["passesRun"]))

    def test_uncertainty_flags_conflicts_and_partial_tags(self):
        class _Img:
            def __init__(self, idx):
                self.filename = f"photo_{idx}.jpg"
                self.photo_id = f"id-{idx}"
                self.position = idx - 1
                self.is_cover = idx == 1

        images = [_Img(i) for i in range(1, 5)]
        first_pass = {
            "brand": "J.Crew",
            "size": "M",
            "provenance": {"size": "Inferred"},
            "fieldEvidence": {
                "brand": {
                    "value": "J.Crew",
                    "sourcePhotoIndex": 1,
                    "sourceType": "inferred",
                    "confidence": "low",
                    "uncertain": True,
                    "evidence": "Logo partially obscured in photo #1",
                },
            },
        }
        focus = {
            "observations": [
                {
                    "field": "size",
                    "value": "L",
                    "photoIndex": 4,
                    "sourceType": "tag_text",
                    "confidence": "high",
                    "evidence": "Collar tag reads L",
                },
            ],
            "tagReadings": [
                {
                    "photoIndex": 4,
                    "tagType": "care_tag",
                    "rawText": "100% Cotton (faded wash lines)",
                    "readability": "partial",
                    "confidence": "low",
                    "uncertain": True,
                },
            ],
        }

        merged = merge_focus_pass_into_listing(first_pass, focus, images, focus_indices=[4])
        ev = normalize_evidence(merged, source="vision:groq", field_evidence=merged["fieldEvidence"])

        self.assertTrue(merged["fieldEvidence"]["size"]["uncertain"])
        self.assertTrue(merged["fieldEvidence"]["size"]["needsConfirmation"])
        self.assertEqual(merged["fieldEvidence"]["size"]["alternativeValue"], "L")
        self.assertEqual(merged["fieldEvidence"]["size"]["sourcePhotoIndex"], 4)
        self.assertTrue(ev["size"]["uncertain"])

        uncertain_fields = {entry["field"] for entry in merged["uncertainFields"]}
        self.assertIn("size", uncertain_fields)
        self.assertIn("brand", uncertain_fields)
        self.assertTrue(any("Partial tag text" in n.get("reason", "") for n in merged["needsReview"]))

    def test_seller_confirmation_and_edits_survive_patch_and_reanalysis(self):
        batch = inventory_workspace.create_batch(self.seller_id, name="Garment Group Batch", grouping_mode="manual")
        photo_payloads = []
        for i in range(1, 4):
            aid = f"asset-{uuid.uuid4().hex[:8]}"
            with commerce_agent.connect() as db:
                db.execute(
                    "INSERT INTO photo_assets(id, seller_id, listing_key, original_key, derivative_key, provider, original_mime, derivative_mime, original_bytes, derivative_bytes, checksum_sha256, ebay_url, url_expires_at, created_at) VALUES(?, ?, 'inv', 'o', 'd', 't', 'image/jpeg', 'image/jpeg', 1, 1, 'sha', ?, '2099-01-01T00:00:00Z', '2026-10-15T00:00:00Z')",
                    (aid, self.seller_id, f"https://example.com/{aid}.jpg"),
                )
            photo_payloads.append({
                "photoAssetId": aid,
                "previewUrl": f"https://example.com/{aid}.jpg",
                "originalFilename": f"garment_{i}.jpg",
            })
        photos = inventory_workspace.register_photos(batch["id"], self.seller_id, photo_payloads)
        item = inventory_workspace.create_item(batch["id"], self.seller_id, {"photoIds": [p["id"] for p in photos]})

        initial_analysis = {
            "listing": {
                "title": "Vintage Jacket Olive",
                "price": "45.00",
                "cat": "57988",
                "cid": "3000",
                "brand": "Gap",
                "size": "M",
                "color": "Olive",
                "mat": "100% Cotton",
                "madeIn": "Made in Hong Kong",
                "labelOcr": "[Photo #2] GAP RN 54023 100% Cotton Size M",
                "cnote": "Light cuff wear [Photo #3]",
                "itemSpecifics": {"Brand": "Gap", "Size": "M", "Material": "100% Cotton"},
                "tagReadings": [
                    {
                        "photoIndex": 2,
                        "sourcePhotoIndex": 2,
                        "sourcePhotoId": photos[1]["id"],
                        "sourcePhotoFilename": "garment_2.jpg",
                        "tagType": "neck_tag",
                        "rawText": "GAP RN 54023 100% Cotton Size M",
                        "extractedFields": {"size": "M", "mat": "100% Cotton"},
                        "readability": "clear",
                        "confidence": "high",
                        "uncertain": False,
                    },
                ],
                "conditionIssues": [
                    {
                        "issue": "Light fading at cuff",
                        "category": "fading",
                        "location": "cuff",
                        "severity": "minor",
                        "sourcePhotoIndex": 3,
                        "sourcePhotoId": photos[2]["id"],
                        "sourcePhotoFilename": "garment_3.jpg",
                        "confidence": "high",
                    },
                ],
                "fieldEvidence": {
                    "brand": {
                        "value": "Gap",
                        "sourcePhotoIndex": 2,
                        "sourcePhotoId": photos[1]["id"],
                        "sourcePhotoFilename": "garment_2.jpg",
                        "sourceType": "tag_text",
                        "confidence": "low",
                        "uncertain": True,
                        "needsConfirmation": True,
                        "evidence": "Read Gap on worn tag #2",
                    },
                    "size": {
                        "value": "M",
                        "sourcePhotoIndex": 2,
                        "sourcePhotoId": photos[1]["id"],
                        "sourcePhotoFilename": "garment_2.jpg",
                        "sourceType": "tag_text",
                        "confidence": "high",
                        "uncertain": False,
                        "needsConfirmation": False,
                        "evidence": "Read Size M on tag #2",
                    },
                },
                "uncertainFields": [
                    {
                        "field": "brand",
                        "value": "Gap",
                        "sourcePhotoIndex": 2,
                        "sourcePhotoId": photos[1]["id"],
                        "sourcePhotoFilename": "garment_2.jpg",
                        "reason": "Tag faded; confirm brand",
                    },
                ],
                "photoAnalysisSummary": {
                    "photoCount": 3,
                    "analyzedPhotoIndices": [1, 2, 3],
                    "uncertainFieldCount": 1,
                },
            },
        }

        with mock.patch("hht_app.commerce_agent.sold_price_summary", return_value={"status": "unavailable"}):
            populated = inventory_workspace.prepopulate_item_from_analysis(item["id"], self.seller_id, initial_analysis)

        self.assertEqual(populated["listing"]["brand"], "Gap")
        self.assertEqual(populated["provenance"]["brand"]["sourcePhotoId"], photos[1]["id"])
        self.assertTrue(populated["provenance"]["brand"]["uncertain"])

        # Seller edits brand and confirms size; photo metadata must survive patch_item
        edited = inventory_workspace.patch_item(
            item["id"],
            self.seller_id,
            {"brand": "Banana Republic", "confirmField": "size"},
        )
        self.assertEqual(edited["listing"]["brand"], "Banana Republic")
        self.assertTrue(edited["provenance"]["brand"]["sellerConfirmed"])
        self.assertFalse(edited["provenance"]["brand"].get("uncertain", False))
        self.assertTrue(edited["provenance"]["size"]["sellerConfirmed"])
        self.assertEqual(edited["listing"]["uncertainFields"], [])
        self.assertEqual(len(edited["listing"]["tagReadings"]), 1)
        self.assertEqual(len(edited["listing"]["conditionIssues"]), 1)

        # Reanalysis proposes conflicting brand/size plus updated unconfirmed material
        reanalysis_payload = {
            "listing": {
                "brand": "Old Navy",
                "size": "XL",
                "mat": "100% Canvas Cotton",
                "itemSpecifics": {"Brand": "Old Navy", "Size": "XL", "Material": "100% Canvas Cotton"},
                "fieldEvidence": {
                    "brand": {"value": "Old Navy", "sourcePhotoIndex": 2, "sourceType": "inferred", "uncertain": True, "evidence": "Guess"},
                    "size": {"value": "XL", "sourcePhotoIndex": 2, "sourceType": "inferred", "uncertain": True, "evidence": "Guess"},
                    "mat": {
                        "value": "100% Canvas Cotton",
                        "sourcePhotoIndex": 2,
                        "sourcePhotoId": photos[1]["id"],
                        "sourcePhotoFilename": "garment_2.jpg",
                        "sourceType": "tag_text",
                        "confidence": "medium",
                        "uncertain": True,
                        "needsConfirmation": True,
                        "evidence": "Care tag weave",
                    },
                },
                "uncertainFields": [
                    {"field": "brand", "value": "Old Navy", "sourcePhotoIndex": 2, "reason": "Guess"},
                    {"field": "mat", "value": "100% Canvas Cotton", "sourcePhotoIndex": 2, "reason": "Low contrast"},
                ],
                "tagReadings": initial_analysis["listing"]["tagReadings"],
                "conditionIssues": initial_analysis["listing"]["conditionIssues"],
            },
        }
        with mock.patch("hht_app.commerce_agent.sold_price_summary", return_value={"status": "unavailable"}):
            reanalyzed = inventory_workspace.prepopulate_item_from_analysis(
                item["id"], self.seller_id, reanalysis_payload, preserve_seller_edits=True
            )

        self.assertEqual(reanalyzed["listing"]["brand"], "Banana Republic")
        self.assertEqual(reanalyzed["listing"]["size"], "M")
        self.assertEqual(reanalyzed["listing"]["mat"], "100% Canvas Cotton")
        self.assertNotEqual(reanalyzed["listing"]["itemSpecifics"].get("Brand"), "Old Navy")
        self.assertEqual(reanalyzed["listing"]["itemSpecifics"].get("Material"), "100% Canvas Cotton")
        # Confirmed brand must not reappear in uncertainFields, while unconfirmed mat is flagged
        uncertain_after = [u["field"] for u in reanalyzed["listing"]["uncertainFields"]]
        self.assertNotIn("brand", uncertain_after)
        self.assertIn("mat", uncertain_after)

    def test_compact_grouped_prompt_bounds_length(self):
        manifest = [
            {"photoIndex": i, "filename": f"img_{i}.jpg", "isCover": i == 1, "roleHint": "overview"}
            for i in range(1, 6)
        ]
        compact = build_grouped_garment_prompt("Base prompt text.", manifest, compact=True)
        full = build_grouped_garment_prompt("Base prompt text.", manifest, compact=False)
        self.assertLess(len(compact), 360)
        self.assertGreater(len(full), len(compact))
        self.assertIn("tagReadings", compact)
        self.assertIn("conditionIssues", full)


if __name__ == "__main__":
    unittest.main()
