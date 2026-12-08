import json
import unittest
from unittest.mock import Mock, patch

import check_zepto_amazon as monitor


def listing(items):
    return {"layout": [{
        "widgetId": "PRODUCT_GRID",
        "data": {"resolver": {"data": {"items": items}}},
    }]}


class ZeptoSearchTests(unittest.TestCase):
    def scan(self, payload):
        with patch.object(monitor.browser_reader, "is_configured", return_value=True), \
                patch.object(monitor.browser_reader, "browser_fetch", return_value=[{
                    "status": 200, "text": json.dumps(payload),
                }]) as fetch:
            result = monitor.search_products(monitor._make_session())
        request = fetch.call_args.args[1][0]
        self.assertEqual(request["headers"]["store_id"], monitor._STORE_ID)
        self.assertEqual(request["credentials"], "include")
        return result

    def test_valid_product_and_empty_listing(self):
        self.assertEqual(self.scan(listing([])), [])
        self.assertEqual(self.scan(listing([{"productResponse": {
            "product": {"name": "Amazon Pay Gift Card"},
            "productVariant": {"mrp": 1000000},
            "sellingPrice": 990000, "discountPercent": 1, "outOfStock": False,
        }}])), [{
            "name": "Amazon Pay Gift Card", "discount_pct": 1, "mrp": 10000,
            "selling_price": 9900, "in_stock": True,
        }])

    def test_missing_layout_and_version_rejection_are_failed_scans(self):
        for payload in ({}, [], {"layout": None}, {"layout": ["invalid"]},
                        {"layout": [{"widgetId": "UPDATE_APP_VERSION_ANDROID"}]}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.scan(payload)

    def test_failed_browser_search_does_not_become_no_products(self):
        for responses in (None, [], [{"status": 202, "text": ""}],
                          [{"status": 403, "text": ""}], [{"status": 200, "text": "not JSON"}]):
            with self.subTest(responses=responses), \
                    patch.object(monitor.browser_reader, "is_configured", return_value=True), \
                    patch.object(monitor.browser_reader, "browser_fetch", return_value=responses), \
                    patch.object(monitor, "_recently_scraped", return_value=False), \
                    patch.object(monitor, "_mark_scraped") as mark, \
                    patch.object(monitor, "send_ntfy_alert") as notify, \
                    patch("builtins.print") as log:
                with self.assertRaises((RuntimeError, ValueError)):
                    monitor.check_zepto_amazon()
                mark.assert_called_once()
                notify.assert_not_called()
                self.assertNotIn("No Amazon Pay products", str(log.call_args_list))

    def test_direct_waf_challenge_is_not_success(self):
        with patch.object(monitor.browser_reader, "is_configured", return_value=False), \
                patch.object(monitor._SESSION, "post", return_value=Mock(status_code=202)), \
                self.assertRaisesRegex(RuntimeError, "HTTP 202"):
            monitor.search_products(monitor._make_session())

    def test_failed_proxy_attempt_is_throttled_without_marking_an_alert(self):
        with patch.object(monitor.browser_reader, "is_configured", return_value=True), \
                patch.object(monitor, "_recently_scraped", return_value=False), \
                patch.object(monitor.browser_reader, "browser_fetch",
                             side_effect=RuntimeError("Scrapfly browser navigation failed")), \
                patch.object(monitor, "_mark_scraped") as mark, \
                patch.object(monitor, "record_alert") as record:
            with self.assertRaisesRegex(RuntimeError, "Scrapfly"):
                monitor.check_zepto_amazon()
            mark.assert_called_once()
            record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
