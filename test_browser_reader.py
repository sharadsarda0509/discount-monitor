import base64
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import requests

import browser_reader
import check_blinkit_amazon
import check_blinkit_iphone
import scrapfly_reader


class BrowserReaderTests(unittest.TestCase):
    def test_scrapfly_executes_batch_in_browser_and_preserves_responses(self):
        calls = [
            {"url": "https://bff-gateway.zepto.com/search", "method": "POST",
             "headers": {"store_id": "store"}, "body": '{"query":"amazon"}',
             "credentials": "include"},
            {"url": "https://bff-gateway.zepto.com/details"},
        ]
        results = [{"status": 200, "text": '{"layout":[]}'},
                   {"status": 202, "text": "challenge"}]
        response = Mock(status_code=200)
        response.json.return_value = {"result": {
            "status_code": 200, "content": "<html></html>",
            "browser_data": {"javascript_evaluation_result": results},
        }, "context": {"cost": {"total": 25}}}
        with patch.dict(scrapfly_reader.os.environ, {"SCRAPFLY_KEY": "test-key"}, clear=True), \
                patch.object(scrapfly_reader.requests, "get", return_value=response) as get:
            actual = browser_reader.browser_fetch(
                "https://www.zepto.com/", calls, wait_cookie="aws-waf-token",
                set_cookies=[{"name": "location", "value": "560035"}],
            )
        self.assertEqual(actual, results)
        params = parse_qs(urlparse(get.call_args.args[0]).query)
        self.assertEqual(params["country"], ["in"])
        self.assertEqual(params["render_js"], ["true"])
        self.assertEqual(params["asp"], ["true"])
        self.assertEqual(params["headers[Cookie]"], ["location=560035"])
        script = base64.urlsafe_b64decode(params["js"][0]).decode()
        self.assertIn(json.dumps(calls), script)
        self.assertIn('"waitCookie": "aws-waf-token"', script)

    def test_amazon_remains_on_jina_without_using_scrapfly(self):
        with patch.dict(browser_reader.jina_reader.os.environ, {"AMAZON_USE_JINA": "1"}, clear=True), \
                patch.object(browser_reader.jina_reader, "fetch", return_value=[]) as jina, \
                patch.object(browser_reader.scrapfly_reader, "fetch") as scrapfly:
            calls = [{"url": "https://www.amazon.in/dp/example"}]
            self.assertEqual(browser_reader.browser_fetch("https://www.amazon.in/", calls), [])
            jina.assert_called_once_with(calls)
            scrapfly.assert_not_called()
            browser_reader.browser_fetch("https://www.zepto.com/", calls)
            jina.assert_called_once()

    def test_spent_scrapfly_key_fails_over_to_next_account(self):
        spent = (Mock(status_code=402), {"message": "credits exhausted"})
        success = (Mock(status_code=200), {"result": {
            "status_code": 200, "content": "ok",
            "browser_data": {"javascript_evaluation_result": [{"status": 200, "text": "ok"}]},
        }})
        with patch.object(scrapfly_reader, "_keys", return_value=["spent", "valid"]), \
                patch.object(scrapfly_reader.random, "shuffle"), \
                patch.object(scrapfly_reader, "_one", side_effect=[spent, success]) as one:
            response = browser_reader.browser_fetch(
                "https://www.zepto.com/", [{"url": "https://www.zepto.com/api"}],
            )
        self.assertEqual(response, [{"status": 200, "text": "ok"}])
        self.assertEqual([call.args[0] for call in one.call_args_list], ["spent", "valid"])

    def test_failed_or_incomplete_browser_results_are_not_empty_successes(self):
        for response, error in [
            ({"status": 0}, RuntimeError),
            ({"status": 403}, RuntimeError),
            ({"status": 200}, ValueError),
            ({"status": 200, "js_result": []}, ValueError),
            ({"status": 200, "js_result": [{"status": True, "text": ""}]}, ValueError),
            ({"status": 200, "js_result": [{"status": 200, "text": None}]}, ValueError),
        ]:
            with self.subTest(response=response), \
                    patch.object(scrapfly_reader, "is_enabled", return_value=True), \
                    patch.object(scrapfly_reader, "fetch", return_value=response), \
                    self.assertRaises(error):
                browser_reader.browser_fetch("https://www.zepto.com/", [{"url": "https://www.zepto.com/api"}])

    def test_transport_errors_do_not_expose_scrapfly_key(self):
        with patch.object(scrapfly_reader, "_keys", return_value=["private-test-key"]), \
                patch.object(scrapfly_reader.requests, "get",
                             side_effect=requests.Timeout("url?key=private-test-key")), \
                patch("builtins.print") as log:
            result = scrapfly_reader.fetch("https://www.zepto.com")
        self.assertEqual(result["status"], 0)
        self.assertNotIn("private-test-key", str(result) + str(log.call_args_list))

    def test_blinkit_failures_are_not_treated_as_out_of_stock(self):
        for response in ([{"status": 403, "text": ""}], [{"status": 200, "text": "{}"}]):
            with self.subTest(response=response), \
                    patch.object(browser_reader, "is_configured", return_value=True), \
                    patch.object(browser_reader, "browser_fetch", return_value=response):
                with self.assertRaises((RuntimeError, ValueError)):
                    check_blinkit_amazon.search_products("test-auth")
                with self.assertRaises((RuntimeError, ValueError)):
                    check_blinkit_iphone.collect_snippets([("12", "77", "test-store")], ["iphone"])


if __name__ == "__main__":
    unittest.main()
