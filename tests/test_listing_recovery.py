import os
from datetime import date, timedelta
from tempfile import TemporaryDirectory
from unittest import TestCase, mock
from xml.etree import ElementTree

from hht_app import commerce_agent as commerce, ebay_active, listing_recovery as recovery


class ListingRecoveryTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = mock.patch.dict(os.environ, {
            "COMMERCE_AGENT_DB": os.path.join(directory.name, "commerce.db"),
            "DATABASE_URL": "", "SUPABASE_DATABASE_URL": "", "POSTGRES_URL": "",
            "EBAY_MUTATIONS_ENABLED": "false", "SOLD_COMPS_API_URL": "",
        })
        env.start()
        self.addCleanup(env.stop)

    def test_active_import_preserves_ebay_listing_start_time(self):
        node = ElementTree.fromstring(
            f'<Item xmlns="{ebay_active.NS}"><ItemID>101</ItemID><ListingDetails>'
            '<StartTime>2026-05-01T00:00:00Z</StartTime></ListingDetails></Item>'
        )
        item = ebay_active._item(node)
        self.assertEqual(item["listingStartTime"], "2026-05-01T00:00:00Z")
        merged = commerce._merge_active_listing(item, {"listingStartTime": ""}, "SKU")
        self.assertEqual(merged["listingStartTime"], item["listingStartTime"])

    def test_worker_refresh_prioritizes_dropoff_and_keeps_missing_metrics(self):
        commerce.init_db()
        old = (recovery._today() - timedelta(days=120)).isoformat()
        first = {"listingId": "101", "sku": "101", "status": "active", "listingStartTime": old}
        second = {**first, "listingId": "102", "sku": "102"}
        with commerce.connect() as db:
            for item in [first, second]:
                db.execute("""INSERT INTO listings(listing_id,sku,marketplace,data_json,imported_at,seller_id)
                            VALUES(?,?,?,?,?,?)""",
                           (item["listingId"], item["sku"], "EBAY_US", commerce._json(item), commerce.utc_now(), "seller"))
        report = {"header": {"metrics": [{"key": "TOTAL_IMPRESSION_TOTAL"}, {"key": "LISTING_VIEWS_TOTAL"}]},
                  "records": [{"listingId": "101", "metricValues": [{"value": "0"}, {"value": "0"}]}]}
        job = commerce._start_background_job("listing_recovery", {}, run_in_web_thread=False, seller_id="seller")
        with mock.patch.object(commerce, "import_active_listings", return_value={}), \
             mock.patch.object(commerce, "_analytics_get", return_value=report), \
             mock.patch.object(commerce, "_fetch_live_market_candidates", return_value=(None, None)), \
             mock.patch.object(commerce, "update_ebay_offer") as write:
            completed = commerce.run_job(job["jobId"])
            self.assertEqual(completed["status"], "completed", completed.get("error"))
            write.assert_not_called()
        first, second = recovery.review("seller")["listings"]
        self.assertEqual(first["traffic"]["impressions"], 0)
        self.assertIsNone(second["traffic"]["impressions"])
        recovery.approve("seller", "actor", first["id"])
        recovery.record_change("seller", first["id"], {"changedOn": recovery._today().isoformat()})
        self.assertIsNotNone(recovery.review("seller")["history"][0]["before"])
        self.assertEqual(recovery.review("other")["history"], [])

    def test_price_requires_recent_matches_and_known_floor(self):
        today = date(2026, 12, 2)
        item = {"price": 80, "brand": "A", "style": "B", "size": "M", "condition": "Used",
                "itemCost": 10, "sellerPaidShipping": 5, "buyerPaidShipping": 0,
                "feeRate": 0.2, "fixedFee": 1}
        records = [
            {"brand": "A", "style": "B", "size": "M", "condition": "Used", "shipping": 5,
             "soldPrice": 50, "soldDate": (today - timedelta(days=offset)).isoformat()}
            for offset in (1, 2, 3, 100)
        ]
        rules = {"minimum_profit": 20, "minimum_price": 0}
        result = recovery._pricing(item, rules, records, today)
        self.assertEqual(result["floor"], 45)
        self.assertEqual(result["candidate"], 55)
        self.assertIsNone(result["trend"])
        self.assertIsNone(recovery._pricing(item, rules, records[1:], today)["candidate"])
        self.assertIsNone(recovery._pricing({**item, "itemCost": None}, rules, records, today)["candidate"])
