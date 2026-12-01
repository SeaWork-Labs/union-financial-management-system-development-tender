import importlib.util
import io
import json
import tempfile
import unittest
from datetime import date
from unittest.mock import patch
from urllib.error import HTTPError
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "scripts" / "search_notices.py"
SPEC = importlib.util.spec_from_file_location("search_notices", SCRIPT)
search_notices = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(search_notices)


class SearchNoticesTests(unittest.TestCase):
    def setUp(self):
        self.payload = search_notices.build_payload(
            "2026-10-01", "2026-10-30", "工会财务信息管理系统开发", "", 10, 1
        )

    def test_default_window_uses_inclusive_30_days(self):
        self.assertEqual(
            search_notices.default_window(date(2026, 10, 30)),
            (date(2026, 10, 1), date(2026, 10, 30)),
        )

    def test_successful_empty_page_is_not_an_error(self):
        response = {
            "code": 200,
            "subCode": "0000000000",
            "data": {"pageId": 1, "pageNumber": 10, "hasNext": False,
                     "total": 0, "data": []},
        }
        result = search_notices.parse_response(response, 1, 10)
        self.assertEqual(result["returnedCount"], 0)
        self.assertFalse(result["hasNext"])

    def test_business_failure_is_not_reported_as_empty(self):
        with self.assertRaises(search_notices.QueryError):
            search_notices.parse_response({"code": 200, "subCode": "denied"}, 1, 10)

    def test_malformed_list_is_not_reported_as_empty(self):
        response = {"code": 200, "subCode": "0000000000", "data": {"pageId": 1, "hasNext": False}}
        with self.assertRaises(search_notices.QueryError):
            search_notices.parse_response(response, 1, 10)

    def test_rejects_unverified_server_hosts(self):
        with self.assertRaises(search_notices.QueryError):
            search_notices.validate_server_url("https://example.com")

    def test_payload_requests_only_a_small_first_page(self):
        self.assertEqual(self.payload["pageId"], 1)
        self.assertEqual(self.payload["pageNumber"], 10)
        self.assertEqual(self.payload["className"], "招标信息,中标信息")

    def test_zero_page_size_echo_does_not_block_manual_continuation(self):
        response = {
            "code": 200,
            "subCode": "0000000000",
            "data": {"pageId": 1, "pageNumber": 0, "hasNext": True,
                     "total": 21, "data": [{"id": 7, "publishTime": "2026-10-20 10:00:00"}]},
        }
        result = search_notices.parse_response(response, 1, 10)
        self.assertTrue(result["manual_continuation_available"])
        self.assertEqual(result["next_page"], 2)
        self.assertFalse(result["continuation_verified"])

    def test_http_error_does_not_leak_api_key_or_url(self):
        secret = "test-secret-value"
        error = HTTPError(
            "https://gate.gov-bid.com/path?key=" + secret,
            403,
            "Forbidden",
            hdrs=None,
            fp=None,
        )
        with patch.object(search_notices, "build_opener") as opener_factory:
            opener_factory.return_value.open.side_effect = error
            with self.assertRaises(search_notices.QueryError) as caught:
                search_notices.fetch_page(self.payload, secret, "https://gate.gov-bid.com")
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn("gate.gov-bid.com", str(caught.exception))

    def page(self, page_id=1, has_next=True, records=None):
        return search_notices.parse_response({
            "code": 200, "subCode": "0000000000",
            "data": {"pageId": page_id, "pageNumber": 0, "hasNext": has_next,
                     "total": 25, "data": records or []},
        }, page_id, 10)

    def previous(self):
        result = self.page(records=[{"id": 7, "publishTime": "2026-10-20 10:00:00"}])
        result["request"] = dict(self.payload)
        return search_notices.deduplicate_page(result)

    def test_default_cli_serializes_dates_and_requests_once(self):
        with patch.dict(search_notices.os.environ, {"BBIAO_API_KEY": "synthetic-test-only"}), \
                patch.object(search_notices, "fetch_page", return_value=self.page()) as fetch, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(search_notices.main([]), 0)
            result = json.loads(output.getvalue())
        self.assertEqual(fetch.call_count, 1)
        self.assertIsInstance(result["query"]["startDate"], str)
        json.dumps(fetch.call_args.args[0])
        self.assertFalse(result["crossPageDedupChecked"])

    def test_missing_key_never_calls_network(self):
        with patch.dict(search_notices.os.environ, {}, clear=True), \
                patch.object(search_notices, "fetch_page") as fetch, \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(search_notices.main([]), 2)
        fetch.assert_not_called()

    def test_continuation_keeps_dates_and_ignores_zero_echo(self):
        previous = self.previous()
        previous["next_page"] = None
        payload = search_notices.continuation_payload(previous)
        self.assertEqual(payload, dict(self.payload, pageId=2))
        self.assertNotIn("seenRecords", payload)
        self.assertEqual(payload["pageNumber"], 10)

    def test_last_page_and_missing_context_stop(self):
        for previous in ({"hasNext": False}, {"hasNext": True}, None):
            with self.subTest(previous=previous), self.assertRaises(search_notices.QueryError):
                search_notices.continuation_payload(previous)

    def test_partial_duplicates_keep_new_publication_of_same_id(self):
        previous = self.previous()
        result = self.page(2, records=[
            {"id": 7, "publishTime": "2026-10-20 10:00:00"},
            {"id": 7, "publishTime": "2026-10-21 10:00:00"},
        ])
        result = search_notices.deduplicate_page(result, previous)
        self.assertEqual((result["rawCount"], result["duplicateCount"], result["returnedCount"]), (2, 1, 1))
        self.assertTrue(result["manual_continuation_available"])

    def test_all_duplicates_stop_continuation(self):
        previous = self.previous()
        result = self.page(2, records=previous["records"])
        result = search_notices.deduplicate_page(result, previous)
        self.assertEqual(result["returnedCount"], 0)
        self.assertFalse(result["manual_continuation_available"])
        self.assertIn("stopReason", result)

    def test_wrong_page_and_invalid_records_stop(self):
        response = {"code": 200, "subCode": "0000000000", "data": {
            "pageId": 3, "pageNumber": 0, "hasNext": True, "total": 25, "data": []}}
        with self.assertRaises(search_notices.QueryError):
            search_notices.parse_response(response, 2, 10)
        with self.assertRaises(search_notices.QueryError):
            search_notices.deduplicate_page(self.page(records=[{"title": "synthetic"}]))

    def test_explicit_continuation_fetches_only_next_page(self):
        with tempfile.TemporaryDirectory() as directory:
            previous_path = Path(directory) / "previous.json"
            previous_path.write_text(json.dumps(self.previous()), encoding="utf-8")
            with patch.dict(search_notices.os.environ, {"BBIAO_API_KEY": "synthetic-test-only"}), \
                    patch.object(search_notices, "fetch_page", return_value=self.page(2)) as fetch, \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(search_notices.main(["--previous-result", str(previous_path)]), 0)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(fetch.call_args.args[0], dict(self.payload, pageId=2))

    def test_http_auth_and_quota_failures_are_not_retried(self):
        for status in (401, 403, 429):
            with self.subTest(status=status), patch.object(search_notices, "build_opener") as factory:
                factory.return_value.open.side_effect = HTTPError("https://synthetic.invalid", status, "", None, None)
                with self.assertRaises(search_notices.QueryError):
                    search_notices.fetch_page(self.payload, "synthetic-only", "https://gate.gov-bid.com")
                self.assertEqual(factory.return_value.open.call_count, 1)

    def test_award_query_uses_one_combined_class_field(self):
        payload = search_notices.build_payload("2026-10-01", "2026-10-30", "工会财务信息管理系统开发", "", 10, 1,
                                                "招标信息,中标信息")
        self.assertEqual(payload["className"], "招标信息,中标信息")

    def test_continuation_without_read_identifiers_stops_before_network(self):
        previous = self.previous()
        previous.pop("seenRecords")
        previous.pop("records")
        with tempfile.TemporaryDirectory() as directory:
            previous_path = Path(directory) / "previous.json"
            previous_path.write_text(json.dumps(previous), encoding="utf-8")
            with patch.object(search_notices, "fetch_page") as fetch, \
                    patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(search_notices.main(["--previous-result", str(previous_path)]), 2)
            fetch.assert_not_called()

    def test_missing_page_size_echo_still_allows_manual_next_page(self):
        response = {"code": 200, "subCode": "0000000000", "data": {
            "pageId": 1, "hasNext": True, "total": 1, "data": []}}
        result = search_notices.parse_response(response, 1, 10)
        self.assertFalse(result["continuation_verified"])
        self.assertTrue(result["manual_continuation_available"])
        self.assertEqual(result["next_page"], 2)

    def test_invalid_page_size_echo_is_not_treated_as_zero(self):
        for echoed in (True, -1, "10", {}):
            response = {"code": 200, "subCode": "0000000000", "data": {
                "pageId": 1, "pageNumber": echoed, "hasNext": True, "total": 1, "data": []}}
            with self.subTest(echoed=echoed), self.assertRaises(search_notices.QueryError):
                search_notices.parse_response(response, 1, 10)

    def test_unknown_has_next_and_excess_records_are_rejected(self):
        for has_next, records in (("true", []), (True, [{}] * 11)):
            response = {"code": 200, "subCode": "0000000000", "data": {
                "pageId": 1, "pageNumber": 10, "hasNext": has_next, "total": 25, "data": records}}
            with self.subTest(has_next=has_next), self.assertRaises(search_notices.QueryError):
                search_notices.parse_response(response, 1, 10)

    def test_short_first_page_is_not_topped_up(self):
        record = {"id": 1, "publishTime": "2026-10-27 10:00:00", "title": "合成测试：纯硬件仪器采购公告"}
        with patch.dict(search_notices.os.environ, {"BBIAO_API_KEY": "synthetic-only"}), \
                patch.object(search_notices, "fetch_page", return_value=self.page(records=[record])) as fetch, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(search_notices.main([]), 0)
            result = json.loads(output.getvalue())
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result["rawCount"], 1)
        self.assertEqual(result["records"][0]["title"], record["title"])
        self.assertNotIn("budget", result["records"][0])

    def test_synthetic_permission_and_quota_business_failures_do_not_leak_messages(self):
        for subcode in ("synthetic-permission-denied", "synthetic-quota-exhausted"):
            response = {"code": 200, "subCode": subcode, "subMsg": "synthetic-sensitive-message"}
            with self.subTest(subcode=subcode), self.assertRaises(search_notices.QueryError) as caught:
                search_notices.parse_response(response, 1, 10)
            self.assertNotIn("synthetic-sensitive-message", str(caught.exception))

    def test_union_financial_system_development_keywords_and_region_use_one_request(self):
        with patch.dict(search_notices.os.environ, {"BBIAO_API_KEY": "synthetic-only"}), \
                patch.object(search_notices, "fetch_page", return_value=self.page()) as fetch, \
                patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(search_notices.main(["--keyword", "工会 财务 系统 开发", "--area", "广东"]), 0)
        self.assertEqual(fetch.call_count, 1)
        payload = fetch.call_args.args[0]
        self.assertEqual(payload["keyword"], "工会 财务 系统 开发")
        self.assertEqual(payload["areaName"], "广东")
        self.assertNotIn("voltage", payload)
        self.assertNotIn("equipmentCode", payload)

    def test_default_query_uses_union_financial_system_keyword(self):
        with patch.dict(search_notices.os.environ, {"BBIAO_API_KEY": "synthetic-only"}), \
                patch.object(search_notices, "fetch_page", return_value=self.page()) as fetch, \
                patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(search_notices.main([]), 0)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fetch.call_args.args[0]["keyword"], "工会财务信息管理系统开发")

    def test_union_financial_system_development_record_does_not_invent_scope_or_amount_basis(self):
        self.assertEqual(search_notices.DEFAULT_KEYWORDS, "工会财务信息管理系统开发")
        record = {"id": 9, "publishTime": "2026-10-27 10:00:00",
                  "title": "合成测试：工会财务信息管理系统开发采购公告", "projectMoney": "8万",
                  "collectUrl": "https://synthetic.invalid/notice/9"}
        result = self.page(records=[record])
        self.assertEqual(result["records"][0], record)
        self.assertNotIn("model", result["records"][0])
        self.assertNotIn("quantity", result["records"][0])
        self.assertNotIn("budget", result["records"][0])


if __name__ == "__main__":
    unittest.main()
