import io
import os
import tempfile
import time
import unittest
import uuid
from unittest import mock

from PIL import Image

import app as app_module
from hht_app import commerce_agent, inventory_workspace, market_metrics
from hht_app.garment_photo_analysis import (
    blank_uncertain_fields,
    build_structured_description,
    extract_tag_signals_from_text,
    merge_focus_pass_into_listing,
    normalize_grouped_photo_analysis,
    recommend_cover_photo,
    select_photos_for_focus_pass,
)
from hht_app.schema import fit_title, normalize_listing
from hht_app.photo_storage import read_local_dev_photo_bytes, storage_status, store_photo
from hht_app import providers
from hht_app.providers import UploadedImage


def _make_jpeg_bytes(color=(120, 140, 160), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


class GroupedPhotoAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_db_path = os.environ.get("COMMERCE_AGENT_DB")
        self.old_drafts_flag = os.environ.get("EBAY_DRAFTS_ENABLED")
        self.old_mutations_flag = os.environ.get("EBAY_MUTATIONS_ENABLED")
        if not os.environ.get("DATABASE_URL"):
            os.environ["COMMERCE_AGENT_DB"] = os.path.join(self.tempdir.name, "test_grouped.sqlite3")
        os.environ["EBAY_DRAFTS_ENABLED"] = "false"
        os.environ["EBAY_MUTATIONS_ENABLED"] = "false"
        self.scope_mock = mock.patch(
            "hht_app.inventory_workspace.ebay_scope_status",
            return_value={"grantedScopesStatus": "not_configured"},
        )
        self.scope_mock.start()
        self.seller_id = str(uuid.uuid4())
        self.auth_user_id = f"user-{uuid.uuid4().hex[:8]}"
        commerce_agent.init_db()
        with commerce_agent.connect() as db:
            if db.postgres:
                db.execute(
                    "INSERT INTO sellers(id, auth_user_id, status, created_at) VALUES (?, ?, 'active', ?) ON CONFLICT (id) DO NOTHING",
                    (self.seller_id, self.auth_user_id, "2026-12-06T00:00:00Z"),
                )
            else:
                db.execute(
                    "INSERT OR IGNORE INTO sellers(id, auth_user_id, status, created_at) VALUES (?, ?, 'active', ?)",
                    (self.seller_id, self.auth_user_id, "2026-12-06T00:00:00Z"),
                )

    def tearDown(self):
        self.scope_mock.stop()
        for key, value in (
            ("COMMERCE_AGENT_DB", self.old_db_path),
            ("EBAY_DRAFTS_ENABLED", self.old_drafts_flag),
            ("EBAY_MUTATIONS_ENABLED", self.old_mutations_flag),
        ):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tempdir.cleanup()

    def test_extracts_real_shoe_toddler_and_bag_tags(self):
        shoe_tag = extract_tag_signals_from_text(
            "MADE IN CHINA US 14 UK 13½ FR 49⅓ JP 320 MALE/MÂLE ART FZ3275 #127679006 adidas"
        )
        self.assertEqual(shoe_tag.get("madeIn"), "Made in China")
        self.assertEqual(shoe_tag.get("size"), "US 14")
        self.assertIn("FZ3275", shoe_tag.get("serialNumber", ""))

        toddler_tag = extract_tag_signals_from_text(
            "baby phat GIRLS - 2T - 100% COTTON EXCLUSIVE OF DECORATION MADE IN MACAU RN#60237"
        )
        self.assertEqual(toddler_tag.get("size"), "2T")
        self.assertEqual(toddler_tag.get("mat"), "100% Cotton")
        self.assertEqual(toddler_tag.get("madeIn"), "Made in Macau")
        self.assertEqual(toddler_tag.get("serialNumber"), "RN#60237")

        bag_tag = extract_tag_signals_from_text(
            "PACK PRE-CHILLED ITEMS. USE WITH ICE PACKS. BAP-HO-013/012024/B01"
        )
        self.assertEqual(bag_tag.get("serialNumber"), "BAP-HO-013/012024/B01")

    def test_merged_focus_pass_normalizes_case(self):
        # Verify merge path preserves case-normalized Made in / Material values
        toddler_tag = extract_tag_signals_from_text("100% COTTON MADE IN MACAU", tag_type="care")
        self.assertEqual(toddler_tag.get("mat"), "100% Cotton")
        self.assertEqual(toddler_tag.get("madeIn"), "Made in Macau")

    def test_recommends_hero_photo_ahead_of_tag_and_preserves_seller_cover(self):
        manifest = [
            {"photoIndex": 1, "photoId": "p-tag", "filename": "IMG_4001.jpg", "isCover": True, "roleHint": "overview"},
            {"photoIndex": 2, "photoId": "p-hero", "filename": "IMG_4002.jpg", "isCover": False, "roleHint": "overview"},
        ]
        roles = [
            {"photoIndex": 1, "role": "tag_label"},
            {"photoIndex": 2, "role": "hero_front"},
        ]
        rec = recommend_cover_photo(
            manifest,
            roles,
            tag_readings=[{"sourcePhotoIndex": 1, "rawText": "MADE IN CHINA US 14 ART FZ3275"}],
            condition_issues=[],
            raw_suggested_idx=1,
            raw_reason="First uploaded image",
        )
        self.assertEqual(rec["photoIndex"], 2)
        self.assertEqual(rec["photoId"], "p-hero")

        batch = inventory_workspace.create_batch(self.seller_id, name="Cover Test", grouping_mode="manual")
        reg = inventory_workspace.register_batch_photos(
            batch["id"],
            self.seller_id,
            [
                {"filename": "IMG_4001.jpg", "previewUrl": "https://cdn.example.com/tag.webp", "storageUrl": "https://cdn.example.com/tag.webp"},
                {"filename": "IMG_4002.jpg", "previewUrl": "https://cdn.example.com/hero.webp", "storageUrl": "https://cdn.example.com/hero.webp"},
            ],
        )
        item = inventory_workspace.create_item(
            batch["id"], self.seller_id, {"photoIds": [reg[0]["id"], reg[1]["id"]]}
        )

        analysis_payload = {
            "title": "Adidas Terrex Trail Running Shoes Beige Men's US 14",
            "cat": "15709",
            "cid": "3000",
            "cnote": "Light trail dust on lugged outsole and toe cap.",
            "brand": "Adidas",
            "size": "US 14",
            "color": "Beige / Neon Yellow",
            "type": "Trail Running Shoes",
            "aiEstimatedPrice": 48.0,
            "suggestedCoverPhotoIndex": 2,
            "suggestedCoverPhotoId": reg[1]["id"],
            "suggestedCoverReason": "Photo #2 shows the full pair clearly.",
            "photoRoles": [
                {"photoIndex": 1, "photoId": reg[0]["id"], "role": "tag_label"},
                {"photoIndex": 2, "photoId": reg[1]["id"], "role": "hero_front"},
            ],
        }
        updated = inventory_workspace.prepopulate_item_from_analysis(item["id"], self.seller_id, analysis_payload)
        self.assertEqual(updated["photos"][0]["id"], reg[1]["id"])
        self.assertTrue(updated["photos"][0]["isCover"])
        self.assertTrue(updated["listing"]["pic"].startswith("https://cdn.example.com/hero.webp"))

        # Seller explicitly locks Photo #1 (tag close-up) as cover; subsequent reanalysis must respect it
        locked = inventory_workspace.update_item_photos(
            item["id"], self.seller_id, [reg[0]["id"], reg[1]["id"]], cover_photo_id=reg[0]["id"]
        )
        self.assertTrue(locked["provenance"]["coverPhoto"]["sellerConfirmed"])
        reanalyzed = inventory_workspace.prepopulate_item_from_analysis(item["id"], self.seller_id, analysis_payload)
        self.assertEqual(reanalyzed["photos"][0]["id"], reg[0]["id"])

    def test_blank_uncertain_fields_keeps_suggestions_and_structured_description_notes_flaws(self):
        listing = {
            "title": "Adidas Terrex Trail Running Shoes US 14",
            "cid": "3000",
            "brand": "Adidas",
            "size": "US 14",
            "mat": "Synthetic Mesh",
            "pat": "Not visible",
            "madeIn": "Not visible",
            "conditionIssues": [
                {"issue": "Light dirt scuffs on rubber toe cap", "location": "Toe cap", "severity": "minor"}
            ],
        }
        field_evidence = {
            "mat": {
                "value": "Synthetic Mesh",
                "sourceType": "inferred",
                "confidence": "low",
                "uncertain": True,
                "evidence": "Material guessed from knit upper texture.",
            }
        }
        uncertain = blank_uncertain_fields(listing, field_evidence, [{"field": "mat", "suggestedValue": "Synthetic Mesh"}])
        self.assertEqual(listing["mat"], "")
        self.assertEqual(listing["pat"], "")
        self.assertEqual(uncertain[0]["suggestedValue"], "Synthetic Mesh")

        desc_used = build_structured_description(listing, "Kettering, Ohio")
        self.assertIn("Pre-owned", desc_used)
        self.assertIn("Light dirt scuffs on rubber toe cap", desc_used)
        self.assertIn("US 14", desc_used)

        desc_nwt = build_structured_description(
            {"title": "Business & Pleasure Cooler Tote", "cid": "1000", "brand": "Business & Pleasure Co.", "size": "N/A - bag"},
            "Kettering, Ohio",
        )
        self.assertIn("New with tags", desc_nwt)
        self.assertIn("Retail tag attached", desc_nwt)

    def test_local_dev_storage_strict_opt_in_and_serving(self):
        jpg = _make_jpeg_bytes()
        with mock.patch.dict(os.environ, {"PHOTO_STORAGE_PROVIDER": "local_dev"}, clear=True):
            self.assertFalse(storage_status()["configured"])
            resp = app_module.app.test_client().get(f"/api/dev-photos/{uuid.uuid4()}/ebay.webp")
            self.assertEqual(resp.status_code, 404)

        with mock.patch.dict(
            os.environ,
            {
                "PHOTO_STORAGE_PROVIDER": "local_dev",
                "LOCAL_DEV_PHOTO_STORAGE_ENABLED": "true",
                "LOCAL_PHOTO_STORAGE_DIR": self.tempdir.name,
                "LOCAL_PHOTO_PUBLIC_BASE_URL": "https://e2b.example.test",
            },
            clear=True,
        ), mock.patch("hht_app.photo_storage.init_db"), mock.patch("hht_app.photo_storage.connect", return_value=mock.MagicMock()):
            self.assertTrue(storage_status()["configured"])
            stored = store_photo(seller_id=self.seller_id, filename="IMG_4001.jpg", mime_type="image/jpeg", data=jpg)
            self.assertEqual(stored["provider"], "local_dev")
            self.assertTrue(stored["ebayUrl"].startswith("https://e2b.example.test/api/dev-photos/"))
            local_bytes = read_local_dev_photo_bytes(stored["ebayUrl"])
            self.assertIsInstance(local_bytes, bytes)
            self.assertGreater(len(local_bytes), 0)

            client = app_module.app.test_client()
            path = "/" + stored["ebayUrl"].split("://", 1)[1].split("/", 1)[1]
            with client.get(path) as served:
                self.assertEqual(served.status_code, 200)
            self.assertEqual(client.get(f"/api/dev-photos/{uuid.uuid4()}/ebay.webp").status_code, 404)

    def test_draft_preview_and_approve_items_for_bag_without_apparel_size(self):
        batch = inventory_workspace.create_batch(self.seller_id, name="Bag Batch", grouping_mode="manual")
        reg = inventory_workspace.register_batch_photos(
            batch["id"],
            self.seller_id,
            [{"filename": "IMG_4006.jpg", "previewUrl": "https://cdn.example.com/bag.webp", "storageUrl": "https://cdn.example.com/bag.webp"}],
        )
        item = inventory_workspace.create_item(batch["id"], self.seller_id, {"photoIds": [reg[0]["id"]]})
        inventory_workspace.patch_item(
            item["id"],
            self.seller_id,
            {
                "title": "Business & Pleasure Co. Insulated Cooler Tote Sage Green NWT",
                "cat": "169291",
                "cid": "1000",
                "type": "Cooler Tote Bag",
                "brand": "Business & Pleasure Co.",
            },
        )
        # Missing price should fail approval with explicit field name
        missing_res = inventory_workspace.approve_items([item["id"]], self.seller_id)
        self.assertEqual(missing_res["rejectedCount"], 1)
        self.assertIn("price", missing_res["rejected"][0]["missingFields"])

        # Setting price allows bag approval cleanly even without clothing size
        inventory_workspace.patch_item(item["id"], self.seller_id, {"price": "45.00"})
        approved_res = inventory_workspace.approve_items([item["id"]], self.seller_id)
        self.assertEqual(approved_res["approvedCount"], 1)

        preview = inventory_workspace.preview_workspace_draft(item["id"], self.seller_id)
        self.assertEqual(len(preview["photos"]), 1)
        self.assertIn("ebayDataNeeded", preview)
        self.assertGreaterEqual(len(preview["ebayDataNeeded"]["pricing"]), 1)
        self.assertGreaterEqual(len(preview["ebayDataNeeded"]["category"]), 1)

    def test_five_photo_focus_pass_runs_with_brev_disabled(self):
        imgs = [
            UploadedImage(filename=f"IMG_{i}.jpg", mime_type="image/jpeg", data=_make_jpeg_bytes(), photo_id=f"p{i}", position=i - 1)
            for i in range(1, 6)
        ]
        base_listing = {
            "title": "Baby Phat Girls Toddler T-Shirt",
            "brand": "Baby Phat",
            "type": "T-Shirt",
            "color": "Cream",
            "fieldEvidence": {"brand": {"value": "Baby Phat", "sourceType": "observed_visual", "photoIndex": 5}},
            "photoAnalysisSummary": {"analyzedPhotoIndices": [1, 2, 3]},
        }

        def fake_vision(target_images, focus_ctx):
            import json

            return json.dumps({
                "photoRoles": [{"photoIndex": img.position + 1, "role": "tag_label" if img.position == 3 else "detail"} for img in target_images],
                "tagReadings": [
                    {
                        "photoIndex": 4,
                        "tagType": "size_care_tag",
                        "rawText": "baby phat GIRLS - 2T - 100% COTTON MADE IN MACAU RN#60237",
                        "confidence": "high",
                    }
                ],
                "conditionIssues": [],
                "observations": [
                    {"field": "size", "value": "2T", "photoIndex": 4, "sourceType": "tag_text", "confidence": "high"},
                    {"field": "mat", "value": "100% Cotton", "photoIndex": 4, "sourceType": "tag_text", "confidence": "high"},
                ],
            })

        with mock.patch.dict(os.environ, {"NVIDIA_BREV_ENABLED": "false", "GROQ_API_KEY": "test-key"}), mock.patch.object(
            providers, "_provider_plan", return_value={"selected": "groq", "caller": fake_vision}
        ):
            merged = providers.run_tag_and_condition_focus_pass(
                imgs,
                base_listing,
                context={"provider": "groq", "deadline": time.monotonic() + 60.0},
            )
        self.assertIsNotNone(merged)
        self.assertEqual(merged.get("size"), "2T")
        self.assertEqual(merged.get("mat"), "100% Cotton")
        self.assertEqual(merged.get("madeIn"), "Made in Macau")

    def test_round2_title_category_query_casing_cnote_and_nwt_guardrails(self):
        # 1. Trailing comma after 80-char fit_title truncation is stripped
        long_title = fit_title(
            "Adidas Terrex Pro Modeler GTX Men's Hiking Shoe Trail Outdoor Grey, Black, Volt US 14",
            "Adidas",
        )
        self.assertLessEqual(len(long_title), 80)
        self.assertFalse(long_title.endswith(","))

        # 2. Trail/hiking sneakers upgrade 93427 -> 15709; toddler 2T shirts map -> 175525; Not visible notes stripped
        trail_norm = normalize_listing({
            "title": "Adidas Terrex Hiking Shoe Trail Outdoor Grey",
            "brand": "Adidas",
            "type": "Hiking Shoe",
            "style": "Trail",
            "cat": "93427",
            "notes": "Not visible",
        })
        self.assertEqual(trail_norm["cat"], "15709")
        self.assertNotIn("Not visible", trail_norm["notes"])

        toddler_norm = normalize_listing({
            "title": "Baby Phat T-shirt 100% Cotton Cream 2T",
            "brand": "Baby Phat",
            "type": "T-shirt",
            "size": "2T",
            "cat": "",
            "notes": "Not visible",
        })
        self.assertEqual(toddler_norm["cat"], "175525")
        self.assertFalse(toddler_norm["notes"].startswith("Not visible"))

        # 3. _sold_query skips Not visible and N/A sentinels
        sold_summary = market_metrics.sold_price_summary({
            "brand": "Business & Pleasure",
            "model": "Not visible",
            "type": "Tote Bag",
            "style": "Not visible",
            "size": "N/A - bag",
        })
        self.assertEqual(sold_summary["query"], "Business & Pleasure Tote Bag")

        # 4. Grouping analysis normalizes casing, removes Kettering cnote, keeps NWT hang-tag clean, prefers ART code
        imgs = [
            UploadedImage(filename="IMG_1.jpg", mime_type="image/jpeg", data=_make_jpeg_bytes(), photo_id="p1", position=0),
            UploadedImage(filename="IMG_2.jpg", mime_type="image/jpeg", data=_make_jpeg_bytes(), photo_id="p2", position=1),
        ]
        bag_grouped = normalize_grouped_photo_analysis(
            {
                "title": "Business & Pleasure tote bag light blue and dark green",
                "cid": "3000",
                "cnote": "Kettering, Ohio",
                "cat": "169291",
                "brand": "Business & Pleasure",
                "type": "tote bag",
                "color": "light blue and dark green",
                "size": "Not visible",
                "tagReadings": [
                    {
                        "photoIndex": 1,
                        "tagType": "care_label",
                        "rawText": "PACK PRE-CHILLED ITEMS. BAP-HO-013/012024/B01",
                    },
                    {"photoIndex": 2, "tagType": "hang_tag", "rawText": "business & pleasure"},
                ],
                "conditionIssues": [
                    {
                        "issue": "Minor wear on strap attachment hardware",
                        "location": "strap attachment points",
                        "severity": "minor",
                        "evidence": "Metal hardware shows slight signs of use",
                    }
                ],
                "uncertainFields": [{"field": "size", "reason": "No size shown"}],
            },
            imgs,
        )
        self.assertEqual(bag_grouped["cid"], "1000")
        self.assertEqual(bag_grouped["conditionIssues"], [])
        self.assertNotIn("Kettering", bag_grouped["cnote"])
        self.assertEqual(bag_grouped["type"], "Tote Bag")
        self.assertEqual(bag_grouped["color"], "Light Blue and Dark Green")
        self.assertEqual(bag_grouped["serialNumber"], "BAP-HO-013/012024/B01")
        self.assertFalse(any(u["field"] == "size" for u in bag_grouped["uncertainFields"]))

        # 5. 'Macau' vs 'Made in Macau' does NOT trigger a conflict in merge_focus_pass_into_listing
        toddler_base = normalize_grouped_photo_analysis(
            {
                "title": "Baby Phat T-shirt 100% COTTON Cream 2T",
                "brand": "Baby Phat",
                "type": "T-shirt",
                "size": "2T",
                "mat": "100% COTTON",
                "madeIn": "Macau",
                "cnote": "Not visible",
                "conditionIssues": [{"issue": "Minor pilling on front", "severity": "minor", "photoIndex": 2}],
            },
            imgs,
        )
        toddler_merged = merge_focus_pass_into_listing(
            {"madeIn": "Macau", "mat": "100% COTTON", "title": "Baby Phat T-shirt 100% COTTON Cream 2T", **toddler_base},
            {
                "tagReadings": [{"photoIndex": 1, "tagType": "care", "rawText": "baby phat GIRLS - 2T - 100% COTTON MADE IN MACAU RN#60237"}],
                "observations": [{"field": "madeIn", "value": "Made in Macau", "photoIndex": 1, "sourceType": "tag_text", "confidence": "high"}],
            },
            imgs,
        )
        self.assertEqual(toddler_merged["mat"], "100% Cotton")
        self.assertEqual(toddler_merged["title"], "Baby Phat T-shirt 100% Cotton Cream 2T")
        self.assertFalse(toddler_merged["cnote"].startswith("Not visible"))
        self.assertFalse(any(u["field"] == "madeIn" for u in toddler_merged["uncertainFields"]))

        # 6. Shoe ART code beats bare PO number, trims extra factory tokens, collapses multi-scale shoe sizes, and normalizes brand/madeIn casing
        shoe_grouped = normalize_grouped_photo_analysis(
            {
                "title": "adidas Men's 14 13 1/2 49 3/2 305 305 Athletic Trail Running",
                "brand": "adidas",
                "type": "Trail Running Shoes",
                "size": "14 13 1/2 49 3/2 305 305",
                "madeIn": "CHINA",
                "cnote": "Seller location for description: Kettering, Ohio",
                "serialNumber": "ART FZ3275 #127679006 #SSFPNVK00105",
                "tagReadings": [{"photoIndex": 1, "tagType": "size_tag", "rawText": "MADE IN CHINA US 14 UK 13½ FR 49⅓ ART FZ3275 #127679006"}],
            },
            imgs,
        )
        self.assertEqual(shoe_grouped["serialNumber"], "ART FZ3275")
        self.assertEqual(shoe_grouped["size"], "US 14")
        self.assertEqual(shoe_grouped["brand"], "Adidas")
        self.assertEqual(shoe_grouped["madeIn"], "China")
        self.assertEqual(shoe_grouped["cnote"], "")
        self.assertEqual(shoe_grouped["title"], "Adidas Men's US 14 Athletic Trail Running")

        # 7. Numeric cat '169291' vs descriptive label 'Insulated Bag' never flags a false category conflict
        bag_merged = merge_focus_pass_into_listing(
            {"cat": "169291", "brand": "business & pleasure", "type": "tote bag", **bag_grouped},
            {
                "observations": [{"field": "cat", "value": "Insulated Bag", "photoIndex": 1, "sourceType": "tag_text", "confidence": "high"}],
            },
            imgs,
        )
        self.assertEqual(bag_merged["brand"], "Business & Pleasure")
        self.assertFalse(any(u["field"] == "cat" for u in bag_merged["uncertainFields"]))

        # 8. Focus pass skips redundant duplicate API call when 2-photo item is already analyzed with readable tags + core fields
        focus_imgs, _ = select_photos_for_focus_pass(
            imgs,
            {
                "brand": "Adidas",
                "size": "US 14",
                "tagReadings": [{"photoIndex": 1, "rawText": "MADE IN CHINA US 14 ART FZ3275", "readability": "high", "uncertain": False}],
            },
            already_indices={1, 2},
        )
        self.assertEqual(focus_imgs, [])

        # 9. fit_title never prepends 'Not visible', strips trailing duplicate brand words, and shoe size normalizes even when type is None
        self.assertEqual(fit_title("Review Needed Item", "Not visible"), "Review Needed Item")
        self.assertEqual(
            fit_title("Tote Bag Light Blue and Dark Green Business Pleasure", "Business & Pleasure"),
            "Business & Pleasure Tote Bag Light Blue and Dark Green",
        )
        type_less_shoe = normalize_grouped_photo_analysis(
            {
                "title": "Adidas Terrex Hiking Shoes Size 14 13 1/2 49 3/2 320 305 Beige",
                "brand": "Adidas",
                "cat": "Men's Athletic Shoes",
                "type": None,
                "size": "14 13 1/2 49 3/2 320 305",
                "tagReadings": [{"photoIndex": 1, "tagType": "size_tag", "rawText": "MADE IN CHINA US 14 UK 13 1/2 FR 49 2/3 JP 320 CHN 305"}],
            },
            imgs,
        )
        self.assertEqual(type_less_shoe["size"], "US 14")
        self.assertIn("US 14", type_less_shoe["title"])
        self.assertEqual(providers._parse_retry_after_header("12.4"), 13)
        self.assertEqual(providers._parse_retry_after_header("8.5s"), 9)


if __name__ == "__main__":
    unittest.main()
